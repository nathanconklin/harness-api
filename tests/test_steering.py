"""Steering is independent of prompt admission, pending replies and run controls."""

import asyncio
import io
import json
import zipfile

import pytest
from conftest import gateway
from test_application_key import install

from harness_api.adapters.context import text_input
from harness_api.adapters.mock import Mock
from harness_api.adapters.steering import SteeringResult
from harness_api.config import CODEX
from harness_api.services import portable

RUN = "/v1/harness/runs/"
CONV = "/v1/harness/conversations/"


def spin(api):
    api.runner.run(asyncio.sleep(0.01))


def start(env, mode="normal", message="[hold]"):
    api, svc, _, _ = env
    cid = api.post("/v1/conversations", json={}).json()["id"]
    response = api.post(CONV + cid + "/runs", json={"mode": mode, "input": message})
    assert response.status_code == 202, response.text
    rid = response.json()["id"]
    spin(api)
    return cid, rid, api.get(RUN + rid).json()["steering"]["active_turn_id"]


def headers(token, key="unique"):
    return {"X-Harness-Turn-Id": token, "Idempotency-Key": key}


def send(api, rid, token, message="Pause.", key="unique", who=None):
    return api.post(
        RUN + rid + "/steer", json={"message": message}, headers=headers(token, key) | (who or {})
    )


@pytest.mark.parametrize("mode", ["normal", "plan", "goal"])
def test_steer_order_replay_and_identity(env, mode):
    api, svc, who, t = env
    cid, rid, token = start(env, mode)
    lease = svc.sessions.live[cid]
    before = svc.db.run(rid)
    deadline = svc.sessions.deadlines[cid]
    messages = ["Pause.", "Continue.", "  /goal\n😀/plan  ", "Ask for permission first.", "Pause."]

    async def concurrent():
        return await asyncio.gather(
            *(
                api.client.post(
                    RUN + rid + "/steer", json={"message": messages[i]}, headers=headers(token, str(i))
                )
                for i in (0, 1, 2, 3, 4, 1, 3)
            )
        )

    result = api.runner.run(concurrent())
    assert [r.status_code for r in result] == [202] * 5 + [200, 200]
    assert result[1].json()["id"] == result[5].json()["id"]
    assert send(api, rid, token, "changed", "2").status_code == 409
    assert send(api, rid, "turn_stale").json()["error"]["code"] == "turn_mismatch"
    assert send(api, rid, token, who=who[1]).status_code == 403
    assert send(api, rid, token, who=who[2]).status_code == 404
    spin(api)
    assert [msg.message for _, msg in svc.router.registry.interventions] == messages
    assert len({turn for turn, _ in svc.router.registry.interventions}) == 1
    assert svc.db.run(rid) == before
    assert svc.sessions.deadlines[cid] == deadline
    assert svc.sessions.live[cid] is lease
    assert len(svc.router.registry.commands) == 1
    assert not svc.db.conv(cid)["plans"]
    assert len(svc.db.conv(cid)["history"]) == 1
    svc.router.registry.hold.set()
    spin(api)
    records = api.get(CONV + cid + "/steering").json()["data"]
    assert [m["message"] for m in records] == messages
    assert all(m["status"] == "delivered" for m in records)
    assert send(api, rid, token, key="0").json() == records[0]
    assert send(api, rid, token, key="fresh").status_code == 409
    assert api.get(RUN + rid + "/steering/" + records[0]["id"]).json() == records[0]
    assert api.get(RUN + rid).json()["steering"]["active_turn_id"] is None
    events = api.get(
        CONV + cid + "/events?poll=true",
        headers={"Last-Event-ID": str(records[0]["received_event_seq"] - 1)},
    ).json()["data"]
    assert [e["type"] for e in events if e["data"].get("steering_id") == records[0]["id"]] == [
        "steering.received",
        "steering.sending",
        "steering.acknowledged",
        "steering.delivered",
    ]
    assert all(e["run_id"] == rid for e in events if e["type"].startswith("steering."))
    assert len(svc.router.registry.interventions) == 5


