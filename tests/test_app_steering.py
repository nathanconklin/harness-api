"""Drive the production RPC multiplexer through a deterministic controller transcript."""

import asyncio
import runpy
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_steering import CONV, RUN, send, spin, start

from harness_api.adapters.codex_app_server import CodexAppServer, prompt_hash
from harness_api.config import CODEX


class App:
    def __init__(self):
        self.q = asyncio.Queue()
        self.thread = str(uuid4())
        self.session = str(uuid4())
        self.requests = []
        self.tools = []
        self.process = SimpleNamespace(returncode=None)
        self.delivery = "normal"
        self.turn = None

    async def launch(self, cfg, ws, provider, mode, argv, *, mcp_tools, search_mode="disabled"):
        self.search_mode = search_mode
        assert argv[1:] == ["app-server", "--listen", "stdio://"]
        self.allowed = mcp_tools

    async def receive(self):
        return await self.q.get()

    def rpc(self, **packet):
        self.q.put_nowait(dict(event="rpc", packet=packet))

    def notice(self, method, **params):
        self.rpc(method=method, params=dict(threadId=self.thread, **params))

    def hook(self, name, **args):
        self.q.put_nowait(dict(event=name, turn_id=self.turn, session_id=self.session, **args))

    def tool(self, name, **args):
        assert name in self.allowed
        self.q.put_nowait(dict(event="tool", id=str(uuid4()), name=name, arguments=args))

    def stop(self, answer="result"):
        self.hook("Stop", message=answer)
        self.notice("turn/completed", turn={"id": self.turn, "status": "completed"})

    def intervention(self, params):
        sid = params["clientUserMessageId"]
        item = dict(type="userMessage", clientId=sid, content=params["input"])
        self.notice("item/started", turnId=self.turn, item=item)
        self.hook("steer_hook", id=sid, digest=prompt_hash(params["input"][0]["text"]))
        self.notice("item/completed", turnId=self.turn, item=item)

    async def send(self, event):
        if event["op"] == "configure":
            self.q.put_nowait(dict(event="configured"))
            return
        if event["op"] == "result":
            self.tools.append(event["text"])
            return
        if event["op"] == "close":
            return
        packet = event["packet"]
        method = packet["method"]
        self.requests.append(packet)
        if method == "initialized":
            return
        ident = packet["id"]
        p = packet["params"]
        if method == "initialize":
            self.rpc(id=ident, result={})
        elif method == "account/read":
            self.rpc(id=ident, result={"account": {"type": "chatgpt"}})
        elif method == "config/read":
            assert p == {"cwd": "/workspace", "includeLayers": False}
            self.rpc(id=ident, result={"mode": getattr(self, "override", self.search_mode)})
        elif method == "configRequirements/read":
            assert p is None
            self.rpc(id=ident, result={"allowed": [self.search_mode]})
        elif method == "thread/start":
            self.rpc(
                id=ident,
                result=dict(
                    thread=dict(id=self.thread, sessionId=self.session),
                    model=p["model"],
                    cwd="/workspace",
                    sandbox=dict(type="readOnly"),
                    approvalPolicy="never",
                ),
            )
        elif method == "turn/start":
            first = self.turn is None
            self.turn = str(uuid4())
            self.rpc(id=ident, result={"turn": {"id": self.turn}})
            self.notice("turn/started", turn=dict(id=self.turn))
            if first:
                self.hook("SessionStart")
            self.hook("UserPromptSubmit", digest=prompt_hash(p["input"][0]["text"]))
        elif method == "turn/steer":
            assert p["expectedTurnId"] == self.turn and p["threadId"] == self.thread
            if self.delivery == "rejected":
                self.rpc(id=ident, error={"code": -32600})
                return
            if self.delivery == "early":
                self.intervention(p)
            if self.delivery == "race":
                self.stop()
                return
            self.rpc(id=ident, result={"turnId": "other" if self.delivery == "wrong" else self.turn})
            if self.delivery == "normal":
                self.intervention(p)
        else:
            pytest.fail(method)

    async def shutdown(self, grace):
        self.process.returncode = 0


@pytest.fixture
def controller(env, monkeypatch):
    api, svc, _, _ = env
    app = App()
    cfg = svc.cfg
    cfg.harnesses["codex"].executable[cfg.execution_profile] = "/bin/codex"
    registry = svc.router.registry
    registry.reports[CODEX]["features"].append("isolated_commands")

    def factory(route, workspace):
        driver = CodexAppServer(cfg, route, workspace, registry.features(route))
        driver.channel = app
        return driver

    monkeypatch.setattr(registry, "driver", factory)
    return app


