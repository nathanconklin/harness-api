"""Exercise worker capacity and lifecycle through the real ASGI endpoints, offline."""

import asyncio
import base64
import json
from types import SimpleNamespace

import pytest
from conftest import gateway
from pydantic import ValidationError
from test_application_key import install
from test_steering import CONV, RUN, spin
from test_web_search import CHAT, RESP, chat, history
from test_web_search import search as search

from harness_api.adapters.mock import Mock
from harness_api.common import Fault
from harness_api.config import CLAUDE, CODEX, IMAGE, Limits, Policy
from harness_api.platforms.linux import Group
from harness_api.terminal import render

MODE = "X-Harness-Session-Mode"
VISUAL = {MODE: "visual-once"}
CID = "x-harness-conversation-id"
RID = "x-harness-run-id"
IMAGES = "/v1/images/generations"
SESSIONS = "/v1/harness/sessions/"
DASH = "/v1/harness/dashboard"
PROMPT = dict(
    model=CODEX,
    messages=[{"role": "user", "content": "Describe a fox."}],
    stream=True,
    tool_ids=[],
    features={"web_search": False},
    params={"function_calling": "native"},
)
PNG = dict(
    model=IMAGE, prompt="A fox.", n=1, size="1024x1024", quality="auto", output_format="png", stream=False
)


def limit(svc, total, reserve=0):
    svc.cfg.limits = Limits(sessions=total, reserved_visual_sessions=reserve)


def request(api, value="Hello", headers=None, **kw):
    return api.post(RESP, headers=headers or {}, json={"input": value, **kw})


def capacity_error(response, pool):
    if response.status_code == 429:
        error = response.json()["error"]
    else:
        assert response.status_code == 200 and "[DONE]" not in response.text
        chunks = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        last = chunks[-1]
        error = last.get("response", last)["error"]
    assert error["code"] == "session_capacity"
    assert error["type"] == "rate_limit_error"
    assert error["capacity"] == dict(pool=pool, reason=pool + "_capacity_exhausted", retryable=True)


def test_defaults_and_legacy_limits():
    assert Limits().sessions == 20 and Limits().reserved_visual_sessions == 2
    assert Limits(sessions=4).reserved_visual_sessions == 0
    assert Limits(sessions=1).reserved_visual_sessions == 0
    assert Limits(sessions=20, reserved_visual_sessions=0).reserved_visual_sessions == 0
    for bad in (-1, 20, 23, True, 1.5, "1"):
        with pytest.raises(ValidationError):
            Limits(reserved_visual_sessions=bad)


@pytest.mark.parametrize("count", [10, 18])
def test_full_chatbot_workflow(env, monkeypatch, count):
    api, svc, _, _ = env
    monkeypatch.delenv("HARNESS_API_KEY", raising=False)
    app = install(svc)
    caps = api.get("/v1/harness/capabilities", headers=app).json()
    assert caps["session_management"] == dict(
        visual_once=True,
        request_header=MODE,
        request_value="visual-once",
        automatic_cleanup=True,
        fresh_conversation_required=True,
        max_sessions=20,
        reserved_visual_sessions=2,
        max_concurrent_runs=2,
    )
    assert all(m["visual_once"] for m in caps["models"])
    assert [m["id"] for m in caps["models"] if m["automatic_cleanup_by_default"]] == [IMAGE]
    for _ in range(count):
        assert chat(api, headers=app).is_success
    workers = svc.sessions.live.copy()
    assert len(workers) == count
    for path, body in ((CHAT, PROMPT), (IMAGES, PNG)):
        headers = app | VISUAL | {"Idempotency-Key": path}
        result = api.post(path, json=body, headers=headers)
        assert result.status_code == 200 and result.headers[MODE] == "visual-once"
        assert svc.sessions.live == workers
        assert svc.db.conv(result.headers[CID])["shutdown"] == "visual_completed"
        assert api.post(path, json=body, headers=headers).content == result.content
        assert api.post(path, json=body, headers=app | {"Idempotency-Key": path}).status_code == 409
        if path == CHAT:
            assert result.text.endswith("data: [DONE]\n\n")
            assert len(svc.db.conv(result.headers[CID])["history"]) == 2
        else:
            assert base64.b64decode(result.json()["data"][0]["b64_json"]).startswith(b"\x89PNG")
    legacy = api.post(IMAGES, json=PNG, headers=app)
    assert legacy.is_success and MODE not in legacy.headers
    assert svc.sessions.live == workers
    assert svc.router.registry.starts == count + 3 and svc.router.registry.stops == 3


