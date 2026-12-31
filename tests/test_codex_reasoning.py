"""Synthetic Codex transcripts. No login, executable or live model required."""

import asyncio
import json
import runpy
import sys

import httpx
import pytest
from test_app_steering import controller as controller
from test_chatbot_contract import CHATBOT
from test_steering import CONV, RUN, send, spin, start
from test_web_search import search as search

from harness_api.adapters.public_reasoning import DELTA, PART, PublicReasoning
from harness_api.config import CODEX, SUMMARY_LEVELS, CodexReasoning

CHAT = "/v1/chat/completions"
RESP = "/v1/responses"
BODY = dict(
    model=CODEX, reasoning_effort="xhigh", messages=[dict(role="user", content="Solve without search.")]
)
SECRET = "private-sentinel"


def frames(response):
    assert response.is_success, response.text
    return [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]


def delta(app, text, index=0, iid="r"):
    app.notice(DELTA, turnId=app.turn, itemId=iid, summaryIndex=index, delta=text)


def complete(app, *parts, iid="r"):
    app.notice(
        "item/completed",
        turnId=app.turn,
        item=dict(
            type="reasoning", id=iid, summary=list(parts), content=[SECRET], encrypted_content=SECRET
        ),
    )


def comment(app, text, iid="c", **kwargs):
    app.notice(
        "item/completed",
        turnId=app.turn,
        item=dict(type="agentMessage", phase="commentary", id=iid, text=text, **kwargs),
    )


def transcript(app):
    app.notice("item/started", turnId=app.turn, item=dict(type="reasoning", id="r", content=[SECRET]))
    app.notice("item/reasoning/textDelta", turnId=app.turn, delta=SECRET)
    app.notice("item/agentMessage/delta", turnId=app.turn, delta=SECRET)
    app.notice(DELTA, turnId="stale", itemId="r", summaryIndex=0, delta=SECRET)
    for invalid in (True, -1, {}, 1024):
        delta(app, SECRET, invalid)
    delta(app, "**Case A**\n\nCompare ")
    delta(app, "both sides")
    for _ in range(2):
        app.notice(PART, turnId=app.turn, itemId="r", summaryIndex=1)
    delta(app, "**Case B** ")
    complete(app, "**Case A**\n\nCompare both sides", "**Case B** verified.")
    complete(app, SECRET)
    delta(app, SECRET)
    comment(app, "I checked the boundary.")
    comment(app, SECRET)
    comment(app, SECRET, "moderated", moderation={"moderated": True})
    for phase in ("final_answer", None, "unknown"):
        app.notice(
            "item/completed",
            turnId=app.turn,
            item=dict(type="agentMessage", id="z", phase=phase, text=SECRET),
        )
    app.tool("harness_progress", message="Verifying the result.")
    complete(app, "Second check.", iid="s")
    app.stop("Answer 42.")


@pytest.fixture
def qualified(env, controller, monkeypatch):
    api, svc, _, _ = env
    rows = {level: dict(accepted=True, native_summary_observed=level != "none") for level in SUMMARY_LEVELS}
    svc.router.registry.reports[CODEX].update(
        transport="codex-app-server", reasoning={"mock-codex": {"xhigh": rows}}
    )
    original = controller.send
    controller.script = transcript

    async def run(event):
        await original(event)
        if event.get("packet", {}).get("method") == "turn/start" and controller.script:
            controller.script(controller)

    monkeypatch.setattr(controller, "send", run)
    return controller