@pytest.mark.parametrize(
    "order,expected",
    [
        ("normal", "delivered"),
        ("early", "delivered"),
        ("wrong", "uncertain"),
        ("race", "uncertain"),
        ("rejected", "rejected"),
        ("ack", "acknowledged"),
    ],
)
def test_evidence_and_races(env, controller, order, expected):
    api, svc, _, _ = env
    controller.delivery = order
    cid, rid, token = start(env)
    assert token
    controller.tool("harness_progress", message="working")
    text = "\n  Pause. /goal Continue. 🌎 "
    receipt = send(api, rid, token, text)
    assert receipt.status_code == 202, receipt.text
    spin(api)
    status = RUN + rid + "/steering/" + receipt.json()["id"]
    record = api.get(status).json()
    assert record["status"] == expected
    assert bool(record["delivered_at"]) == (expected == "delivered")
    if expected == "delivered":
        assert record["acknowledged_at"] is not None
    request = controller.requests[-1]
    assert request["params"]["input"] == [{"type": "text", "text": text}]
    if order != "race":
        controller.stop()
    spin(api)
    if order == "ack":
        assert api.get(status).json()["status"] == "uncertain"
    assert svc.db.run(rid)["status"] == "completed"
    assert [p["method"] for p in controller.requests].count("turn/start") == 1
    assert "working" in str(svc.db.events(cid, 0))


def test_reopened_interaction_and_stale_target(env, controller):
    api, svc, _, _ = env
    cid, rid, token = start(env)
    controller.tool("harness_question", question="Choose?")
    spin(api)
    assert send(api, rid, token).status_code == 409
    iid = svc.db.run(rid)["interaction_id"]
    response = api.post("/v1/harness/interactions/" + iid + "/answer", json={"answers": {"reply": "one"}})
    assert response.is_success, response.text
    spin(api)
    token2 = api.get(RUN + rid).json()["steering"]["active_turn_id"]
    assert token2 and token2 != token
    assert send(api, rid, token).status_code == 409
    assert send(api, rid, token2).status_code == 202
    spin(api)
    controller.stop()
    spin(api)
    assert [p["method"] for p in controller.requests].count("turn/start") == 1


@pytest.mark.parametrize("decision", ["approve", "reject", "expire", "cancel"])
def test_revise_same_live_goal(env, controller, monkeypatch, decision):
    api, svc, auth, clock = env
    cfg = svc.cfg
    cfg.goal_checks = [["check", "operator"]]
    calls = []

    async def check(cfg, ws, argv, readonly):
        assert readonly
        calls.append(argv)
        return {"exit_code": 0, "output": "pass"}

    monkeypatch.setattr("harness_api.platforms.linux.execute", check)
    cid, rid, token = start(env, "goal")
    initial = controller.turn
    assert send(api, rid, token, "Add another file").status_code == 202
    spin(api)
    controller.tool("harness_exec", argv=["blocked"])
    controller.tool(
        "harness_goal_scope",
        assessment="revision",
        objective="revised objective",
        tasks=["file"],
        criteria=["file present"],
        checks=cfg.goal_checks if decision == "approve" else [["other"]],
        check_descriptions=["Check the revised result."],
    )
    spin(api)
    assert not calls
    assert svc.db.run(rid)["status"] == "awaiting_input"
    assert send(api, rid, token, "approved", "again").status_code == 409
    intervention = api.get(CONV + cid + "/interactions").json()["data"][0]
    assert intervention["review_started_at"] < intervention["review_expires_at"] <= clock.now() + 1800
    plan = intervention["plan"]
    assert not plan["approved"] and plan["checks"] == cfg.goal_checks
    assert plan.get("check_descriptions") == (
        ["Check the revised result."] if decision == "approve" else None
    )
    body = dict(
        conversation_id=cid,
        revision=plan["revision"],
        revision_digest=plan["digest"],
        interaction_id=intervention["id"],
    )
    path = "/v1/harness/plans/" + plan["id"] + "/"
    h = auth[1] | {"Idempotency-Key": "review"}
    if decision in ("expire", "cancel"):
        if decision == "expire":
            clock.value += 1801
            api.runner.run(svc.sessions.expire(cid, svc.sessions.epoch[cid]))
        else:
            assert api.post(RUN + rid + "/cancel").is_success
        spin(api)
        assert svc.db.run(rid)["status"] == ("cancelled" if decision == "cancel" else "interrupted")
        assert api.post(path + "approve", json=body, headers=h).status_code == 409
        return
    assert api.post(path + decision, json=dict(body, revision_digest="wrong"), headers=h).status_code == 409
    reply = api.post(path + decision, json=body, headers=h)
    assert reply.is_success, reply.text
    assert api.post(path + decision, json=body, headers=h).json() == reply.json()
    spin(api)
    new_token = api.get(RUN + rid).json()["steering"]["active_turn_id"]
    assert new_token and new_token != token and initial == controller.turn
    assert send(api, rid, token, key="stale").status_code == 409
    assert len(svc.db.conv(cid)["plans"]) == int(decision == "approve")
    controller.stop()
    spin(api)
    run = svc.db.run(rid)
    assert run["status"] == "completed" and run["steps"][0]["status"] == "verified"
    assert calls == cfg.goal_checks and run["attempt"] == 1
    assert run.get("check_descriptions") == plan.get("check_descriptions")
    assert [p["method"] for p in controller.requests].count("turn/start") == 1