def test_reservation_and_protected_waits(env):
    api, svc, _, clock = env
    for _ in range(18):
        assert request(api, "[ask]").is_success
    held = set(svc.sessions.live)
    capacity_error(chat(api), "ordinary")
    capacity_error(chat(api, stream=True), "ordinary")
    capacity_error(request(api, stream=True), "ordinary")
    assert set(svc.sessions.live) == held
    assert set(svc.sessions.timers) == set(svc.sessions.deadlines) == set(svc.sessions.epoch) == held
    for msg in ("[ask]", "[permission]"):
        assert request(api, msg, VISUAL).is_success
    cap = svc.sessions.capacity()
    assert (cap["reserved_used"], cap["occupied"], cap["available"]) == (2, 20, 0)
    capacity_error(chat(api, headers=VISUAL, stream=True), "visual")
    capacity_error(api.post(IMAGES, json=PNG, headers=VISUAL), "visual")
    capacity_error(api.post(IMAGES, json=PNG), "visual")
    clock.value += 1800
    for cid in set(svc.sessions.live) - held:
        api.runner.run(svc.sessions.expire(cid, svc.sessions.epoch[cid]))
        assert api.get(SESSIONS + cid).json()["shutdown_deferred"]
        rid = svc.db.pending(cid)[0]["id"]
        assert api.post(RUN + rid + "/cancel").is_success
        assert cid not in svc.sessions.live
    assert set(svc.sessions.live) == held


def test_visual_borrows_spare_ordinary_capacity(env):
    api, svc, _, _ = env
    limit(svc, 4, 2)
    for _ in range(3):
        assert request(api, "[ask]", VISUAL).is_success
    cap = svc.sessions.capacity()
    assert (cap["borrowed"], cap["ordinary_available"], cap["visual_available"]) == (1, 1, 1)
    cid = request(api).headers[CID]
    assert request(api, headers=VISUAL).is_success
    assert svc.db.conv(cid)["shutdown"] == "capacity_reclaimed"
    assert svc.sessions.capacity()["ordinary_available"] == 1


def test_reclaim_in_idle_order_after_free_capacity_and_resume(env):
    api, svc, _, _ = env
    limit(svc, 4, 1)
    a, b, c = [request(api, x).headers[CID] for x in ("one", "two", "three")]
    first = svc.sessions.live[a].sid
    assert request(api, conversation=a).is_success
    assert svc.sessions.live[a].sid == first
    api.post(SESSIONS + c + "/stop")
    d = request(api).headers[CID]
    assert set(svc.sessions.live) == {a, b, d}
    e = request(api).headers[CID]
    assert set(svc.sessions.live) == {a, d, e}
    assert svc.db.conv(b)["shutdown"] == "capacity_reclaimed"
    assert "two" in request(api, "[history]", conversation=b).text
    assert svc.db.conv(b)["recovery"] == "native_resumed"
    assert svc.db.conv(a)["shutdown"] == "capacity_reclaimed"
    assert api.post(SESSIONS + c + "/start").is_success
    assert d not in svc.sessions.live


def test_reclamation_boundaries(env, monkeypatch):
    api, svc, keys, _ = env
    limit(svc, 1)
    monkeypatch.delenv("HARNESS_API_KEY", raising=False)
    app = install(svc)
    cid = request(api).headers[CID]
    capacity_error(request(api, headers=app), "ordinary")
    capacity_error(request(api, headers=keys[2]), "ordinary")
    svc.cfg.key_policies["limited"] = Policy(
        scopes={"conversations:write", "runs:execute", "conversations:read"}, allowed_routes={IMAGE}
    )
    limited = {"Authorization": "Bearer " + svc.auth.issue("alice", "images", "limited")}
    capacity_error(api.post(IMAGES, json=PNG, headers=limited | VISUAL), "visual")
    assert cid in svc.sessions.live
    assert api.post(SESSIONS + cid + "/stop").is_success
    assert request(api, headers=app).is_success
    capacity_error(request(api), "ordinary")
    assert request(api, headers=app).is_success