def test_controller_projection():
    mod = runpy.run_path("scripts/codex-cli-linux.py")
    project = mod["public_item"]
    params = dict(turnId="t", threadId="th", itemId="i", summaryIndex=0, delta="Good", debug=SECRET)
    for method in (DELTA, PART):
        assert SECRET not in str(project(method, params, "auto"))
        assert not project(method, params, "none")
        assert not project(method, dict(params, summaryIndex=False), "auto")
    assert not project("item/reasoning/textDelta", params, "detailed")
    item = dict(type="reasoning", id="x", summary=["Good"], content=[SECRET], encryptedContent=SECRET)
    p = dict(params, item=item)
    assert project("item/completed", p, "detailed")["params"]["item"] == dict(
        type="reasoning", id="x", summary=["Good"]
    )
    item.update(type="agentMessage", phase="commentary", text="Hi")
    assert SECRET not in str(project("item/completed", p, "none"))
    for extra in (
        {"phase": None},
        {"phase": "final_answer"},
        {"moderation": {"moderated": True}},
        {"display": {"mode": "hide"}},
        {"questions": ["x"]},
        {"moderation": {"moderated": False, "display": {"mode": "block"}}},
    ):
        assert project("item/completed", dict(p, item=dict(item, **extra)), "auto") is None
    gate = mod["AppSubmission"]()
    gate.thread = "th"
    turn = dict(threadId="th", input=[dict(type="text", text="Hi")])
    for invalid in (None, "raw", 1):
        with pytest.raises(ValueError):
            gate.prepare_rpc(dict(id=1, method="turn/start", params=dict(turn, summary=invalid)))
    assert gate.prepare_rpc(
        dict(id=1, method="turn/start", params=dict(turn, summary="detailed", effort="xhigh"))
    )
    packet = dict(id=1, result=dict(turn=dict(id="t", items=[SECRET])))
    gate.observe(packet)
    assert packet == dict(id=1, result=dict(turn=dict(id="t")))


@pytest.mark.parametrize("stream", [True, False])
def test_chat_projection_and_replay(env, qualified, stream):
    api, svc, keys, _ = env
    payload = dict(BODY, stream=stream)
    headers = {"Idempotency-Key": "reasoning"}
    res = api.post(CHAT, json=payload, headers=headers)
    assert res.is_success and SECRET not in res.text, res.text
    assert api.post(CHAT, json=payload, headers=headers).text == res.text
    turns = [r["params"] for r in qualified.requests if r["method"] == "turn/start"]
    assert len(turns) == 1 and turns[0]["effort"] == "xhigh" and turns[0]["summary"] == "detailed"
    if stream:
        deltas = [frame["choices"][0]["delta"] for frame in frames(res)]
        activity = "".join(d.get("reasoning_content", "") for d in deltas)
        answer = "".join(d.get("content", "") for d in deltas)
        assert res.text.endswith("data: [DONE]\n\n")
    else:
        message = res.json()["choices"][0]["message"]
        activity, answer = message["reasoning_content"], message["content"]
    assert answer == "Answer 42."
    assert activity == (
        "**Status** Codex started working.\n\n**Case A**\n\nCompare both sides\n\n"
        "**Case B** verified.\n\n**Commentary** I checked the boundary.\n\n"
        "**Progress** Verifying the result.\n\nSecond check."
    )
    cid = res.headers["x-harness-conversation-id"]
    events = api.get(CONV + cid + "/events?poll=true").json()["data"]
    assert SECRET not in str(events)
    assert "".join(e["data"]["text"] for e in events if e["type"] == "activity.delta") == activity
    assert "Case A" not in str(svc.db.conv(cid)["history"])
    assert api.get(CONV + cid + "/events?poll=true", headers=keys[2]).status_code == 404