@pytest.mark.skipif(sys.platform != "linux", reason="WSL controller")
def test_controller_steer_is_bound_to_prepared_digest_and_turn():
    bridge = runpy.run_path("scripts/codex-cli-linux.py")
    gate = bridge["AppSubmission"]()
    gate.session = gate.thread = str(uuid4())
    gate.turn = "active"
    request = dict(
        id=1,
        method="turn/steer",
        params=dict(
            threadId=gate.thread,
            expectedTurnId="stale",
            clientUserMessageId="steer_test",
            input=[dict(type="text", text="Pause.")],
        ),
    )
    assert not gate.prepare_rpc(request) and not gate.steers
    request["params"]["expectedTurnId"] = "active"
    assert gate.prepare_rpc(request)
    hook = dict(
        event="UserPromptSubmit", session_id=gate.session, turn_id="active", digest=prompt_hash("Pause.")
    )
    assert gate.handle_hook(hook) == {}
    assert gate.handle_hook(hook)["decision"] == "block"
    assert gate.turn == "active"
    gate.observe(
        {"method": "turn/completed", "params": {"threadId": gate.thread, "turn": {"id": "active"}}}
    )
    assert gate.turn is None and not gate.prepare_rpc(request)


def test_goal_correction_requires_new_token_and_excludes_verification(env, controller, monkeypatch):
    api, svc, _, _ = env
    svc.cfg.goal_checks = [["check"]]
    release = asyncio.Event()
    attempts = []

    async def verify(cfg, ws, argv, readonly):
        assert readonly
        attempts.append(argv)
        await release.wait()
        return {"exit_code": int(len(attempts) == 1), "output": "diagnostic"}

    monkeypatch.setattr("harness_api.platforms.linux.execute", verify)
    cid, rid, token = start(env, "goal")
    first = controller.turn
    assert send(api, rid, token).status_code == 202
    spin(api)
    controller.tool("harness_goal_scope", assessment="within_scope")
    controller.stop()
    spin(api)
    assert attempts == [["check"]]
    assert not api.get(RUN + rid).json()["steering"]["available"]
    assert send(api, rid, token, key="during-check").status_code == 409
    release.set()
    spin(api)
    token2 = api.get(RUN + rid).json()["steering"]["active_turn_id"]
    assert token2 and token2 != token and controller.turn != first
    assert send(api, rid, token, key="stale").status_code == 409
    assert send(api, rid, token).json()["status"] == "delivered"
    assert send(api, rid, token2, key="new").status_code == 202
    spin(api)
    controller.tool("harness_goal_scope", assessment="within_scope")
    controller.stop()
    spin(api)
    assert svc.db.run(rid)["status"] == "completed"
    assert [p["params"]["expectedTurnId"] for p in controller.requests if p["method"] == "turn/steer"] == [
        first,
        controller.turn,
    ]
    assert [x["status"] for x in svc.db.run(rid)["steps"]] == ["failed", "verified"]