@pytest.mark.parametrize(
    "bad",
    [
        {"input": "/plan a"},
        {"input": "/goal b"},
        {"input": "hello", "model": CLAUDE},
        {"input": "x", "harness": {"mode": "goal"}},
        {"input": "x", "conversation": "conv_other"},
        {"input": "x", "previous_response_id": "resp_other"},
        {"input": "x", "harness": {"conversation_id": "other"}},
    ],
)
def test_reject_invalid_visual_bindings(env, bad):
    api, svc, _, _ = env
    assert api.post(RESP, json=bad, headers=VISUAL).status_code == 400
    assert not svc.router.registry.starts


def test_header_validation_and_unmarked_image(env):
    api, svc, _, _ = env
    assert request(api, headers={MODE: "reserved"}).status_code == 400
    assert api.post(RESP, json={"input": "Hello"}, headers=[(MODE, "visual-once")] * 2).status_code == 400
    assert request(api, headers=VISUAL | {CID: "conv_other"}).status_code == 400
    assert api.post(CONV + "conv_x/runs", json={"input": "Hello"}, headers=VISUAL).status_code == 400
    assert api.get("/v1/models", headers=VISUAL).status_code == 400
    normal = api.post(IMAGES, json={"prompt": "A fox."})
    assert normal.is_success and MODE not in normal.headers
    cid = normal.headers[CID]
    session = api.get(SESSIONS + cid).json()
    assert session["session_pool"] == "visual" and session["state"] == "stopped"
    assert session["session_id"] is session["idle_deadline_at"] is None
    assert session["last_shutdown_reason"] == "visual_completed"
    assert api.get(DASH).json()["data"][0]["status"] == "stopped"
    assert api.post(IMAGES, headers=VISUAL | {CID: cid}, json=PNG).status_code == 400
    svc.cfg.key_policies["personal"].allowed_routes.remove(IMAGE)
    assert api.post(IMAGES, json=PNG, headers=VISUAL).status_code == 403
    assert api.post(IMAGES, json=PNG).status_code == 403
    assert svc.router.registry.starts == svc.router.registry.stops == 1


def test_exact_refusal_exemption_from_daily_images(env):
    api, svc, _, _ = env
    limit(svc, 1)
    svc.cfg.key_policies["personal"].max_daily_images = 1
    hold = request(api, "[ask]")
    refused = {"Idempotency-Key": "refused"}
    result = api.post(IMAGES, json=PNG, headers=refused)
    capacity_error(result, "visual")
    assert not svc.db.sql("SELECT 1 FROM dispatch WHERE rid=?", result.headers[RID]).fetchone()
    assert api.post(RUN + hold.headers[RID] + "/cancel").is_success
    spin(api)
    api.post(SESSIONS + hold.headers[CID] + "/stop")
    capacity_error(api.post(IMAGES, json=PNG, headers=refused), "visual")
    assert api.post(IMAGES, json=PNG, headers=VISUAL).is_success
    assert api.post(IMAGES, json=PNG, headers=VISUAL).json()["error"]["code"] == "image_budget"


def test_visual_research_and_restart(env, search):
    api, svc, _, _ = env
    response = chat(api, headers=VISUAL, prompt="[web] twice", stream=True)
    assert response.is_success and not svc.sessions.live
    assert sum(e["type"] == "source.discovered" for e in history(api, response)) == 2
    assert api.get(RUN + response.headers[RID] + "?include=web_search.sources").json()["sources"]["data"]
    assert request(api, conversation=response.headers[CID]).is_success
    assert svc.sessions.live[response.headers[CID]].pool == "ordinary"


