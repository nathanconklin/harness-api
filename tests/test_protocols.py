import base64
import json

import pytest

from harness_api.adapters.native import Native
from harness_api.config import AGY, CLAUDE, CODEX, IMAGE, Policy
from harness_api.services.files import fixture_png


class Transcript:
    """Scripted vendor protocol transport. The real adapter decodes all messages."""

    def __init__(self, packets):
        self.packets = iter(packets)
        self.sent = []

    async def send(self, data):
        self.sent.append(data)

    async def receive(self):
        return next(self.packets)

    async def launch(self, *args):
        self.launch_args = args


@pytest.mark.parametrize("route", [CODEX, CLAUDE, AGY, IMAGE])
def test_wire_protocol(env, route):
    client, svc, auth, t = env
    who = svc.auth.verify([auth[0]["Authorization"]], "test")
    c = svc.db.new(who.owner, route)
    endpoint = "images" if route == IMAGE else "chat"
    run = svc.router.settings(who, {"model": route}, endpoint)
    run.update(prompt="do not place this in argv", mode="image" if route == IMAGE else "normal")
    svc.cfg.harnesses[run["adapter"]].executable[svc.cfg.execution_profile] = "/fixture"
    driver = Native(svc.cfg, route, svc.db.workspace(c["id"]), [])
    if route in (CODEX, IMAGE):
        ready = [
            {"id": 1, "result": {}},
            {"id": 2, "result": {"account": {"type": "chatgpt"}}},
            {"id": 3, "result": {"thread": {"id": "thread"}}},
            {"id": 4, "result": {"turn": {"id": "turn"}}},
        ]
        if route == IMAGE:
            item = dict(id="image", type="imageGeneration")
            data = [
                dict(method="item/started", params={"item": item, "threadId": "thread", "turnId": "turn"}),
                dict(
                    method="item/completed",
                    params={
                        "item": dict(
                            item, status="completed", result=base64.b64encode(fixture_png()).decode()
                        ),
                        "threadId": "thread",
                        "turnId": "turn",
                    },
                ),
            ]
        else:
            data = [
                {
                    "method": "item/agentMessage/delta",
                    "params": {"delta": "visible", "threadId": "thread", "turnId": "turn"},
                }
            ]
        packets = (
            ready
            + data
            + [dict(method="turn/completed", params={"turn": {"id": "turn", "status": "completed"}})]
        )
    elif route == AGY:
        packets = [
            {"id": 1, "result": {"protocolVersion": 1}},
            {"id": 2, "result": {"sessionId": "agy-1"}},
            {"id": 3, "result": {}},
            {"id": 4, "result": {}},
            dict(
                method="session/update",
                params=dict(
                    sessionId="agy-1",
                    update=dict(
                        sessionUpdate="agent_message_chunk", content={"type": "text", "text": "visible"}
                    ),
                ),
            ),
            {"id": 5, "result": {"stopReason": "end_turn"}},
        ]
    else:
        packets = [
            {
                "type": "stream_event",
                "session_id": "c-1",
                "event": {"delta": {"type": "thinking_delta", "thinking": "private"}},
            },
            {
                "type": "stream_event",
                "session_id": "c-1",
                "event": {"delta": {"type": "text_delta", "text": "visible"}},
            },
            {"type": "result", "subtype": "success", "session_id": "c-1"},
        ]
    driver.channel = Transcript(packets)

    async def exercise():
        await driver.start(c, run)
        return [event async for event in driver.turn(c, run)]

    result = client.runner.run(exercise())
    if route == IMAGE:
        assert base64.b64decode(result[0]["data"]) == fixture_png()
    else:
        assert result == [{"type": "text", "text": "visible"}]
    assert run["prompt"] not in str(driver.channel.launch_args)
    assert auth[0]["Authorization"] not in str(driver.channel.sent)


def test_browser_tool_continuation(env):
    client, svc, auth, t = env
    svc.cfg.key_policies["chatbot"] = Policy(
        chatbot=True,
        scopes={
            "models:read",
            "runs:execute",
            "conversations:read",
            "conversations:write",
            "settings:override_effort",
        },
        allowed_routes={CODEX},
    )
    headers = {"Authorization": "Bearer " + svc.auth.issue("alice", "test", "chatbot")}
    schema = {
        "type": "function",
        "function": {
            "name": "document_search",
            "description": "Search documents",
            "parameters": {
                "type": "object",
                "required": ["query"],
                "properties": {"query": {"type": "string"}},
                "additionalProperties": False,
            },
        },
    }
    body = dict(
        model=CODEX,
        stream=True,
        max_tokens=16384,
        reasoning_effort="medium",
        params={"function_calling": "native"},
        tools=[schema],
        messages=[
            {"role": "system", "content": "Research safely."},
            {"role": "user", "content": "[tool] find a document"},
            {"role": "system", "content": "Tool calls used 0/32"},
        ],
    )
    url = "/v1/chat/completions"
    r = client.post(url, json=body, headers=headers)
    assert r.status_code == 200, r.text
    frames = [json.loads(x[6:]) for x in r.text.splitlines() if x.startswith("data: {")]
    call = frames[1]["choices"][0]["delta"]["tool_calls"][0]
    assert frames[-1]["choices"][0]["finish_reason"] == "tool_calls"
    body["messages"] += [
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call["id"], "content": "actual returned evidence"},
        {"role": "system", "content": "Tool calls used 1/32"},
    ]
    assert (
        client.post(
            url, json=body, headers={"Authorization": "Bearer " + svc.auth.issue("bob", "test", "chatbot")}
        ).status_code
        == 404
    )
    continued = client.post(url, json=body, headers=headers)
    assert "Received client tool result." in continued.text, continued.text
    assert r.headers["x-harness-run-id"] == continued.headers["x-harness-run-id"]
    assert client.post(url, json=body, headers=headers).status_code == 409
    changed = client.post(url, json=dict(body, features={"web_search": True}), headers=headers)
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "search_policy_locked"