@pytest.mark.parametrize("stream", [True, False])
def test_standard_responses_and_storage(env, qualified, stream):
    api, _, _, _ = env
    payload = dict(input="calculate", reasoning=dict(effort="xhigh", summary="concise"), stream=stream)
    res = api.post(RESP, json=payload, headers={"X-Harness-Activity": "true"})
    assert res.is_success and SECRET not in res.text, res.text
    if stream:
        events = frames(res)
        assert events[-1]["type"] == "response.completed", res.text
        assert [e["sequence_number"] for e in events] == list(range(1, len(events) + 1))
        assert "".join(
            e["delta"] for e in events if e["type"] == "response.reasoning_summary_text.delta"
        ) == ("**Case A**\n\nCompare both sides**Case B** verified.Second check.")
        assert not any(e.get("source") == "reasoning_summary" for e in events)
        assert any(e.get("source") == "commentary" for e in events)
        assert [e["output_index"] for e in events if e["type"] == "response.output_item.added"] == [0, 1, 2]
        for name in ("part.added", "text.done", "part.done"):
            assert sum(e["type"] == "response.reasoning_summary_" + name for e in events) == 3
        result = events[-1]["response"]
        assert [e["item"] for e in events if e["type"] == "response.output_item.done"] == result["output"]
    else:
        result = res.json()
    assert [i["type"] for i in result["output"]] == ["reasoning", "reasoning", "message"]
    assert result["output"][0]["summary"][1] == dict(type="summary_text", text="**Case B** verified.")
    assert result["output"][-1]["content"][0]["text"] == "Answer 42."
    assert api.get(RESP + "/" + result["id"]).json() == result


def test_levels_permissions_fallback_and_session_reuse(env, qualified):
    api, svc, _, _ = env
    cap = next(m for m in api.get("/v1/harness/capabilities").json()["models"] if m["id"] == CODEX)
    assert cap["reasoning_summary"]["default"] == "detailed"
    assert cap["reasoning_summary"]["qualified_levels"] == list(SUMMARY_LEVELS)
    for level in (None, False, "verbose", {}):
        assert api.post(CHAT, json=dict(BODY, harness=dict(reasoning_summary=level))).status_code == 400
    assert (
        api.post(
            RESP,
            json=dict(
                input="hi", reasoning=dict(summary="detailed"), harness=dict(reasoning_summary="none")
            ),
        ).status_code
        == 400
    )
    rows = svc.router.registry.reports[CODEX]["reasoning"]["mock-codex"]["xhigh"]
    rows["detailed"]["accepted"] = False
    assert api.post(CHAT, json=dict(BODY, harness=dict(reasoning_summary="detailed"))).status_code == 400
    default = api.post(RESP, json=dict(input="solve"))
    assert [i["type"] for i in default.json()["output"]] == ["message"]
    cid = default.headers["x-harness-conversation-id"]
    off = dict(BODY, harness=dict(reasoning_summary="none"))
    result = api.post(CHAT, json=off, headers={"X-Harness-Conversation-Id": cid})
    assert result.is_success and "Case A" not in result.text and "Commentary" in result.text
    assert [p["params"]["summary"] for p in qualified.requests if p["method"] == "turn/start"] == [
        "auto",
        "none",
    ]
    assert sum(p["method"] == "thread/start" for p in qualified.requests) == 1
    svc.cfg.key_policies["personal"].scopes.remove("settings:override_summary")
    assert api.post(CHAT, json=off).status_code == 403
    rows["none"]["accepted"] = False
    assert api.post(CHAT, json=off).status_code == 400


def test_no_summary_or_sensitive_text(env, qualified):
    api, svc, _, _ = env

    def emit(app):
        for index, text in enumerate(
            (
                "Bearer abcdef123456789",
                "sk-" + "a" * 20,
                "password = secret-value",
                "https://localhost/page?token=abc",
                "/home/private/auth.json",
                "sk%2D" + "a" * 26,
                "\x1b[2K",
                "-----BEGIN PRIVATE KEY-----",
            )
        ):
            for char in text:
                delta(app, char, iid=str(index))
            complete(app, text, iid=str(index))
        comment(app, "Inspect /workspace/private")
        comment(app, "See https://example.org/docs?x=private", "ok")
        app.stop("Final")

    qualified.script = emit
    result = api.post(CHAT, json=BODY)
    assert result.is_success, result.text
    message = result.json()["choices"][0]["message"]
    assert (
        message["reasoning_content"]
        == "**Status** Codex started working.\n\n**Commentary** See https://example.org/docs"
    )
    assert message["content"] == "Final"
    events = svc.db.events(result.headers["x-harness-conversation-id"], 0)
    assert "private" not in str(events) and "secret-value" not in str(events)