def test_tool_continuation_cleanup(env):
    api, svc, _, _ = env
    limit(svc, 1)
    tools = [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]
    first = request(api, "[tool]", VISUAL, tools=tools)
    assert first.headers[CID] in svc.sessions.live
    capacity_error(request(api, headers=VISUAL), "visual")
    result = [dict(type="function_call_output", call_id=first.json()["output"][0]["call_id"], output="ok")]
    assert request(api, result, VISUAL).status_code == 400
    reply = request(api, result)
    assert "Received client tool result" in reply.text and reply.headers[RID] == first.headers[RID]
    assert reply.headers[MODE] == "visual-once" and not svc.sessions.live


def test_explicit_answer_and_permission_cancel(env):
    api, svc, _, _ = env
    first = request(api, "[ask]", VISUAL)
    reply = request(api, "yes", conversation=first.headers[CID])
    assert reply.is_success and reply.headers[RID] == first.headers[RID] and not svc.sessions.live
    first = request(api, "[permission]", VISUAL)
    interaction = api.get(CONV + first.headers[CID] + "/interactions").json()["data"][0]
    decision = api.post(
        "/v1/harness/interactions/" + interaction["id"] + "/decision",
        json={"decision": "cancel", "operation_digest": interaction["operation_digest"]},
    )
    assert decision.is_success and not svc.sessions.live
    assert svc.db.conv(first.headers[CID])["shutdown"] == "visual_cancelled"


def test_image_replay_after_restart(deployment):
    headers = VISUAL | {"Idempotency-Key": "generated"}
    with gateway(deployment) as (api, svc, _, _):
        first = api.post(IMAGES, json=PNG, headers=headers)
        assert not svc.sessions.live
    with gateway(deployment) as (api, svc, _, _):
        assert api.post(IMAGES, json=PNG, headers=headers).content == first.content
        assert not svc.router.registry.starts
        assert api.get(CONV + first.headers[CID] + "/files").json()["data"]


def observe_transition(svc, monkeypatch, expected):
    reached = asyncio.Event()
    original = svc.transition

    def transition(run, status):
        original(run, status)
        if status == expected:
            reached.set()

    monkeypatch.setattr(svc, "transition", transition)
    return reached


def test_bound_images_queue_and_replay_cannot_close_next_worker(env, monkeypatch):
    api, svc, _, _ = env
    original = Mock.exchange
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]

    async def hold(driver, c, r):
        index = int(r["prompt"])
        entered[index].set()
        await release[index].wait()
        async for event in original(driver, c, r):
            yield event

    monkeypatch.setattr(Mock, "exchange", hold)

    async def run():
        def first_request():
            return api.client.post(IMAGES, json=dict(PNG, prompt="0"), headers={"Idempotency-Key": "first"})

        first = asyncio.create_task(first_request())
        await entered[0].wait()
        cid, first_lease = next(iter(svc.sessions.live.items()))
        queued = observe_transition(svc, monkeypatch, "queued")
        second = asyncio.create_task(
            api.client.post(IMAGES, json=dict(PNG, prompt="1"), headers={CID: cid})
        )
        await queued.wait()
        assert len(svc.db.pending(cid)) == 2 and not entered[1].is_set()
        release[0].set()
        result = await first
        await entered[1].wait()
        second_lease = svc.sessions.live[cid]
        assert second_lease is not first_lease and svc.router.registry.stops == 1
        assert cid in svc.sessions.timers and second_lease.pool == "visual"
        assert (await first_request()).content == result.content
        assert svc.sessions.live[cid] is second_lease and second_lease.driver.healthy
        release[1].set()
        following = await second
        assert following.is_success and following.headers[CID] == result.headers[CID]
        assert following.headers[RID] != result.headers[RID]
        assert not svc.sessions.live and not svc.sessions.timers
        assert len(svc.router.registry.commands) == svc.router.registry.stops == 2

    api.runner.run(asyncio.wait_for(run(), 4))