def test_unassessed_goal_cannot_pass_verification(env, controller, monkeypatch):
    api, svc, _, _ = env
    svc.cfg.goal_checks = [["check"]]

    async def unexpected(*args):
        pytest.fail("unassessed goal executed a command")

    monkeypatch.setattr("harness_api.platforms.linux.execute", unexpected)
    cid, rid, token = start(env, "goal")
    assert send(api, rid, token).status_code == 202
    spin(api)
    controller.tool("harness_exec", argv=["blocked"])
    controller.stop()
    spin(api)
    assert svc.db.run(rid)["status"] == "paused"
    assert not svc.db.run(rid)["steps"]


def test_plan_replaced_in_turn(env, controller):
    api, svc, _, _ = env
    cid, rid, token = start(env, "plan")

    def propose(item):
        controller.tool("harness_propose_checks", tasks=[item], criteria=[item], checks=[["test", item]])
        spin(api)

    propose("old")
    assert send(api, rid, token, "Prioritize compatibility.").status_code == 202
    spin(api)
    assert "proposal" not in svc.db.run(rid)
    propose("compatibility")
    controller.stop("Check compatibility.")
    spin(api)
    (plan,) = svc.db.conv(cid)["plans"]
    assert not plan["approved"] and plan["tasks"] == ["compatibility"] and plan["revision"] == 1
    assert len([p for p in controller.requests if p["method"] == "turn/start"]) == 1


def test_corrupt_notification_fails_closed(env, controller):
    api, svc, _, _ = env
    controller.delivery = "ack"
    cid, rid, token = start(env)
    res = send(api, rid, token).json()
    spin(api)
    controller.notice(
        "item/started",
        turnId="wrong",
        item=dict(type="userMessage", clientId=res["id"], content=[dict(type="text", text="Pause.")]),
    )
    spin(api)
    assert svc.db.run(rid)["status"] == "interrupted"
    assert send(api, rid, token).json()["status"] == "uncertain"
    assert not svc.db.delivered(cid)
    assert send(api, rid, token, key="new").status_code == 409


@pytest.mark.parametrize("missing", [True, False])
def test_resume_reconstruction_only_before_submit(env, controller, monkeypatch, tmp_path, missing):
    from harness_api.common import Fault

    api, svc, _, _ = env
    old = str(uuid4())
    send_packet = controller.send

    async def send_with_resume(event):
        packet = event.get("packet", {})
        if packet.get("method") == "thread/resume":
            controller.requests.append(packet)
            assert packet["params"]["threadId"] == old and packet["params"]["excludeTurns"]
            controller.rpc(
                id=packet["id"],
                error={
                    "code": -32600,
                    "message": "no rollout found for thread id " + (old if missing else str(uuid4())),
                },
            )
        else:
            await send_packet(event)

    monkeypatch.setattr(controller, "send", send_with_resume)

    async def attempt():
        driver = svc.router.registry.driver(CODEX, tmp_path)
        try:
            return await driver.start(
                {"history": [{"id": "m"}], "native": {"id": old}},
                dict(
                    mode="normal",
                    effective=dict(underlying_model="test", reasoning_effort="provider_default"),
                ),
            )
        finally:
            await driver.close()

    if missing:
        assert api.runner.run(attempt()) == "reconstructed"
    else:
        with pytest.raises(Fault, match="refused"):
            api.runner.run(attempt())
    methods = [p["method"] for p in controller.requests]
    assert methods.count("thread/start") == int(missing) and "turn/start" not in methods


@pytest.mark.parametrize("follows", [True, False])
def test_qualification_requires_observable_effect(env, controller, tmp_path, monkeypatch, follows):
    from harness_api.adapters.probe import steering_probe
    from harness_api.common import Fault

    api, svc, _, _ = env
    send_packet = controller.send

    async def respond(event):
        await send_packet(event)
        packet = event.get("packet", {})
        if packet.get("method") == "turn/start":
            controller.tool("harness_progress", message="steering-ready")
        if packet.get("method") == "turn/steer":
            marker = packet["params"]["input"][0]["text"].split()[-1]
            assert (
                marker
                not in next(r for r in controller.requests if r["method"] == "turn/start")["params"][
                    "input"
                ][0]["text"]
            )
            controller.stop(marker if follows else "ORIGINAL")

    monkeypatch.setattr(controller, "send", respond)

    async def attempt():
        driver = svc.router.registry.driver(CODEX, tmp_path)
        c = {"history": [], "plans": []}
        run = dict(
            mode="normal", effective=dict(underlying_model="test", reasoning_effort="provider_default")
        )
        try:
            await driver.start(c, run)
            async with asyncio.timeout(2):
                await steering_probe(driver, c, run, svc.cfg)
        finally:
            await driver.close()

    if follows:
        api.runner.run(attempt())
    else:
        with pytest.raises(Fault, match="Same-turn"):
            api.runner.run(attempt())