def test_interleaved_web_and_steering(env, qualified, search):
    api, svc, _, _ = env
    qualified.script = None
    cid, rid, token = start(env)
    assert token
    assert send(api, rid, token, "Check the primary sources.").is_success
    spin(api)
    for n in range(2):
        delta(qualified, f"Check {n}. ", iid=str(n))
        complete(qualified, f"Check {n}. ", iid=str(n))
        item = dict(type="webSearch", id=f"page-{n}", query="example", action={"type": "search"})
        for method in ("item/started", "item/completed"):
            qualified.notice(method, turnId=qualified.turn, item=item)
        comment(qualified, f"Found {n}.", f"c{n}")
    qualified.stop("Done")
    spin(api)
    events = svc.db.events(cid, 0)
    assert svc.db.run(rid)["status"] == "completed"
    assert [
        e["data"].get("source", e["type"])
        for e in events
        if e["type"] in ("activity.delta", "web_search.started", "web_search.completed", "text.delta")
    ] == [
        "status",
        *(["reasoning_summary", "web_search.started", "web_search.completed", "commentary"] * 2),
        "text.delta",
    ]


@pytest.mark.skipif(not CHATBOT.is_dir(), reason="Requires neighboring chatbot")
def test_idle_flush_with_chatbot(env, qualified, monkeypatch):
    monkeypatch.syspath_prepend(str(CHATBOT))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    from src.services.harness_chat import harness_stream

    api, _, _, _ = env

    def emit(app):
        delta(app, "Checking now. ")
        asyncio.get_running_loop().call_later(0.25, app.stop, "Answer")

    qualified.script = emit
    result = api.post(CHAT, json=dict(BODY, stream=True))
    deltas = [f["choices"][0]["delta"] for f in frames(result)]
    assert deltas[-3:] == [{}, {"content": "Answer"}, {}]

    async def consume():
        return [
            piece
            async for piece in harness_stream(
                httpx.Response(200, headers=result.headers, content=result.content), None
            )
        ]

    parsed = api.runner.run(consume())
    assert "Checking now." in parsed[2] and "Answer" in parsed[3] and len(parsed) == 6


def test_coalescing_and_backpressure():
    async def exercise():
        queue = asyncio.Queue(64)
        stats = {}
        assembler = PublicReasoning(CodexReasoning(), "detailed", queue, stats)
        params = dict(turnId="t", itemId="a", summaryIndex=0, delta="a ")
        for _ in range(100000):
            assembler.observe(DELTA, params)
        assembler.finish()
        assert not stats.get("truncated") and queue.qsize() < 48
        assert stats["summary_bytes"] == 200000 and stats["summary_updates"] < 300
        assert assembler.timer is None

    asyncio.run(exercise())


def test_early_gaps_conflicts_and_repeated_words(env, qualified):
    api, svc, _, _ = env

    def emit(app):
        # Deliver a public delta before the start handshake, after the request.
        packets = [app.q.get_nowait() for _ in range(app.q.qsize())]
        delta(app, "Very ")
        for packet in packets:
            app.q.put_nowait(packet)
        delta(app, "very ")
        delta(app, "last", 2)
        delta(app, "first", 0)
        complete(app, "Very very first", "middle", "last")
        delta(app, "streamed ", iid="conflict")
        complete(app, "replacement", iid="conflict")
        complete(app, "Only at completion.", iid="final")
        app.stop("42")

    qualified.script = emit
    res = api.post(CHAT, json=BODY)
    assert res.json()["choices"][0]["message"]["reasoning_content"].endswith(
        "Very very first\n\nmiddle\n\nlast\n\nstreamed \n\nOnly at completion."
    )
    stats = svc.db.run(res.headers["x-harness-run-id"])["public_activity"]
    assert stats["out_of_order"] and stats["conflict"]