@pytest.mark.parametrize("cancel", [False, True])
def test_image_cleanup_after_disconnect(env, monkeypatch, cancel):
    api, svc, _, _ = env
    running = observe_transition(svc, monkeypatch, "running")

    async def run():
        client = asyncio.create_task(api.client.post(IMAGES, json=dict(PNG, prompt="[hold]")))
        await running.wait()
        cid, lease = next(iter(svc.sessions.live.items()))
        rid = lease.visual_run
        task = svc.tasks[cid]
        client.cancel()
        await asyncio.gather(client, return_exceptions=True)
        assert svc.db.run(rid)["status"] == "running" and lease.state == "busy"
        if cancel:
            assert (await api.client.post(RUN + rid + "/cancel")).is_success
        else:
            svc.router.registry.hold.set()
        await task
        assert svc.db.conv(cid)["shutdown"] == ("visual_cancelled" if cancel else "visual_completed")
        assert len(svc.db.run(rid)["artifacts"]) == (0 if cancel else 1)
        assert not svc.sessions.live and svc.router.registry.stops == 1

    api.runner.run(asyncio.wait_for(run(), 3))


def test_failed_image_releases_worker(env, monkeypatch):
    api, svc, _, _ = env

    async def reject(*args):
        raise Fault(400, "fixture", "Generation refused.")
        yield

    monkeypatch.setattr(Mock, "exchange", reject)
    response = api.post(IMAGES, json=PNG)
    assert response.status_code == 400
    assert svc.db.conv(response.headers[CID])["shutdown"] == "visual_failed"
    assert not svc.sessions.live and svc.router.registry.stops == 1


def test_dashboard_capacity_scope_and_memory(env, tmp_path):
    api, svc, keys, _ = env
    first = request(api, "[ask]", VISUAL)
    request(api)
    cid = first.headers[CID]
    group = Group.__new__(Group)
    group.root = tmp_path
    lease = svc.sessions.live[cid]
    lease.driver.channel = SimpleNamespace(job=group)
    assert api.get(DASH).json()["capacity"] is None
    assert api.get(DASH, headers=keys[2]).json()["data"] == []
    svc.cfg.key_policies["personal"].scopes.add("dashboard:host")
    assert api.get(DASH).json()["capacity"]["memory_bytes"] is None
    (tmp_path / "memory.current").write_text(str(42 * 2**20))
    snap = api.get(DASH).json()
    cap = snap["capacity"]
    assert (cap["ordinary"], cap["visual"], cap["reserved_used"], cap["available"]) == (1, 1, 1, 18)
    assert cap["memory_sample_count"] == 1 and cap["memory_bytes"] == 42 * 2**20
    idx = next(i for i, r in enumerate(snap["data"]) if r["id"] == cid)
    item = snap["data"][idx]
    assert item["memory_bytes"] == 42 * 2**20 and not item["reclaimable"] and item["automatic_cleanup"]
    view = render(snap, idx).plain
    assert "2/20 occupied" in view and "Visual" in view and "42 MiB" in view
    assert api.get(DASH + "?limit=1").json()["capacity"] == cap


def test_fifty_workflows_retain_only_interactive_workers(env):
    api, svc, _, _ = env
    svc.cfg.key_policies["personal"].max_daily_images = 50
    cid = request(api).headers[CID]
    lease = svc.sessions.live[cid]
    for n in range(50):
        if n % 5 == 0:
            assert request(api, conversation=cid).is_success
        assert chat(api, prompt=f"prompt {n}", headers=VISUAL, stream=True).is_success
        assert api.post(IMAGES, json=PNG).is_success
        assert svc.sessions.live == {cid: lease}
        assert set(svc.sessions.timers) == {cid}
        assert set(svc.sessions.epoch) == {cid}
        assert not svc.sessions.locks
    assert svc.router.registry.starts == 101 and svc.router.registry.stops == 100
    assert svc.db.sql("select count(*) from files where purpose='assistants_output'").fetchone()[0] == 50


