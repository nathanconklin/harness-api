"""Offline reproductions of abandoned client tools and unbound clarifications."""

import pytest
from conftest import gateway
from test_app_steering import controller as controller
from test_application_key import install
from test_web_search import chatbot_tools as chatbot_tools

from harness_api.common import utc
from harness_api.config import CODEX
from harness_api.terminal import render

CHAT = "/v1/chat/completions"
DASHBOARD = "/v1/harness/dashboard"
MODE = {"X-Harness-Interaction-Mode": "stateless"}
KEY = {"Idempotency-Key": "synthetic-identity"}
TOOL = {
    "type": "function",
    "function": {
        "name": "lookup",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
    },
}


def body(prompt, **kwargs):
    return dict(model=CODEX, messages=[dict(role="user", content=prompt)], **kwargs)


def begin(api, headers=MODE):
    payload = body("[tool] private input", tools=[TOOL])
    result = api.post(CHAT, headers=headers, json=payload)
    assert result.is_success, result.text
    choice = result.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    payload["messages"].extend(
        [choice["message"], dict(role="tool", tool_call_id=call["id"], content="result")]
    )
    return (
        result.headers["x-harness-conversation-id"],
        result.headers["x-harness-run-id"],
        call["id"],
        payload,
    )


def test_stateless_codex_bridge_and_clarification(env, controller, chatbot_tools, monkeypatch):
    api, svc, _, clock = env
    monkeypatch.delenv("HARNESS_API_KEY", raising=False)
    headers = {**install(svc), **MODE}
    original = controller.send
    question = "Which example should I use?"

    async def respond(event):
        await original(event)
        if event.get("packet", {}).get("method") == "turn/start":
            clock.value += 12
            controller.tool("python_analysis", code="print(1)")
        elif event["op"] == "result":
            controller.stop(question)

    controller.send = respond
    svc.cfg.limits.wait = 2
    payload = body(
        "Analyze this",
        reasoning_effort="xhigh",
        params={"function_calling": "native"},
        features={"web_search": False},
        tools=chatbot_tools[-1:],
    )
    result = api.post(CHAT, json=payload, headers=headers)
    assert result.is_success, result.text
    assert not {"document_search", "document_read", "harness_question", "harness_questions"}.intersection(
        controller.allowed
    )
    assert "harness_progress" in controller.allowed
    turn = next(p for p in controller.requests if p["method"] == "turn/start")
    assert "final assistant reply" in turn["params"]["input"][0]["text"]
    rid = result.headers["x-harness-run-id"]
    run = svc.db.run(rid)
    assert run["tool_result_due"] == clock.now() + 1800
    assert run["effective"]["reasoning_effort"] == "xhigh"
    assistant = result.json()["choices"][0]["message"]
    call = assistant["tool_calls"][0]
    payload["messages"].extend([assistant, dict(role="tool", tool_call_id=call["id"], content="1")])
    final = api.post(CHAT, json=payload, headers=headers)
    assert final.is_success, final.text
    assert final.headers["x-harness-run-id"] == rid
    choice = final.json()["choices"][0]
    assert choice["finish_reason"] == "stop" and choice["message"]["content"].strip() == question
    assert svc.db.run(rid)["status"] == "completed"
    assert not svc.db.pending(run["conversation_id"])
    assert "tool_result_due" not in svc.db.run(rid)
    assert not api.get(DASHBOARD).json()["counts"]["waiting"]


def test_fresh_follow_up_uses_supplied_history(env):
    api, svc, _, _ = env
    first = api.post(CHAT, json=body("[ask]", stream=True), headers=MODE)
    assert first.is_success and "Which storage strategy" in first.text
    assert svc.db.run(first.headers["x-harness-run-id"])["status"] == "completed"
    history = body("[ask]")["messages"] + [
        dict(role="assistant", content="Which storage strategy should the project use?"),
        dict(role="user", content="[history]"),
    ]
    final = api.post(CHAT, json=dict(model=CODEX, messages=history), headers=MODE)
    assert "Which storage strategy" in final.json()["choices"][0]["message"]["content"]
    assert final.headers["x-harness-conversation-id"] != first.headers["x-harness-conversation-id"]


@pytest.mark.parametrize("stop", [False, True])
def test_tool_deadline_before_and_after_sweep(env, stop):
    api, svc, _, clock = env
    svc.cfg.session_idle_timeout_seconds = 45
    cid, rid, iid, reply = begin(api, {**MODE, **KEY})
    if stop:
        assert api.post(f"/v1/harness/sessions/{cid}/stop").is_success
    packet = api.get(DASHBOARD).json()
    row = packet["data"][0]
    assert row["status"] == "waiting" and row["waiting_for"] == "tool"
    assert row["wait_expires_at"] == utc(clock.now() + 45)
    assert bool(row["session_id"]) != stop
    assert "cancel" in row["actions"] and "private input" not in str(packet)
    text = render(packet, 0).plain
    assert f"Waiting for tool · Worker {'stopped' if stop else 'active'}" in text
    assert row["wait_expires_at"] in text
    clock.value += 45
    for _ in range(2):
        late = api.post(CHAT, headers=MODE, json=reply)
        assert late.status_code == 409 and late.json()["error"]["code"] == "tool_result_expired"
        replay = api.post(CHAT, headers={**MODE, **KEY}, json=body("[tool] private input", tools=[TOOL]))
        assert replay.status_code == 409
        api.runner.run(svc.expire_tool_waits())
    assert cid not in svc.sessions.live and not svc.db.pending(cid)
    assert svc.db.run(rid)["status"] == "cancelled"
    assert svc.db.interaction(iid, "alice")["status"] == "cancelled"
    assert (
        svc.db.sql("SELECT count(*) FROM events WHERE rid=? AND kind='run.cancelled'", rid).fetchone()[0]
        == 1
    )
    assert len(svc.router.registry.commands) == 1