@pytest.mark.parametrize("cancel", [True, False])
def test_active_cancel_or_interrupt(env, qualified, cancel):
    api, svc, _, _ = env
    qualified.script = None
    cid, rid, _ = start(env)
    delta(qualified, "Published. ")
    delta(qualified, "unconfirmed")
    spin(api)
    if cancel:
        assert api.post(RUN + rid + "/cancel").is_success
    else:
        qualified.hook("Interrupt")
    spin(api)
    assert svc.db.run(rid)["status"] == ("cancelled" if cancel else "interrupted")
    events = svc.db.events(cid, 0)
    assert "Published." in str(events) and "unconfirmed" not in str(events)
    assert not any(e["type"] == "text.delta" for e in events)
    assert not svc.db.sql("select id from outputs where cid=?", cid).fetchone()


def test_active_deadline_and_heartbeat(env, qualified):
    api, svc, _, _ = env
    svc.cfg.limits.wait = 1
    svc.cfg.heartbeat_seconds = 1

    def emit(app):
        delta(app, "A long calculation. ")
        asyncio.get_running_loop().call_later(1.35, app.stop, "Result")

    qualified.script = emit
    res = api.post(CHAT, json=dict(BODY, stream=True))
    assert res.text.count(": keepalive\n\n") == 1
    assert res.text.count('"delta":{},"finish_reason":null') == 1
    assert frames(res)[-2]["choices"][0]["delta"] == {"content": "Result"}


def test_nonstream_wait_unchanged(env, qualified):
    api, svc, _, _ = env
    svc.cfg.limits.wait = 0.05
    qualified.script = None
    res = api.post(CHAT, json=BODY)
    assert res.status_code == 504 and res.json()["error"]["code"] == "wait_timeout"
    qualified.stop("Result")
    spin(api)
    assert svc.db.run(res.headers["x-harness-run-id"])["status"] == "completed"


def test_tool_result_keeps_native_turn_and_level(env, qualified, monkeypatch):
    api, svc, _, _ = env
    svc.cfg.harnesses["codex"].allow_client_tools = True
    spec = dict(
        type="function", function=dict(name="test_value", parameters=dict(type="object", properties={}))
    )

    def emit(app):
        complete(app, "A public check.")
        app.tool("test_value")

    qualified.script = emit
    first = api.post(CHAT, json=dict(BODY, tools=[spec], harness=dict(reasoning_summary="concise")))
    assert first.is_success, first.text
    message = first.json()["choices"][0]["message"]
    assert "A public check." in message["reasoning_content"] and "**Tool**" in message["reasoning_content"]
    call = message["tool_calls"][0]
    original = qualified.send

    async def reply(event):
        await original(event)
        if event["op"] == "result":
            complete(qualified, "Verified.", iid="next")
            qualified.stop("Final")

    monkeypatch.setattr(qualified, "send", reply)
    continuation = dict(
        BODY,
        tools=[spec],
        messages=[
            *BODY["messages"],
            dict(role="assistant", tool_calls=[call]),
            dict(role="tool", tool_call_id=call["id"], content="ok"),
        ],
    )
    assert (
        api.post(CHAT, json=dict(continuation, harness=dict(reasoning_summary="none"))).status_code == 409
    )
    second = api.post(CHAT, json=continuation)
    assert second.is_success, second.text
    assert second.json()["choices"][0]["message"]["reasoning_content"] == "Verified."
    assert len([p for p in qualified.requests if p["method"] == "turn/start"]) == 1


def test_mixed_standard_items(env, qualified, search, monkeypatch):
    api, _, _, _ = env

    def observe(event):
        if event["phase"] == "ended":
            event["phase"] = "verified"
        return event

    monkeypatch.setattr(search, "observe", observe)

    def emit(app):
        complete(app, "First")
        item = dict(type="webSearch", id="page", query="fixture", action={"type": "search"})
        for method in ("item/started", "item/completed"):
            app.notice(method, turnId=app.turn, item=item)
        complete(app, "Second", iid="s")
        app.stop("Answer")

    qualified.script = emit
    res = api.post(
        RESP,
        json=dict(
            input="research", stream=True, reasoning=dict(summary="auto"), tools=[dict(type="web_search")]
        ),
    )
    events = frames(res)
    assert events[-1]["type"] == "response.completed", res.text
    output = events[-1]["response"]["output"]
    assert [item["type"] for item in output] == ["reasoning", "web_search_call", "reasoning", "message"]
    assert [e["item"] for e in events if e["type"] == "response.output_item.done"] == output