def test_application_steer_and_limited_replay(env, monkeypatch):
    api, svc, auth, _ = env
    app = install(svc)
    private, private_rid, _ = start(env)
    assert api.get(RUN + private_rid, headers=app).status_code == 404
    assert api.get(CONV + private + "/events?poll=true", headers=app).status_code == 404
    cid = api.post("/v1/conversations", json={}, headers=app).json()["id"]
    ready = asyncio.Event()
    original = Mock.exchange

    async def exchange(self, c, r):
        ready.set()
        async for event in original(self, c, r):
            yield event

    monkeypatch.setattr(Mock, "exchange", exchange)

    async def test():
        task = asyncio.create_task(
            api.client.post("/v1/responses", headers=app, json={"conversation": cid, "input": "[hold]"})
        )
        try:
            async with asyncio.timeout(2):
                await ready.wait()
            rid = svc.db.pending(cid)[0]["id"]
            view = (await api.client.get(RUN + rid, headers=app)).json()
            assert set(view) == {"id", "status", "conversation_id", "mode", "steering", "web_search"}
            assert (
                view["web_search"]["mode"] == "disabled" and "worker_fingerprint" not in view["web_search"]
            )
            token = view["steering"]["active_turn_id"]
            res = await api.client.post(
                RUN + rid + "/steer", headers=app | headers(token), json={"message": "Explain."}
            )
            assert res.status_code == 202, res.text
            assert (await api.client.post(RUN + rid + "/pause", headers=app)).status_code == 403
            for suffix in ("/events?poll=true", "/steering?limit=5"):
                path = CONV + cid + suffix
                assert (await api.client.get(path, headers=app)).status_code == 400
                assert (
                    await api.client.get(path + "&run_id=" + private_rid, headers=app)
                ).status_code == 404
                page = (await api.client.get(path + "&run_id=" + rid, headers=app)).json()["data"]
                assert page and all(e["run_id"] == rid for e in page)
        finally:
            svc.router.registry.hold.set()
            await task

    api.runner.run(test())


@pytest.mark.parametrize("state", ["pause", "cancel", "[ask]", "[permission]", "finished"])
def test_blocked_states_do_not_answer_or_control(env, state):
    api, svc, auth, t = env
    cid, rid, token = start(env, message=state if state.startswith("[") else "[hold]")
    if state == "finished":
        svc.router.registry.hold.set()
        spin(api)
    if state in ("pause", "cancel"):
        assert api.post(RUN + rid + "/" + state).is_success
    original = svc.db.run(rid)
    assert send(api, rid, token or "expired", "yes").status_code == 409
    assert svc.db.run(rid) == original
    assert not svc.router.registry.interventions


def test_validation_and_unsupported(env):
    api, svc, auth, t = env
    cid, rid, token = start(env)
    path = RUN + rid + "/steer"
    for payload in (
        {},
        {"message": " "},
        {"message": True},
        {"message": "\x1b"},
        {"message": "ok", "answer": "yes"},
        {"message": "Bearer abcdefghijklmnopqrstuv"},
    ):
        assert api.post(path, json=payload, headers=headers(token)).status_code == 400
    assert api.post(path, json={"message": "ok"}).status_code == 400
    assert send(api, rid, token, "ü" * 16385).status_code == 413
    svc.router.registry.reports[CODEX]["features"].remove("steering")
    assert api.post(path, json={"message": "ok"}).status_code == 501
    assert not svc.router.registry.interventions


def test_transport_loss_no_replay_and_portability(deployment, monkeypatch):
    with gateway(deployment) as env:
        api, svc, _, _ = env
        cid, rid, token = start(env)
        assert send(api, rid, token, "Remember oranges").status_code == 202
        spin(api)

        async def ambiguous(self, instruction, target):
            return SteeringResult("uncertain", "ack_lost")

        monkeypatch.setattr(Mock, "steer", ambiguous)
        receipt = send(api, rid, token, "lost", "second").json()
        spin(api)
        assert send(api, rid, token, "lost", "second").json()["status"] == "uncertain"
        svc.router.registry.hold.set()
        spin(api)
        c = svc.db.conv(cid)
        bound = dict(c, interventions=svc.db.delivered(cid))
        ctx = text_input(bound, dict(mode="normal", prompt="new", attempt=2), True)
        assert ctx.count("Remember oranges") == 1 and "lost" not in ctx
        assert "Remember oranges" not in text_input(bound, dict(mode="normal", prompt="new"), False)
        assert portable.snapshot(svc.db, c)["format"] == 3
        archive = api.post(CONV + cid + "/export").content
        m = json.loads(zipfile.ZipFile(io.BytesIO(archive)).read("manifest.json"))
        assert len(m["steering"]) == 2 and "native_turn_id" not in str(m)
        imported = api.post("/v1/harness/conversations/import", content=archive).json()["id"]
        restored = api.get(CONV + imported + "/imported").json()["steering"]
        assert restored[0]["rid"] != rid and restored[0]["id"] != m["steering"][0]["id"]
        assert not svc.db.delivered(imported)
        svc.db.sql("UPDATE steering_instructions SET status='sending' WHERE id=?", receipt["id"])
    with gateway(deployment) as (api, svc, _, _):
        assert send(api, rid, token, "lost", "second").json()["status"] == "uncertain"
        assert not svc.router.registry.interventions


def test_native_timeout_and_capacity(env, monkeypatch):
    api, svc, _, _ = env
    svc.cfg.limits.steering_pending = 1

    async def hanging(self, instruction, target):
        await asyncio.Event().wait()

    monkeypatch.setattr(Mock, "steer", hanging)
    cid, rid, token = start(env)
    assert send(api, rid, token).status_code == 202
    assert send(api, rid, token, key="full").status_code == 429
    svc.router.registry.hold.set()
    spin(api)
    assert send(api, rid, token).json()["status"] == "uncertain"
    assert svc.db.run(rid)["status"] == "completed"