@pytest.mark.parametrize("endpoint,body,headers", [(RESP, {"input": "hello"}, VISUAL), (IMAGES, PNG, {})])
def test_two_simultaneous_visual_workers_at_ordinary_limit(env, monkeypatch, endpoint, body, headers):
    api, svc, _, _ = env
    for _ in range(18):
        assert request(api).is_success
    workers = svc.sessions.live.copy()
    entered = asyncio.Event()
    release = asyncio.Event()
    start = Mock.start
    close = Mock.close
    peak = 0

    async def slow_start(driver, c, r):
        nonlocal peak
        peak = max(peak, len(svc.sessions.live))
        if len(svc.sessions.live) == 20:
            entered.set()
        await release.wait()
        return await start(driver, c, r)

    async def slow_close(driver):
        await asyncio.sleep(0.01)
        await close(driver)

    monkeypatch.setattr(Mock, "start", slow_start)
    monkeypatch.setattr(Mock, "close", slow_close)

    async def run():
        tasks = [
            asyncio.create_task(api.client.post(endpoint, json=body, headers=headers)) for _ in range(3)
        ]
        await entered.wait()
        await asyncio.sleep(0)
        assert sum(lease.state == "starting" for lease in svc.sessions.live.values()) == 2
        cap = svc.sessions.capacity()
        assert cap["reserved_used"] == 2 and cap["occupied"] == 20
        assert svc.db.sql("select count(*) from runs where status='queued'").fetchone()[0] == 3
        release.set()
        assert all(r.is_success for r in await asyncio.gather(*tasks))

    api.runner.run(asyncio.wait_for(run(), 3))
    assert peak == 20 and svc.sessions.live == workers


def test_concurrent_reclamation_no_double_claim(env, monkeypatch):
    api, svc, _, _ = env
    limit(svc, 2)
    old = [request(api).headers[CID] for _ in range(2)]
    shutdowns = []
    close = Mock.close

    async def closing(driver):
        shutdowns.append(driver)
        assert len(svc.sessions.live) <= 2
        await asyncio.sleep(0.01)
        await close(driver)

    monkeypatch.setattr(Mock, "close", closing)

    async def two():
        return await asyncio.gather(*(api.client.post(RESP, json={"input": "new"}) for _ in range(2)))

    assert all(r.is_success for r in api.runner.run(asyncio.wait_for(two(), 3)))
    assert len(set(shutdowns)) == len(shutdowns) == 2
    assert len(svc.sessions.live) == 2 and not set(svc.sessions.live).intersection(old)


def test_pause_during_reclamation_does_not_fail_or_dispatch(env, monkeypatch):
    api, svc, _, _ = env
    limit(svc, 1)
    assert request(api).is_success
    closing, release = asyncio.Event(), asyncio.Event()
    close = Mock.close

    async def delay(driver):
        closing.set()
        await release.wait()
        await close(driver)

    monkeypatch.setattr(Mock, "close", delay)

    async def run():
        call = asyncio.create_task(api.client.post(RESP, json={"input": "new"}, headers=VISUAL))
        await closing.wait()
        cid, rid = svc.db.sql("SELECT cid,id FROM runs WHERE status='queued'").fetchone()
        task = svc.tasks[cid]
        assert (await api.client.post(RUN + rid + "/pause")).is_success
        release.set()
        await task
        assert (await call).status_code == 409
        assert svc.db.run(rid)["status"] == "paused"
        assert not svc.sessions.live and len(svc.router.registry.commands) == 1
        assert (await api.client.post(RUN + rid + "/cancel")).is_success
        assert not svc.sessions.timers

    api.runner.run(asyncio.wait_for(run(), 3))


def test_reclamation_preserves_blocked_and_paused_workers(env):
    api, svc, _, _ = env
    limit(svc, 2)
    a = request(api).headers[CID]
    b = request(api, "[ask]").headers[CID]
    path = svc.db.workspace(a).parent / "state" / "checkpoint.json"
    path.write_text("damaged")
    capacity_error(request(api), "ordinary")
    assert set(svc.sessions.live) == {a, b}
    # Protected even if a paused/interrupted worker reports idle.
    r = svc.db.pending(b)[0]
    svc.db.sql("UPDATE interactions SET status='resolved' WHERE cid=?", b)
    for state in ("paused", "interrupted"):
        svc.transition(r, state)
        capacity_error(request(api, headers=VISUAL), "visual")
        assert set(svc.sessions.live) == {a, b}