def test_limit_is_optional_and_no_summary_is_valid(env, qualified):
    api, svc, _, _ = env
    svc.cfg.codex_reasoning.max_public_updates = 1
    result = api.post(CHAT, json=BODY)
    assert result.is_success and result.json()["choices"][0]["message"]["content"] == "Answer 42."
    assert svc.db.run(result.headers["x-harness-run-id"])["public_activity"]["truncated"]
    qualified.script = lambda app: app.stop("Done.")
    result = api.post(
        RESP,
        json=dict(
            input="hi",
            reasoning=dict(summary="auto"),
            conversation=result.headers["x-harness-conversation-id"],
        ),
    )
    assert [item["type"] for item in result.json()["output"]] == ["message"]


def test_optional_queue_degrades_without_losing_stop():
    async def exercise():
        queue = asyncio.Queue(64)
        stats = {}
        assembler = PublicReasoning(CodexReasoning(), "auto", queue, stats)
        for _ in range(48):
            queue.put_nowait({"event": "tool"})
        assembler.observe(DELTA, dict(itemId="x", turnId="t", delta="Safe ", summaryIndex=0))
        assembler.finish()
        queue.put_nowait({"event": "Stop"})
        assert stats["truncated"] and queue.qsize() == 49

    asyncio.run(exercise())


def test_summary_probe_records_only_aggregate_counts(env, qualified, monkeypatch, tmp_path):
    from harness_api import qualification
    from harness_api.adapters.codex_app_server import CodexAppServer

    _, svc, _, _ = env
    monkeypatch.setattr(qualification.secrets, "randbelow", lambda _: 0)

    def driver(*args):
        wrapped = CodexAppServer(*args)
        wrapped.channel = qualified
        return wrapped

    def emit(app):
        delta(app, "Test content. ")
        complete(app, "Test content. More.")
        comment(app, "Comment.")
        app.stop("10201")

    qualified.script = emit
    monkeypatch.setattr(qualification, "driver_type", lambda *args: driver)
    probe = asyncio.run(qualification.reasoning_probe(svc.cfg, tmp_path, "mock-codex", "xhigh", "auto"))
    assert (
        probe["accepted"] and probe["incremental_delivery_observed"] and probe["public_commentary_observed"]
    )
    assert probe["summary_bytes"] == len("Test content. More.")
    assert "Test content" not in str(probe) and "10201" not in str(probe)


def test_commit_while_stream_reader_is_suspended(env, qualified):
    from types import SimpleNamespace

    from harness_api.api.inference import wait_for_exchange

    api, svc, _, _ = env
    qualified.script = None
    cid, rid, _ = start(env)
    run = svc.db.run(rid)
    request = SimpleNamespace(
        app=api.client._transport.app, state=SimpleNamespace(who=svc.auth.current(run["kid"]))
    )
    ticket = dict(cid=cid, rid=rid, oid=run["output_id"], cursor=run["cursor"])

    async def read():
        reader = wait_for_exchange(request, ticket, "responses", follow_run=True)
        kind, first = await anext(reader)
        assert kind == "activity" and first["source"] == "status"
        complete(qualified, "Committed meanwhile.")
        qualified.stop("Done")
        await asyncio.sleep(0.03)
        assert svc.db.run(rid)["status"] == "completed"
        return [(kind, value) async for kind, value in reader if kind != "idle"]

    rest = api.runner.run(read())
    assert [k for k, _ in rest] == ["activity", "text", "result"]
    assert rest[0][1]["text"].endswith("Committed meanwhile.")