@pytest.mark.parametrize(
    "message,code",
    [
        ("Workspace unauthorized 401 private detail", "codex_login"),
        ("private detail", "provider_rejected"),
    ],
)
def test_account_check_sanitizes_login_failures(message, code):
    from harness_api.adapters.rpc import Rpc
    from harness_api.common import Fault

    async def exercise():
        channel = App()

        async def reject(command):
            request = command["packet"]
            assert request["method"] == "account/read"
            channel.rpc(id=request["id"], error={"code": -32603, "message": message})

        channel.send = reject
        rpc = Rpc(channel, pytest.fail, pytest.fail)
        try:
            with pytest.raises(Fault) as exc:
                await rpc.request("account/read", dict(refreshToken=False))
            assert exc.value.code == code
            assert "private detail" not in str(exc.value)
        finally:
            await rpc.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("outcome", ["corrected", "draft", "no retry", "no summary"])
def test_document_plan_recovery(env, controller, outcome):
    api, svc, _, _ = env
    if outcome != "corrected":
        svc.cfg.goal_checks = [["operator-check"]]
    cid, rid, _ = start(env, "plan", "Create a Word report")
    original = set(svc.db.workspace(cid).rglob("*"))
    controller.tool("harness_question", question="Which title?")
    spin(api)
    iid = svc.db.run(rid)["interaction_id"]
    assert api.post(
        "/v1/harness/interactions/" + iid + "/answer", json={"answers": {"reply": "Summary"}}
    ).is_success
    spin(api)
    details = dict(
        tasks=["Write report"], criteria=["Report opens"], check_descriptions=["Check the Word module."]
    )
    bad = [["python3", "-c", "import docx\nprint('withheld input')"]]
    good = [["python3", "-c", "import docx"]]
    controller.tool("harness_propose_checks", **details, checks=bad)
    spin(api)
    assert (
        "Correct the proposal once" in controller.tools[-1] and "withheld input" not in controller.tools[-1]
    )
    assert svc.db.run(rid)["plan_validation"]["field"] == "checks"
    assert "Check 1, argument 3 contains a line break" in controller.tools[-1]
    if outcome != "no retry":
        controller.tool("harness_propose_checks", **details, checks=good if outcome == "corrected" else bad)
        spin(api)
    if outcome == "draft":
        assert "Do not retry" in controller.tools[-1]
        controller.tool("harness_propose_checks", **details, checks=good)
        spin(api)
        assert "No more proposals" in controller.tools[-1]
    controller.stop("" if outcome == "no summary" else "Create the document, then validate it.")
    spin(api)
    snap = api.get(CONV + cid + "/snapshot", params={"run_id": rid}).json()
    assert "withheld input" not in str(snap)
    assert snap["run"]["status"] == "completed"
    assert snap["run"]["plan_validation"]["status"] == ("corrected" if outcome == "corrected" else "draft")
    assert [r["method"] for r in controller.requests].count("turn/start") == 1
    plan = snap["plan"]
    assert plan["tasks"] == details["tasks"] and not plan["approved"]
    assert set(svc.db.workspace(cid).rglob("*")) == original
    approve = api.post(
        "/v1/harness/plans/" + plan["id"] + "/approve",
        json=dict(conversation_id=cid, revision=plan["revision"]),
    )
    if outcome == "corrected":
        assert plan["checks"] == good and approve.is_success
        assert plan["check_descriptions"] == details["check_descriptions"]
        assert svc.db.conv(cid)["plans"][-1]["digest"] == plan["digest"]
    else:
        assert "check_descriptions" not in plan
        assert plan["draft"] and not plan["checks"]
        assert approve.status_code == 409 and approve.json()["error"]["code"] == "plan_revision_required"
        for goal in ("/goal", "/goal " + plan["id"] + "@1"):
            denied = api.post(CONV + cid + "/runs", json={"mode": "goal", "input": goal})
            assert denied.status_code == 409 and denied.json()["error"]["code"] == "plan_revision_required"