def test_cancel_running_visual_and_client_disconnect(env, monkeypatch):
    api, svc, _, _ = env
    executing = asyncio.Event()
    original = Mock.exchange

    async def observe(driver, c, r):
        async for event in original(driver, c, r):
            executing.set()
            yield event

    monkeypatch.setattr(Mock, "exchange", observe)

    async def run():
        call = asyncio.create_task(api.client.post(RESP, json={"input": "[hold]"}, headers=VISUAL))
        await executing.wait()
        rid = svc.router.registry.commands[-1][0]
        cid = svc.db.run(rid)["conversation_id"]
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        assert svc.db.run(rid)["status"] == "running" and cid in svc.sessions.live
        res = await api.client.post(RUN + rid + "/cancel")
        assert res.is_success and res.json()["status"] == "cancelled"
        assert cid not in svc.sessions.live and svc.router.registry.stops == 1

    api.runner.run(asyncio.wait_for(run(), 3))


def test_cancel_visual_during_startup(env, monkeypatch):
    api, svc, _, _ = env
    started, release = asyncio.Event(), asyncio.Event()
    start = Mock.start

    async def delay(driver, c, r):
        started.set()
        await release.wait()
        return await start(driver, c, r)

    monkeypatch.setattr(Mock, "start", delay)

    async def run():
        call = asyncio.create_task(api.client.post(RESP, json={"input": "hello"}, headers=VISUAL))
        await started.wait()
        cid = next(iter(svc.sessions.live))
        rid = svc.db.pending(cid)[0]["id"]
        cancel = asyncio.create_task(api.client.post(RUN + rid + "/cancel"))
        await asyncio.sleep(0.01)
        release.set()
        assert (await cancel).is_success
        assert (await call).status_code == 409
        assert not svc.router.registry.commands and not svc.sessions.live

    api.runner.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("headers", [VISUAL, {}])
def test_visual_failures_and_uncertain_image(env, monkeypatch, headers):
    api, svc, _, _ = env
    with monkeypatch.context() as m:

        async def fail(*_):
            raise Fault(400, "fixture", "refused")

        m.setattr(Mock, "start", fail)
        result = request(api, headers=VISUAL)
        assert result.status_code == 400 and not svc.sessions.live
    failed = api.post(IMAGES, json=dict(PNG, prompt="[crash]"), headers=headers)
    assert failed.status_code == 502 and not svc.sessions.live
    rid = failed.headers[RID]
    assert svc.db.run(rid)["uncertain"]
    assert api.post(RUN + rid + "/resume", json={"side_effects_reconciled": True}).status_code == 409
    assert len(svc.router.registry.commands) == 1


@pytest.mark.parametrize("headers", [VISUAL, {}])
def test_visual_wait_for_close_and_duplicate(env, monkeypatch, headers):
    api, svc, _, _ = env
    started, release = asyncio.Event(), asyncio.Event()
    close = Mock.close

    async def delay(driver):
        started.set()
        await release.wait()
        await close(driver)

    monkeypatch.setattr(Mock, "close", delay)

    async def run():
        def submit():
            return asyncio.create_task(
                api.client.post(IMAGES, json=PNG, headers=headers | {"Idempotency-Key": "once"})
            )

        first = submit()
        await started.wait()
        retry = submit()
        await asyncio.sleep(0.05)
        assert not first.done() and not retry.done()
        assert svc.sessions.capacity()["visual"] == 1
        release.set()
        a, b = await asyncio.gather(first, retry)
        assert a.content == b.content and a.is_success
        assert not svc.sessions.live and svc.router.registry.starts == svc.router.registry.stops == 1

    api.runner.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("mode", [VISUAL, {}])
def test_close_failure_keeps_slot_but_preserves_output(env, monkeypatch, mode):
    api, svc, _, _ = env
    limit(svc, 1)
    headers = mode | {"Idempotency-Key": "release"}

    async def fail(_):
        raise OSError("close failed")

    with monkeypatch.context() as m:
        m.setattr(Mock, "close", fail)
        response = api.post(IMAGES, json=PNG, headers=headers)
        assert response.is_success
        cid = response.headers[CID]
        assert svc.sessions.live[cid].cleanup_failed
        assert api.post(IMAGES, json=PNG, headers=headers).content == response.content
        capacity_error(request(api, headers=VISUAL), "visual")
        row = next(row for row in api.get(DASH).json()["data"] if row["id"] == cid)
        assert row["cleanup_failed"] and row["actions"] == ["stop"]
    assert api.post(SESSIONS + cid + "/stop").is_success and not svc.sessions.live
    assert len(svc.router.registry.commands) == 1