def test_official_sdk_summary_events(env, qualified):
    import openai
    from test_sdk import httpx as sdk_httpx

    api, _, auth, _ = env

    async def read():
        async with openai.AsyncOpenAI(
            api_key=auth[0]["Authorization"].split()[1],
            base_url="https://localhost/v1/",
            max_retries=0,
            http_client=sdk_httpx.AsyncClient(
                transport=sdk_httpx.ASGITransport(app=api.client._transport.app)
            ),
        ) as sdk:
            response = await sdk.responses.create(
                model=CODEX,
                input="solve",
                stream=True,
                reasoning={"effort": "xhigh", "summary": "detailed"},
            )
            events = [event async for event in response]
            assert events[-1].response.output_text == "Answer 42."
            assert events[-1].response.output[0].summary[1].text == "**Case B** verified."
            assert any(e.type == "response.reasoning_summary_text.delta" for e in events)
            cid = events[-1].response.conversation.id
            chat = await sdk.chat.completions.create(
                **BODY,
                stream=True,
                extra_headers={"X-Harness-Conversation-Id": cid},
                extra_body={"harness": {"reasoning_summary": "auto"}},
            )
            pieces = [c.choices[0].delta async for c in chat]
            assert "Second check." in "".join(getattr(p, "reasoning_content", "") for p in pieces)
            assert "".join(p.content or "" for p in pieces) == "Answer 42."

    api.runner.run(read())


def test_app_key_overrides_and_rollback(env, qualified, monkeypatch):
    from test_application_key import install

    api, svc, _, _ = env
    monkeypatch.delenv("HARNESS_API_KEY", raising=False)
    headers = install(svc)
    payload = dict(BODY, harness={"reasoning_summary": "none"})
    assert api.post(CHAT, headers=headers, json=payload).status_code == 403
    svc.cfg.codex_reasoning.application_summary_override = True
    assert api.post(CHAT, headers=headers, json=payload).is_success
    svc.cfg.codex_reasoning.enabled = False
    assert api.post(CHAT, headers=headers, json=payload).status_code == 400
    models = api.get("/v1/harness/capabilities", headers=headers).json()["models"]
    assert not next(m for m in models if m["id"] == CODEX)["reasoning_summary"]["enabled"]
    assert all("reasoning_summary" not in m for m in models if m["id"] != CODEX)


@pytest.mark.parametrize("endpoint", [CHAT, RESP])
def test_normal_text_renews_without_summary_and_validates_header(env, qualified, endpoint):
    from functools import partial

    api, svc, _, _ = env
    svc.cfg.codex_reasoning.enabled = False
    svc.cfg.limits.wait = 0.1
    svc.cfg.limits.normal = 0.15
    request = dict(BODY, stream=True)
    if endpoint == RESP:
        request["input"] = request.pop("messages")[0]["content"]
        request["reasoning"] = {"effort": request.pop("reasoning_effort")}
    header = "X-Harness-Text-Idle-Seconds"
    for bad in ("0", "-1", "1.5", "7201", "bad"):
        assert api.post(endpoint, json=request, headers={header: bad}).status_code == 400

    def emit(app):
        loop = asyncio.get_running_loop()
        for delay in (0.3, 0.75, 1.2):
            loop.call_later(delay, partial(app.notice, "harness/generation", turnId=app.turn))
        loop.call_later(1.5, app.stop, "Complete")

    qualified.script = emit
    headers = {header: "1", "Idempotency-Key": "rolling"}
    res = api.post(endpoint, json=request, headers=headers)
    assert res.is_success and "Complete" in res.text and ": harness-progress " in res.text, res.text
    assert "wait_timeout" not in res.text
    assert svc.db.run(res.headers["x-harness-run-id"])["status"] == "completed"
    assert not svc.streams
    assert api.post(endpoint, json=request, headers={**headers, header: "2"}).status_code == 409