@pytest.mark.parametrize("resume", [True, False])
def test_durable_wait_and_resolution_across_boot(deployment, resume):
    with gateway(deployment) as (api, svc, _, clock):
        cid, rid, iid, reply = begin(api)
        clock.value += 1799 if resume else 1800
    with gateway(deployment) as (api, svc, _, clock):
        assert not svc.sessions.live
        if resume:
            assert api.get(DASHBOARD).json()["data"][0]["waiting_for"] == "tool"
            assert api.post(CHAT, json=reply).status_code == 409
            result = api.post(CHAT, headers={**MODE, **KEY}, json=reply)
            assert result.is_success and "Received client tool result" in result.text
            clock.value += 2
            api.runner.run(svc.expire_tool_waits())
            assert api.post(CHAT, headers={**MODE, **KEY}, json=reply).json() == result.json()
            assert svc.db.run(rid)["status"] == "completed"
            assert svc.db.interaction(iid, "alice")["status"] == "resolved"
        else:
            assert not svc.db.pending(cid)
            assert svc.db.run(rid)["status"] == "cancelled"
            assert api.post(CHAT, headers=MODE, json=reply).status_code == 409
            assert not svc.router.registry.commands


def test_interactive_tools_questions_and_stateless_approvals_stay_pending(env):
    api, svc, auth, clock = env
    cid, _, _, reply = begin(api, {})
    assert api.post(CHAT, headers=MODE, json=reply).status_code == 409
    question = api.post(CHAT, json=body("[ask]"))
    permission = api.post(CHAT, headers=MODE, json=body("[permission]"))
    assert question.is_success and permission.is_success
    clock.value += 1801
    api.runner.run(svc.expire_tool_waits())
    packet = api.get(DASHBOARD).json()
    assert packet["counts"]["waiting"] == 3
    assert not api.get(DASHBOARD, headers=auth[2]).json()["data"]
    assert {r["waiting_for"] for r in packet["data"]} == {"answer", "approval", "tool"}
    assert all(r["wait_expires_at"] is None for r in packet["data"])
    assert "Which storage" not in str(packet) and "registered-mount" not in str(packet)
    assert api.post(CHAT, json=reply).is_success
    assert not svc.db.pending(cid)


def test_close_failure_does_not_strand_other_waits(env, monkeypatch):
    api, svc, _, clock = env
    cid, rid, _, _ = begin(api)
    other, _, _, _ = begin(api)

    async def fail():
        raise OSError("synthetic close failure")

    clock.value += 1800
    with monkeypatch.context() as patch:
        patch.setattr(svc.sessions.live[cid].driver, "close", fail)
        api.runner.run(svc.expire_tool_waits())
        assert svc.db.run(rid)["status"] == "cancelled"
        assert svc.sessions.live[cid].cleanup_failed
        assert other not in svc.sessions.live and not svc.db.pending(other)
    assert api.post(f"/v1/harness/sessions/{cid}/stop").is_success
    assert not svc.sessions.live


def test_cancel_before_expiry_preserves_later_worker(env):
    api, svc, _, clock = env
    cid, rid, _, reply = begin(api)
    assert api.post(f"/v1/harness/runs/{rid}/cancel").is_success
    assert api.post(CHAT, json=reply, headers=MODE).status_code == 409
    clock.value += 1700
    fresh = api.post(CHAT, json=body("new request"), headers={"X-Harness-Conversation-Id": cid})
    assert fresh.is_success
    lease = svc.sessions.live[cid]
    clock.value += 100
    api.runner.run(svc.expire_tool_waits())
    assert svc.sessions.live[cid] is lease and lease.driver.healthy
    assert svc.db.run(fresh.headers["x-harness-run-id"])["status"] == "completed"


def test_mode_and_idempotency_are_pinned(env):
    api, svc, _, _ = env
    data = body("hello")
    r = api.post(CHAT, json=data, headers={**MODE, **KEY})
    assert r.is_success
    assert api.post(CHAT, json=data, headers=KEY).status_code == 409
    cid = r.headers["x-harness-conversation-id"]
    for headers in [
        {"X-Harness-Interaction-Mode": "unknown"},
        {**MODE, "X-Harness-Session-Mode": "visual-once"},
        {**MODE, "X-Harness-Conversation-Id": cid},
        list(MODE.items()) * 2,
    ]:
        assert api.post(CHAT, json=data, headers=headers).status_code == 400
    assert (
        api.post(CHAT, json=body("hello", harness={"conversation_id": cid}), headers=MODE).status_code
        == 400
    )
    for command in ["/plan task", "/goal task"]:
        assert api.post(CHAT, json=body(command), headers=MODE).status_code == 400
    assert api.post("/v1/responses", json={"input": "hello"}, headers=MODE).status_code == 400
    assert api.post("/v1/images/generations", json={"prompt": "hello"}, headers=MODE).status_code == 400
    assert len(svc.router.registry.commands) == 1