def test_sse_disconnect_and_resume(env):
    from starlette.requests import Request

    from harness_api.api.resources import events

    api, svc, _, _ = env
    cid, rid, token = start(env)
    who = svc.auth.current(svc.db.run(rid)["kid"])

    async def read_through(kind, cursor=0):
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "app": api.client._transport.app,
                "state": {"who": who},
                "headers": [(b"last-event-id", str(cursor).encode())],
                "query_string": ("run_id=" + rid).encode(),
            }
        )
        stream = (await events(cid, request)).body_iterator
        result = []
        try:
            async with asyncio.timeout(2):
                async for line in stream:
                    if line.startswith(":"):
                        continue
                    event = json.loads(line.split("data: ", 1)[1])
                    result.append(event)
                    if event["type"] == kind:
                        return result
        finally:
            await stream.aclose()

    opened = api.runner.run(read_through("turn.steering_opened"))[-1]
    assert opened["data"]["turn_id"] == token
    assert send(api, rid, token).status_code == 202
    spin(api)
    messages = api.runner.run(read_through("steering.delivered", opened["id"]))
    assert all(e["id"] > opened["id"] and e["run_id"] == rid for e in messages)
    assert len(svc.router.registry.interventions) == 1
    svc.router.registry.hold.set()
    spin(api)
    assert svc.db.run(rid)["status"] == "completed"


def test_scope_revoked_while_queued(env, monkeypatch):
    api, svc, _, _ = env
    release = asyncio.Event()
    original = Mock.steer

    async def delay(self, instruction, target):
        await release.wait()
        return await original(self, instruction, target)

    monkeypatch.setattr(Mock, "steer", delay)
    cid, rid, token = start(env)
    assert send(api, rid, token).status_code == 202
    second = send(api, rid, token, key="two").json()
    svc.cfg.key_policies["personal"].scopes.discard("runs:steer")
    release.set()
    spin(api)
    assert send(api, rid, token, key="three").status_code == 403
    assert not api.get(RUN + rid).json()["steering"]["active_turn_id"]
    assert api.get(RUN + rid + "/steering/" + second["id"]).json()["status"] == "rejected"
    assert len(svc.router.registry.interventions) == 1


def test_timeout_closes_only_current_admission(env, monkeypatch):
    api, svc, _, _ = env
    svc.cfg.limits.steering_ack = 0.1
    calls = []

    async def hung(self, instruction, target):
        calls.append(instruction.id)
        await asyncio.Event().wait()

    monkeypatch.setattr(Mock, "steer", hung)
    cid, rid, token = start(env)
    first = send(api, rid, token).json()
    second = send(api, rid, token, key="next").json()
    api.runner.run(asyncio.wait_for(svc.steering.windows[rid].task, 2))
    assert calls == [first["id"]]
    assert svc.db.run(rid)["status"] == "running"
    assert not api.get(RUN + rid).json()["steering"]["available"]
    assert send(api, rid, token).json()["status"] == "uncertain"
    assert api.get(RUN + rid + "/steering/" + second["id"]).json()["status"] == "rejected"
    page = api.get(CONV + cid + "/steering", params={"limit": 1}).json()
    assert page["has_more"] and page["next_cursor"] == first["id"]
    assert (
        api.get(CONV + cid + "/steering", params={"after": first["id"]}).json()["data"][0]["id"]
        == second["id"]
    )
    svc.router.registry.hold.set()
    spin(api)
    assert svc.db.run(rid)["status"] == "completed"


def test_upgrade_sqlite_v2_keeps_existing_conversation(deployment):
    import sqlite3

    cfg, _, _ = deployment
    with gateway(deployment) as (api, svc, _, _):
        cid = api.post("/v1/conversations", json={"metadata": {"project": "original"}}).json()["id"]
    # Recreate the previous schema on the disposable deployment only.
    db = sqlite3.connect(cfg.data_root / "harness.sqlite3")
    try:
        db.executescript("DROP TABLE steering_instructions; PRAGMA user_version=2;")
    finally:
        db.close()
    with gateway(deployment) as (api, svc, _, _):
        assert svc.db.sql("PRAGMA user_version").fetchone()[0] == 6
        assert svc.db.conv(cid)["metadata"] == {"project": "original"}
        assert api.get(CONV + cid + "/steering").json()["data"] == []
        rid = api.post(CONV + cid + "/runs", json={"input": "[hold]"}).json()["id"]
        spin(api)
        token = api.get(RUN + rid).json()["steering"]["active_turn_id"]
        assert send(api, rid, token).status_code == 202
        svc.router.registry.hold.set()
        spin(api)
        assert not svc.db.sql("PRAGMA foreign_key_check").fetchall()