def test_empty_heartbeats_and_stale_events_do_not_extend_work(env, qualified):
    from functools import partial

    api, svc, _, _ = env
    svc.cfg.heartbeat_seconds = 0.1

    def emit(app):
        loop = asyncio.get_running_loop()
        loop.call_later(0.6, partial(app.notice, "harness/generation", turnId="old"))
        loop.call_later(1.3, app.stop, "Late")

    qualified.script = emit
    res = api.post(CHAT, json=dict(BODY, stream=True), headers={"X-Harness-Text-Idle-Seconds": "1"})
    assert ": keepalive" in res.text
    assert frames(res)[-1]["error"]["code"] == "text_idle_timeout"
    assert frames(res)[-1]["error"]["timeout_seconds"] == 1
    assert svc.db.run(res.headers["x-harness-run-id"])["status"] == "interrupted"
    assert not svc.streams


def test_listener_grace_is_independent_of_generation(monkeypatch):
    from harness_api.common import Fault
    from harness_api.services import text_stream

    async def exercise():
        stream = text_stream.TextStream()
        async with stream.monitor(5):
            with stream.listen(), stream.listen():
                stream.advance()
                assert stream.detached is None
            assert stream.detached is not None
            with stream.listen():
                await asyncio.sleep(0.06)
                assert stream.detached is None
            deadline = stream.timer.when()
            stream.advance()
            assert stream.timer.when() == deadline
            await asyncio.sleep(0.12)

    monkeypatch.setattr(text_stream, "DISCONNECT_GRACE", 0.04)
    with pytest.raises(Fault) as caught:
        asyncio.run(exercise())
    assert caught.value.code == "client_detached"


def test_relay_renews_shared_idle_deadline_for_traffic_in_either_direction():
    from unittest.mock import AsyncMock, Mock

    relay = runpy.run_path("scripts/provider-proxy.py")

    async def exercise():
        timer = Mock()
        timer.expired.return_value = False
        loop = asyncio.get_running_loop()
        for message in (b"up", b"down"):
            reader = asyncio.StreamReader()
            reader.feed_data(message)
            reader.feed_eof()
            writer = Mock(drain=AsyncMock())
            start = loop.time()
            await relay["pump"](reader, writer, timer)
            writer.write.assert_called_once_with(message)
            assert timer.reschedule.call_args.args[0] >= start + relay["TUNNEL_IDLE_SECONDS"]
        assert timer.reschedule.call_count == 2

    asyncio.run(exercise())


@pytest.mark.parametrize("reconnect", [True, False])
def test_disconnected_stream_can_rejoin_only_the_same_exchange(env, qualified, monkeypatch, reconnect):
    from harness_api.services import text_stream

    api, svc, _, _ = env
    monkeypatch.setattr(text_stream, "DISCONNECT_GRACE", 1)
    started = asyncio.Event()
    qualified.script = lambda app: started.set()
    request = dict(json=dict(BODY, stream=True), headers={"Idempotency-Key": "reconnect"})

    async def exercise():
        first = asyncio.create_task(api.client.post(CHAT, **request))
        await asyncio.wait_for(started.wait(), 3)
        (stream,) = svc.streams.values()
        assert stream.listeners == 1
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert stream.listeners == 0 and stream.detached
        rid = svc.db.sql("SELECT id FROM runs").fetchone()[0]
        if reconnect:
            attached = asyncio.Event()
            schedule = stream.schedule

            def observe():
                schedule()
                if stream.listeners:
                    attached.set()

            monkeypatch.setattr(stream, "schedule", observe)
            resumed = asyncio.create_task(api.client.post(CHAT, **request))
            await asyncio.wait_for(attached.wait(), 2)
            assert stream.detached is None
            qualified.stop("Reconnected")
            result = await asyncio.wait_for(resumed, 3)
            assert result.headers["x-harness-run-id"] == rid and "Reconnected" in result.text
            assert svc.db.run(rid)["status"] == "completed"
        else:
            await asyncio.wait_for(svc.tasks[svc.db.run(rid)["conversation_id"]], 3)
            run = svc.db.run(rid)
            assert run["status"] == "interrupted" and run["error"]["code"] == "client_detached"
        assert svc.db.sql("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        assert not svc.streams

    api.runner.run(exercise())
