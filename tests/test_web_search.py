"""Deterministic native and managed contracts. No provider requests."""

import json

import pytest
from pydantic import ValidationError
from test_app_steering import controller as controller
from test_application_key import install
from test_steering import CONV, RUN, send, spin, start

from harness_api.adapters.mock import Mock
from harness_api.common import Fault
from harness_api.config import CODEX, Settings, WebSearch
from harness_api.search.models import SearchCapabilities
from harness_api.search.native import NativeSearch
from harness_api.search.qualification import check_answer

CHAT = "/v1/chat/completions"
RESP = "/v1/responses"
URL = "https://example.org/release"
ARTICLE = "https://example.org/article?id=42#summary"
ANSWER = "🌐 Release é 日本語"
QUERY = "fixture private query"
WEB = {"web_search": {"mode": "live"}}


class FixtureSearch(NativeSearch):
    def __init__(self, name="native", standard=True):
        self.name = name
        self.standard = standard
        self.launches = []
        self.events = []
        self.qualified = {"live", "cached"}

    def capabilities(self, route, model, effort, run_mode, mode):
        if route == CODEX and model == "mock-codex" and mode in self.qualified:
            return SearchCapabilities("proof-" + mode, "fixture", "actions", self.standard, True, True)

    def prepare(self, policy):
        self.launches.append(policy.mode)
        return policy.mode

    def observe(self, event):
        self.events.append(event)
        return event


@pytest.fixture
def search(env, monkeypatch):
    api, svc, _, _ = env
    cfg = svc.cfg
    cfg.web_search = WebSearch()
    cfg.key_policies["personal"].scopes.update({"search:live", "search:cached", "search:sources:read"})
    backend = FixtureSearch()
    svc.router.search.register_fixture(backend)
    original = Mock.exchange

    async def exchange(driver, c, r):
        if r["prompt"].startswith("[web]") and driver.search_mode != "disabled":
            driver.registry.commands.append((r["id"], r["effective"].copy(), r["dispatch_id"]))

            def event(phase, n=1, **kwargs):
                return dict(
                    type="search",
                    phase=phase,
                    turn_id=driver.active.turn,
                    provider_id=str(n),
                    action="search",
                    query=QUERY,
                    **kwargs,
                )

            yield event("started")
            if "hold" in r["prompt"]:
                await driver.registry.hold.wait()
            if "failure" in r["prompt"]:
                yield event("failed")
                yield dict(type="text", text="Unable to verify.")
                return
            count = 2 if "twice" in r["prompt"] else 1
            for n in range(1, count + 1):
                yield event("started", n)
                yield event("searching", n)
                results = (
                    []
                    if "empty" in r["prompt"]
                    else [dict(url=URL + "?key=private", title="Release", rank=1)]
                )
                yield event("verified", n, results=results)
            yield dict(type="citation", url=URL, start_index=2, end_index=9, passage="Release")
            yield dict(type="text", text=ANSWER)
            return
        async for event in original(driver, c, r):
            yield event

    monkeypatch.setattr(Mock, "exchange", exchange)
    return backend


def chat(api, mode=None, prompt="hello", headers=None, **kwargs):
    if mode:
        kwargs["harness"] = {"web_search": dict(mode=mode)}
    return api.post(
        CHAT,
        headers=headers or {},
        json=dict(model=CODEX, messages=[dict(role="user", content=prompt)], **kwargs),
    )


def history(api, result, headers=None, after=0):
    cid = result.headers["x-harness-conversation-id"]
    rid = result.headers["x-harness-run-id"]
    return api.get(
        CONV + cid + "/events",
        params={"run_id": rid, "poll": "true", "after": after},
        headers=headers or {},
    ).json()["data"]


def test_upgrade_and_opt_in(env):
    api, svc, _, _ = env
    assert svc.cfg.web_search.mode == "disabled"
    assert chat(api).headers["x-harness-web-search-mode"] == "disabled"
    assert chat(api, "live").status_code == 403
    svc.cfg.web_search = WebSearch()
    assert chat(api, "live").status_code == 403
    svc.cfg.key_policies["personal"].scopes.add("search:live")
    assert chat(api, "live").status_code == 503
    assert chat(api).headers["x-harness-web-search-reason"] == "unqualified"
    assert len(svc.router.registry.commands) == 2
    with pytest.raises(ValidationError):
        WebSearch(mode="live", allowed_modes=["disabled", "cached"])
    with pytest.raises(ValidationError):
        WebSearch(max_searches_per_run=5)


def test_modes_and_override(env, search):
    api, svc, _, _ = env
    caps = api.get("/v1/harness/capabilities").json()["models"][0]["web_search"]
    assert caps["modes"] == ["disabled", "cached", "live"]
    assert chat(api).headers["x-harness-web-search-mode"] == "live"
    assert chat(api, tool_choice="none").headers["x-harness-web-search-mode"] == "disabled"
    svc.cfg.web_search = WebSearch(mode="cached", allowed_modes=["cached", "disabled"])
    assert chat(api).headers["x-harness-web-search-mode"] == "cached"
    assert chat(api, "live").status_code == 403
    assert (
        chat(
            api, harness={"underlying_model": "mock-codex-alt", "web_search": {"mode": "cached"}}
        ).status_code
        == 503
    )
    svc.cfg.web_search.owner_modes = {"alice": {"disabled"}}
    assert chat(api, "cached").status_code == 403
    assert chat(api).status_code == 200


@pytest.mark.parametrize(
    "payload,status",
    [
        ({"harness": {"web_search": None}}, 400),
        ({"harness": {"web_search": {"mode": "indexed"}}}, 400),
        ({"harness": {"web_search": {"usage": "required", "mode": "disabled"}}}, 400),
        ({"harness": {"web_search": {"usage": "required"}}}, 501),
        ({"harness": {"web_search": {"execution": "client"}}}, 400),
        ({"harness": {"web_search": {"execution": "managed"}}}, 501),
        ({"harness": {"web_search": {"execution": "unknown"}}}, 400),
        ({"tools": [dict(type="function", name="web_search", parameters={"type": "object"})]}, 400),
        ({"tools": [dict(type="function", name="read_url", parameters={"type": "object"})]}, 501),
        ({"tools": [dict(type="web_search", filters={})]}, 400),
        ({"tools": [dict(type="web_search")], "tool_choice": "none"}, 400),
        ({"tools": [dict(type="web_search")], "tool_choice": "required"}, 501),
        ({"tools": [dict(type="web_search", external_web_access=False)], "harness": WEB}, 400),
        ({"tools": [dict(type="web_search")], "include": ["invented"]}, 400),
    ],
)
def test_invalid_requests_never_dispatch(env, search, payload, status):
    api, svc, _, _ = env
    assert api.post(RESP, json=dict(input="test", **payload)).status_code == status
    assert not svc.router.registry.commands and not search.launches


def test_separate_strategy_and_contract_gate(env, search):
    api, svc, _, _ = env
    second = FixtureSearch("managed")
    svc.router.search.register_fixture(second)
    assert chat(api, harness={"web_search": {"execution": "managed"}}).status_code == 403
    svc.cfg.web_search = svc.cfg.web_search.model_copy(update={"execution": "managed"})
    assert chat(api, "live", "[web]").is_success
    assert second.launches == ["live"] and second.events and not search.events
    second.qualified.clear()
    assert chat(api, "live").status_code == 503
    assert not search.launches
    svc.cfg.web_search = WebSearch()
    search.standard = False
    assert api.post(RESP, json=dict(input="a", tools=[dict(type="web_search")])).status_code == 501
    assert chat(api, web_search_options={}).status_code == 501


def test_live_disabled_cached_live(env, search):
    api, svc, _, _ = env
    first = chat(api)
    cid = first.headers["x-harness-conversation-id"]
    headers = {"X-Harness-Conversation-Id": cid}
    previous = svc.sessions.live[cid]
    for mode in ["live", "disabled", "cached", "live"]:
        response = chat(api, mode, headers=headers)
        assert response.headers["x-harness-conversation-id"] == cid
        current = svc.sessions.live[cid]
        assert current.driver.search_mode == mode
        if previous is not current:
            assert not previous.driver.healthy
        previous = current
    assert svc.router.registry.starts == 4 and svc.router.registry.stops == 3
    assert len(svc.db.conv(cid)["history"]) == 10


def test_single_request_chat_stream_and_replay(env, search):
    api, svc, keys, _ = env
    args = dict(prompt="[web] twice", headers={"Idempotency-Key": "first"}, stream=True)
    response = chat(api, "live", **args)
    assert response.status_code == 200 and response.text.endswith("data: [DONE]\n\n")
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
    deltas = [f["choices"][0]["delta"] for f in frames]
    assert "".join(d.get("content", "") for d in deltas) == ANSWER
    assert not any(d.get("reasoning_content") or "tool_calls" in d for d in deltas)
    assert chat(api, "live", **args).text == response.text
    events = history(api, response)
    types = [e["type"] for e in events]
    assert types.count("web_search.started") == types.count("web_search.completed") == 2
    assert types.count("source.discovered") == 2 and types.count("citation.created") == 1
    assert "key=private" not in str(events) and QUERY not in str(events)
    assert history(api, response, after=events[2]["id"]) == events[3:]
    rid = response.headers["x-harness-run-id"]
    path = RUN + rid + "?include=web_search.sources"
    rows = api.get(path).json()["sources"]["data"]
    assert rows[0]["source_id"] == rows[1]["source_id"] and rows[0]["search_id"] != rows[1]["search_id"]
    assert api.get(path, headers=keys[2]).status_code == 404
    assert len(svc.router.registry.commands) == 1


@pytest.mark.parametrize("stream", [False, True])
def test_responses_search_stream_and_annotations(env, search, stream):
    api, svc, _, _ = env
    response = api.post(
        RESP,
        json=dict(
            input="[web]",
            tools=[dict(type="web_search", external_web_access=False)],
            include=["web_search_call.action.sources"],
            stream=stream,
        ),
    )
    assert response.status_code == 200, response.text
    if stream:
        frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert [f["sequence_number"] for f in frames] == list(range(1, len(frames) + 1))
        kinds = [f["type"] for f in frames]
        assert kinds.index("response.web_search_call.completed") < kinds.index("response.output_text.delta")
        assert kinds.count("response.output_text.annotation.added") == 1
        result = frames[-1]["response"]
    else:
        result = response.json()
    call, message = result["output"]
    assert call["action"]["sources"] == [dict(type="url", url=URL)]
    assert call["id"].startswith("ws_gateway_") and call["status"] == "completed"
    part = message["content"][0]
    citation = part["annotations"][0]
    assert part["text"][citation["start_index"] : citation["end_index"]] == "Release"
    assert api.get(RESP + "/" + result["id"]).json() == result
    assert search.launches == ["cached"] and len(svc.router.registry.commands) == 1


@pytest.mark.parametrize("endpoint", [CHAT, RESP])
@pytest.mark.parametrize("stream", [False, True])
def test_answer_links_without_search(env, search, endpoint, stream):
    api, svc, _, _ = env
    prompt = f"{ARTICLE} and [other](https://example.org/a_(b)?x=&x=a%2Fb#part)."
    expected = "Mock response: " + prompt
    headers = {"Idempotency-Key": "answer-links"}
    body = dict(model=CODEX, stream=stream)
    if endpoint == CHAT:
        body["messages"] = [dict(role="user", content=prompt)]
    else:
        body["input"] = prompt
    r = api.post(endpoint, json=body, headers=headers)
    assert r.status_code == 200 and r.headers["x-harness-web-search-mode"] == "live"
    if stream:
        frames = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: {")]
        if endpoint == CHAT:
            text = "".join(f["choices"][0]["delta"].get("content", "") for f in frames)
        else:
            text = "".join(f["delta"] for f in frames if f["type"] == "response.output_text.delta")
            assert frames[-1]["response"]["output"][0]["content"][0]["text"] == expected
    elif endpoint == CHAT:
        text = r.json()["choices"][0]["message"]["content"]
    else:
        text = r.json()["output"][0]["content"][0]["text"]
    assert text == expected
    cid = r.headers["x-harness-conversation-id"]
    assert svc.db.conv(cid)["history"][-1]["content"] == expected
    events = history(api, r)
    assert [e["data"]["text"] for e in events if e["type"] == "text.delta"] == [expected]
    assert not any(e["type"] == "web_search.started" for e in events)
    assert [e["data"]["url"] for e in events if e["type"] == "source.mentioned"] == [
        "https://example.org/article",
        "https://example.org/a_(b)",
    ]
    assert api.post(endpoint, json=body, headers=headers).text == r.text
    assert len(svc.router.registry.commands) == 1 and not search.events
    disabled = chat(api, "disabled", prompt=prompt, headers={"X-Harness-Conversation-Id": cid})
    assert disabled.json()["choices"][0]["message"]["content"] == expected
    assert svc.sessions.live[cid].driver.search_mode == "disabled"


def test_markdown_source_uses_destination(env, search):
    from harness_api.search.evidence import safe_answer, safe_metadata
    from harness_api.search.qualification import answer_links, release_checks

    api, _, _, _ = env
    official = "https://www.python.org/downloads/release/python-3153/"
    answer = f"3.15.3  \n2026-12-08  \n[{official}]({official})"
    assert all(release_checks(answer, "3.15.3", "2026-12-08").values())
    assert not release_checks(f"[{official}]({ARTICLE})", "3.15.3", "2026-12-08")["official_link"]
    link = f"[{ARTICLE}]({ARTICLE})"
    assert safe_answer(link) == link
    assert safe_metadata(link) == "[https://example.org/article](https://example.org/article)"
    assert safe_answer(f"[{URL}?token=secret]({ARTICLE})") == f"[{URL}]({ARTICLE})"
    assert safe_answer(f"[{ARTICLE}]({URL}?token=secret)") == f"[{ARTICLE}]({URL})"
    assert answer_links(answer) == {official}
    result = chat(api, prompt=answer)
    events = history(api, result)
    assert [e["data"]["url"] for e in events if e["type"] == "source.mentioned"] == [official]


def test_answer_url_redaction():
    from harness_api.search.evidence import safe_answer

    for suffix in ("?q=postgresql", "#installation", "?lang=日本語&x=2&x=1#start", "?monkey=abc"):
        link = f"[link]({URL}{suffix})."
        assert safe_answer(link) == link
    for suffix in (
        "?secret=private",
        "?password=private",
        "?AWSAccessKeyId=private",
        "?id=42&API_KEY=private#start",
        "?to%6Ben=private",
        "?X-Amz-Signature=private",
        "?x-goog-credential=private",
        "?sig=private",
        "#access_token=private",
        "#id_token=private",
        "#/callback?refresh_token=private",
        "?redirect=https%3A%2F%2Fexample.org%2F%3Ftoken%3Dprivate",
        "?q=Bearer%20abcdefghijklmnopqrstuvwxyz",
    ):
        assert safe_answer(f"[link]({URL}{suffix}).") == f"[link]({URL})."
    assert safe_answer("https://user:pass@example.org/path?id=1") == "[link withheld]"
    assert safe_answer("http://127.0.0.1/?id=1") == "[link withheld]"


@pytest.mark.parametrize("scenario", ["exact", "ambiguous", "mismatch"])
def test_answer_links_after_search_and_private_evidence(env, search, monkeypatch, scenario):
    api, svc, _, _ = env
    svc.cfg.event_retention_days = 1
    svc.cfg.web_search.retain_queries = True
    other = ARTICLE.replace("42", "43")
    answer = f"日本語 {ARTICLE} 🌐 Release" + (f" {other}" if scenario == "ambiguous" else "")

    async def exchange(driver, c, r):
        yield dict(type="activity", text="Reading " + ARTICLE)
        action = dict(type="search", turn_id=driver.active.turn, provider_id="one", action="search")
        yield dict(action, phase="started", query="read " + ARTICLE)
        results = [dict(url=ARTICLE, title="Release")]
        if scenario == "ambiguous":
            results.append(dict(url=other, title="Another article"))
        yield dict(action, phase="verified", results=results)
        start = answer.index("Release")
        url = other if scenario == "mismatch" else ARTICLE
        yield dict(type="citation", url=url, start_index=start, end_index=start + 7, passage="Release")
        yield dict(type="text", text=answer)

    monkeypatch.setattr(Mock, "exchange", exchange)
    result = chat(api, "live")
    message = result.json()["choices"][0]["message"]
    assert message["content"] == answer
    annotations = message.get("annotations", [])
    assert len(annotations) == (1 if scenario == "exact" else 0)
    if annotations:
        citation = annotations[0]["url_citation"]
        assert answer[citation["start_index"] : citation["end_index"]] == "Release"
        assert citation["url"] == "https://example.org/article"
    events = history(api, result)
    assert sum(e["type"] == "citation.created" for e in events) == len(annotations)
    assert "?id=" not in str([e for e in events if e["type"] != "text.delta"])
    assert (
        svc.db.sql("SELECT query FROM search_event_details").fetchone()[0]
        == "read https://example.org/article"
    )


def test_structured_output_keeps_exact_json(env, search, monkeypatch):
    api, _, _, _ = env
    raw = json.dumps({"url": ARTICLE}, indent=2)

    async def exchange(driver, c, r):
        yield dict(type="text", text=raw)

    monkeypatch.setattr(Mock, "exchange", exchange)
    result = chat(api, response_format={"type": "json_object"})
    assert result.json()["choices"][0]["message"]["content"] == raw


def test_unknown_empty_failed_and_partial(env, search):
    api, _, _, _ = env
    r = chat(api, "live", URL + "?secret=private")
    assert "private" not in r.text
    events = history(api, r)
    assert "source.mentioned" in [e["type"] for e in events]
    assert not any(e["type"] == "web_search.started" for e in events)
    assert next(e["data"] for e in events if e["type"] == "web_search.summary")["retrieval"] == "unknown"
    events = history(api, chat(api, "live", "[web] empty"))
    assert next(e["data"] for e in events if e["type"] == "web_search.completed")["result_count"] == 0
    assert "could not be verified" in chat(api, "live", "[web] failure").text
    result = chat(api, "live", "[web]", max_tokens=1).json()
    assert "annotations" not in result["choices"][0]["message"]


def test_application_and_query_privacy(env, search, monkeypatch):
    api, svc, _, _ = env
    monkeypatch.delenv("HARNESS_API_KEY", raising=False)
    key = install(svc)
    svc.cfg.event_retention_days = 1
    svc.cfg.web_search.retain_queries = True
    result = chat(api, prompt="[web]", headers=key)
    assert result.headers["x-harness-web-search-mode"] == "live"
    assert QUERY not in str(history(api, result, key))
    assert (
        api.get(
            RUN + result.headers["x-harness-run-id"] + "?include=web_search.sources", headers=key
        ).status_code
        == 403
    )
    assert chat(api, "cached", headers=key).status_code == 403
    svc.cfg.key_policies["personal"].scopes.add("search:queries:read")
    result = chat(api, prompt="[web]")
    assert QUERY in str(history(api, result))
    assert not svc.db.sql("SELECT 1 FROM events WHERE data LIKE ?", "%" + QUERY + "%").fetchone()


def test_private_detail_configuration():
    with pytest.raises(ValidationError):
        Settings(web_search=WebSearch(retain_queries=True))
    with pytest.raises(ValidationError):
        WebSearch(application_query_details=True)
    for invalid in (False, 0, -1, "30", 3.5):
        with pytest.raises(ValidationError):
            WebSearch(detail_retention_days=invalid)
    search = WebSearch(retain_queries=True, application_query_details=True, detail_retention_days=30)
    assert Settings(web_search=search).search_detail_days == 30
    assert Settings(web_search=search, event_retention_days=2).search_detail_days == 2


def test_v4_query_migration_and_expiry_on_restart(env, search, tmp_path):
    from harness_api.storage import Store

    api, svc, _, clock = env
    result = chat(api, prompt="[web]")
    cid = result.headers["x-harness-conversation-id"]
    cfg = svc.cfg.model_copy(deep=True)
    cfg.data_root = tmp_path / "copy"
    cfg.web_search = WebSearch(retain_queries=True, detail_retention_days=30)
    copy = Store(cfg, clock)
    svc.db.db.backup(copy.db)
    copy.sql("DROP TABLE search_event_details")
    copy.sql("UPDATE search_actions SET query=?", QUERY)
    copy.sql("PRAGMA user_version=4")
    copy.close()
    clock.value += 86400
    copy = Store(cfg, clock)
    assert copy.sql("SELECT query FROM search_actions").fetchone()[0] is None
    row = copy.sql("SELECT * FROM search_event_details").fetchone()
    assert row["query"] == QUERY and row["expires"] == clock.now() + 29 * 86400
    copy.close()
    cfg.web_search.detail_retention_days = 1
    copy = Store(cfg, clock)
    assert not copy.sql("SELECT 1 FROM search_event_details").fetchone()
    assert copy.events(cid, 0) == svc.db.events(cid, 0)
    copy.close()


@pytest.mark.parametrize("evidence", [False, True])
def test_application_key_smoke_contract(env, search, monkeypatch, capsys, evidence):
    import runpy
    from types import SimpleNamespace

    api, svc, _, _ = env
    monkeypatch.delenv("HARNESS_API_KEY", raising=False)
    app = install(svc)
    svc.cfg.web_search = WebSearch(
        retain_queries=True,
        application_query_details=True,
        application_source_details=evidence,
        detail_retention_days=30,
    )
    model = api.get("/v1/harness/capabilities", headers=app).json()["models"][0]
    args = SimpleNamespace(
        application_key=True,
        evidence=evidence,
        search="live",
        expected_version="3.13.0",
        expected_date="2024-10-07",
    )
    original = Mock.exchange

    async def exchange(driver, c, r):
        async for event in original(driver, c, dict(r, prompt="[web]")):
            if event["type"] == "text":
                event["text"] = "3.13.0 2024-10-07 https://www.python.org/downloads/release/python-3130/"
                if "quantum computing" in r["prompt"]:
                    event["text"] += " https://example.org/a https://example.org/b"
            yield event

    monkeypatch.setattr(Mock, "exchange", exchange)
    posts = []

    def request(method, path, **kwargs):
        if method == "POST":
            posts.append(path)
        kwargs["headers"] = app | kwargs.get("headers", {})
        response = api.request(method, "/v1/" + path, **kwargs)
        assert response.is_success
        return response

    runpy.run_path("scripts/verify-live.py")["search_test"](
        request, dict(model, transport="codex-app-server"), args
    )
    assert posts == ["chat/completions"] * (5 if evidence else 4)
    assert len(svc.router.registry.commands) == len(posts)
    assert QUERY not in capsys.readouterr().out


def test_application_scope_and_query_expiry(env, search, monkeypatch):
    api, svc, keys, clock = env
    monkeypatch.delenv("HARNESS_API_KEY", raising=False)
    app = install(svc)
    svc.cfg.web_search = WebSearch(
        retain_queries=True, application_query_details=True, detail_retention_days=30
    )
    caps = api.get("/v1/harness/capabilities", headers=app).json()["models"][0]["web_search"]
    assert caps["query_details"] and caps["query_retention_days"] == 30
    assert "goal" not in caps["run_modes"]
    result = chat(api, headers=app, prompt="[web] twice")
    cid = result.headers["x-harness-conversation-id"]
    rid = result.headers["x-harness-run-id"]
    events = history(api, result, app)
    observed = [e for e in events if e["data"].get("query") == QUERY]
    assert len({e["data"]["search_id"] for e in observed}) == 2
    assert QUERY not in str(history(api, result, keys[1]))
    assert QUERY not in str(svc.db.events(cid, 0))
    assert api.get(RUN + rid + "?include=web_search.sources", headers=app).status_code == 403
    svc.cfg.key_policies["personal"].scopes.add("search:queries:read")
    assert QUERY in str(history(api, result, keys[1]))
    path = CONV + cid + "/events?poll=true&run_id=" + rid
    assert api.get(path, headers=keys[2]).status_code == 404
    personal = chat(api, prompt="[web]")
    assert api.get(RUN + personal.headers["x-harness-run-id"], headers=app).status_code == 404
    svc.cfg.web_search.application_query_details = False
    assert QUERY not in str(history(api, result, app))
    svc.cfg.web_search.application_query_details = True
    clock.value += 30 * 86400 - 1
    assert observed[-1] in history(api, result, app, observed[-1]["id"] - 1)
    clock.value += 1
    replay = history(api, result, app)
    assert QUERY not in str(replay)
    assert [e["id"] for e in events] == [e["id"] for e in replay]
    svc.db.expire_search_details()
    assert not svc.db.sql("SELECT 1 FROM search_event_details").fetchone()
    assert svc.db.conv(cid)["history"] and ANSWER in str(replay)
    assert not svc.cfg.event_retention_days and not svc.cfg.conversation_retention_days


def test_completion_only_query_and_expiring_source_targets(env, search, monkeypatch):
    api, svc, _, clock = env
    svc.cfg.web_search = WebSearch(retain_queries=True, detail_retention_days=30)
    svc.cfg.key_policies["personal"].scopes.add("search:queries:read")
    other = ARTICLE.replace("42", "43")

    async def exchange(driver, c, r):
        action = dict(type="search", turn_id=driver.active.turn, provider_id="one", action="search")
        yield dict(action, phase="started", query="")
        yield dict(
            action,
            phase="verified",
            query="read " + ARTICLE + " " + URL + "?token=private",
            results=[dict(url=ARTICLE, title="One"), dict(url=other, title="Two")],
        )
        yield dict(type="citation", url=other, start_index=0, end_index=3, passage="Two")
        yield dict(type="text", text="Two " + other)

    monkeypatch.setattr(Mock, "exchange", exchange)
    result = chat(api)
    events = history(api, result)
    assert [e["type"] for e in events if "query" in e["data"]] == ["web_search.completed"]
    assert "read " + ARTICLE + " " + URL in str(events)
    assert "private" not in str(events)
    assert "private" not in str([tuple(row) for row in svc.db.sql("SELECT * FROM search_event_details")])
    assert next(e for e in events if e["type"] == "citation.created")["data"]["url"] == other
    path = RUN + result.headers["x-harness-run-id"] + "?include=web_search.sources"
    sources = api.get(path).json()["sources"]["data"]
    assert [(s["url"], s["title"]) for s in sources[:2]] == [(ARTICLE, "One"), (other, "Two")]
    assert "?id=" not in str(
        [
            e
            for e in svc.db.events(result.headers["x-harness-conversation-id"], 0)
            if e["type"] != "text.delta"
        ]
    )
    clock.value += 30 * 86400
    assert "?id=" not in str(api.get(path).json()["sources"])
    replay = history(api, result)
    assert "?id=" not in str([e for e in replay if e["type"] != "text.delta"])
    assert other in str(replay)


def test_steer_cancel_uncertain_and_resume(env, search):
    api, svc, _, _ = env
    cid, rid, token = start(env, message="[web] hold")
    assert send(api, rid, token).status_code == 202
    spin(api)
    assert api.post(RUN + rid + "/cancel").is_success
    spin(api)
    events = svc.db.events(cid, 0)
    assert any(e["type"] == "web_search.unconfirmed" for e in events)
    assert len(svc.router.registry.commands) == 1
    assert api.post(RUN + rid + "/resume", json={}).status_code == 409


def test_plan_and_goal_boundaries(env, search):
    api, svc, _, _ = env
    cid, rid, _ = start(env, "plan", "research")
    run = svc.db.run(rid)
    assert run["status"] == "awaiting_input"
    assert run["web_search"]["mode"] == "live"
    assert not any(p.is_file() for p in svc.db.workspace(cid).rglob("*"))
    assert (
        chat(
            api,
            "live",
            "/plan test",
            tools=[dict(type="function", function=dict(name="f", parameters=dict(type="object")))],
        ).status_code
        == 400
    )
    assert chat(api, "live", "/goal go", headers={"X-Harness-Conversation-Id": cid}).status_code == 409


def test_search_probe_failure_never_echoes_provider_content():
    from harness_api.adapters.diagnostics import search_turn_failure

    error = dict(
        codexErrorInfo="badRequest", message="reserved namespace " + QUERY, additionalDetails=ARTICLE
    )
    message = search_turn_failure(dict(status="failed", error=error))
    assert "badRequest" in message and "namespace" in message
    assert QUERY not in message and ARTICLE not in message
    error["codexErrorInfo"] = {QUERY: {}}
    assert QUERY not in search_turn_failure(dict(status="failed", error=error))
    assert "Stop hook" in search_turn_failure(dict(status="completed"))


def test_qualification_requires_an_observed_call():
    url = "https://www.python.org/downloads/release/python-3130/"
    events = [dict(type="text", text="3.13.0 2024-10-07 " + url)]
    with pytest.raises(Fault):
        check_answer(events, "3.13.0", "2024-10-07")
    events.extend(
        dict(type="search", action="search", provider_id="a", phase=p) for p in ("started", "ended")
    )
    assert check_answer(events, "3.13.0", "2024-10-07") == 1
    events[0]["text"] = f"3.13.0 2024-10-07 `{url}`"
    assert check_answer(events, "3.13.0", "2024-10-07") == 1
    with pytest.raises(Fault, match="0 matching") as exc:
        check_answer(list(reversed(events)), "3.13.0", "2024-10-07")
    assert url not in str(exc.value)
    with pytest.raises(Fault, match="Missing release checks: date"):
        check_answer(events, "3.13.0", "2024-10-08")


@pytest.mark.parametrize("failure", [None, "plan"])
@pytest.mark.parametrize("version", ["0.179.0", "0.180.0", "1.0.0"])
def test_batch_qualification_is_atomic(env, monkeypatch, tmp_path, failure, version):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from harness_api.search import qualification as q

    api, svc, _, _ = env
    cfg = svc.cfg.model_copy(deep=True)
    cfg.execution_profile = "wsl2"
    cfg.web_search = WebSearch()
    cfg.data_root = tmp_path / "probe"
    cfg.data_root.mkdir()
    cfg.runtime_root.mkdir(exist_ok=True)
    cfg.isolation.qualification = tmp_path / "base.json"
    report = dict(transport="codex-app-server", version=version, launcher_sha256="a", executable_sha256="b")
    registry = SimpleNamespace(available=lambda route: True, reports={CODEX: report})
    monkeypatch.setattr(q, "Registry", lambda cfg: registry)
    monkeypatch.setattr(q, "identity", lambda cfg, report: "pin")
    monkeypatch.setattr(q, "credential_profile", lambda cfg: None)
    monkeypatch.setattr(q, "provider_relay", lambda profile: nullcontext())
    observed = []

    async def probe(registry, root, effective, mode, kind, prompt):
        observed.append((mode, kind))
        assert "3.13.0" not in prompt and "2024-10-07" not in prompt
        if mode == "disabled":
            return [dict(type="text", text="UNAVAILABLE")]
        events = [
            dict(
                type="text", text="3.13.0 2024-10-07 https://www.python.org/downloads/release/python-3130/"
            )
        ]
        if kind != failure:
            events.extend(
                dict(type="search", action="search", phase=phase, provider_id="a")
                for phase in ("started", "ended")
            )
        return events

    monkeypatch.setattr(q, "exercise", probe)
    args = SimpleNamespace(
        live=True,
        mode="live",
        run_mode="all",
        model="mock-codex",
        effort="high",
        expected_version="3.13.0",
        expected_date="2024-10-07",
    )
    if failure:
        with pytest.raises(Fault, match="plan probe .*turn 3 of 4.*0 matching"):
            api.runner.run(q.qualify(cfg, args))
        assert not q.report_path(cfg).exists()
    else:
        entries = api.runner.run(q.qualify(cfg, args))
        assert [entry["run_mode"] for entry in entries] == ["normal", "plan", "goal"]
        assert len(json.loads(q.report_path(cfg).read_text())) == 3
    assert observed == [("disabled", "normal"), ("live", "normal"), ("live", "plan")] + (
        [] if failure else [("live", "goal")]
    )


@pytest.mark.parametrize("mode", ["normal", "plan", "goal"])
def test_app_search_turn_evidence_and_goal_review(env, search, controller, mode, monkeypatch):
    api, svc, keys, _ = env
    svc.cfg.goal_checks = [["operator-check"]]
    checks = []

    async def verify(cfg, workspace, argv, readonly):
        assert readonly
        checks.append(argv)
        return {"exit_code": 0, "output": "passed"}

    monkeypatch.setattr("harness_api.platforms.linux.execute", verify)
    cid, rid, token = start(env, mode)
    assert controller.search_mode == "live" and token
    original = controller.turn
    item = {"type": "webSearch", "id": "provider-id", "query": QUERY, "action": {"type": "search"}}
    if mode != "goal":
        assert send(api, rid, token, "Check primary sources").is_success
        spin(api)
    controller.notice("item/started", turnId=original, item=item)
    controller.notice("item/completed", turnId=original, item=item)
    spin(api)
    if mode == "goal":
        controller.tool("harness_exec", argv=["must-not-run"])
        controller.tool(
            "harness_goal_scope",
            assessment="revision",
            objective="changed",
            criteria=["other"],
            tasks=["change"],
            checks=[["other"]],
        )
        spin(api)
        assert not checks
        intervention = api.get(CONV + cid + "/interactions").json()["data"][0]
        plan = intervention["plan"]
        assert plan["search_mode"] == "live" and not plan["approved"]
        reply = api.post(
            "/v1/harness/plans/" + plan["id"] + "/reject",
            json=dict(
                conversation_id=cid,
                revision=plan["revision"],
                revision_digest=plan["digest"],
                interaction_id=intervention["id"],
            ),
            headers=keys[1] | {"Idempotency-Key": "reject"},
        )
        assert reply.is_success, reply.text
        spin(api)
    controller.stop("Source " + ARTICLE)
    spin(api)
    run = svc.db.run(rid)
    assert run["status"] == "completed" and run["web_search"]["retrieval"] == "unknown"
    assert [p["method"] for p in controller.requests].count("turn/start") == 1
    assert original == controller.turn
    events = svc.db.events(cid, 0)
    assert any(e["type"] == "text.delta" and ARTICLE in e["data"]["text"] for e in events)
    ended = next(e for e in events if e["type"] == "web_search.completed")
    assert not ended["data"]["results_available"] and "result_count" not in ended["data"]
    assert not any(e["type"] == "web_page.opened" for e in events)
    if mode == "plan":
        assert svc.db.conv(cid)["plans"][-1]["search_sources"]
    if mode == "goal":
        assert checks == svc.cfg.goal_checks
    else:
        assert ended["data"]["steering_seq"] < ended["id"]


def test_controller_mode_mismatch_blocks_dispatch(env, search, controller):
    api, svc, _, _ = env
    controller.override = "cached"
    result = chat(api, "live")
    assert result.status_code == 503
    assert not any(p["method"] == "turn/start" for p in controller.requests)
    assert not svc.sessions.live


def test_wrong_turn_and_disabled_observations_rejected(env, search, controller):
    api, svc, _, _ = env
    cid, rid, _ = start(env)
    controller.notice("item/started", turnId="stale", item={"type": "webSearch", "id": "forged"})
    spin(api)
    assert svc.db.run(rid)["status"] == "interrupted"
    assert not svc.db.sql("SELECT 1 FROM search_actions").fetchone()


@pytest.fixture(params=["application", "chatbot"])
def chatbot_key(env, search, request, monkeypatch):
    _, svc, _, _ = env
    if request.param == "application":
        monkeypatch.delenv("HARNESS_API_KEY", raising=False)
        return install(svc), "live"
    policy = svc.cfg.key_policies["personal"].model_copy(deep=True)
    policy.chatbot = True
    svc.cfg.key_policies["chatbot"] = policy
    return {"Authorization": "Bearer " + svc.auth.issue("alice", "browser", "chatbot")}, "disabled"


def test_chatbot_flags(env, chatbot_key):
    api, svc, _, _ = env
    headers, default = chatbot_key
    no_web = dict(params={"function_calling": "native"}, tool_ids=[], features={"web_search": False})
    cid = api.post("/v1/conversations", headers=headers, json={}).json()["id"]
    bound = {**headers, "X-Harness-Conversation-Id": cid}
    for fields, expected in [
        ({}, default),
        ({"harness": WEB}, "live"),
        ({"features": {"web_search": False}}, "disabled"),
        ({"features": {"web_search": True}}, "live"),
        ({"tool_ids": []}, "disabled"),
        ({"tool_ids": ["server:websearch"]}, "live"),
        (no_web, "disabled"),
        ({"tool_ids": ["server:websearch"], "features": {"web_search": True}}, "live"),
    ]:
        result = chat(api, headers=bound, **fields)
        assert result.status_code == 200, result.text
        assert result.headers["x-harness-web-search-mode"] == expected
        assert svc.sessions.live[cid].driver.search_mode == expected
    assert (
        chat(
            api, headers=headers, features={"web_search": False}, tool_ids=["server:websearch"]
        ).status_code
        == 400
    )
    svc.cfg.web_search.owner_modes = {"alice": {"disabled"}}
    assert chat(api, headers=headers, tool_ids=["server:websearch"]).status_code == 403


@pytest.fixture
def chatbot_tools():
    from test_chatbot_contract import CHATBOT, research_schemas

    if CHATBOT.is_dir():
        return research_schemas(include_web=True)

    schemas = {
        "web_search": ({"query": {"type": "string"}}, "query"),
        "read_url": (
            {
                "url": {"type": "string"},
                "find": {"type": "string", "maxLength": 200},
                "offset": {"type": "integer", "minimum": 0},
            },
            "url",
        ),
        "document_search": ({"query": {"type": "string"}}, "query"),
        "document_read": ({"file_id": {"type": "string"}, "location": {"type": "string"}}, "file_id"),
        "python_analysis": (
            {
                "code": {"type": "string"},
                "file_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
            },
            "code",
        ),
    }
    return [
        dict(
            type="function",
            function=dict(
                name=name,
                parameters=dict(
                    type="object", properties=props, required=[key], additionalProperties=False
                ),
            ),
        )
        for name, (props, key) in schemas.items()
    ]


def test_chatbot_research_bundle(env, search, chatbot_key, chatbot_tools):
    api, svc, _, _ = env
    headers, _ = chatbot_key
    tools = chatbot_tools
    native = {"function_calling": "native"}
    cid = api.post("/v1/conversations", headers=headers, json={}).json()["id"]
    bound = {**headers, "X-Harness-Conversation-Id": cid}
    documents = tools[2:]
    result = chat(api, headers=bound, tools=documents, params=native)
    assert result.status_code == 200, result.text
    assert result.headers["x-harness-web-search-mode"] == "disabled"
    assert svc.sessions.live[cid].driver.search_mode == "disabled"
    researched = chat(api, prompt="[web]", headers=bound, tools=tools, params=native)
    assert researched.status_code == 200, researched.text
    assert researched.json()["choices"][0]["message"]["content"] == ANSWER
    assert "tool_calls" not in researched.json()["choices"][0]["message"]
    assert svc.sessions.live[cid].driver.search_mode == "live"
    streamed = chat(
        api,
        prompt="[web]",
        headers=bound,
        tools=tools,
        params=native,
        stream=True,
        tool_ids=["server:websearch"],
    )
    assert streamed.status_code == 200 and streamed.headers["x-harness-web-search-mode"] == "live"
    assert streamed.text.strip().endswith("data: [DONE]") and "tool_calls" not in streamed.text
    assert any(e["type"] == "web_search.completed" for e in history(api, streamed, bound))
    search.qualified.clear()
    assert chat(api, headers=bound, tools=tools, params=native).status_code == 503
    assert len(svc.router.registry.commands) == 3


@pytest.mark.parametrize("finish", [False, True])
def test_chatbot_research_continuation(env, chatbot_key, chatbot_tools, finish):
    api, svc, _, _ = env
    headers, _ = chatbot_key
    tools = chatbot_tools
    native = {"function_calling": "native"}
    response = chat(api, prompt="[tool] research", headers=headers, tools=tools, params=native)
    assert response.is_success, response.text
    rid = response.headers["x-harness-run-id"]
    assert [t["function"]["name"] for t in svc.db.run(rid)["tools"]] == [
        "document_search",
        "document_read",
        "python_analysis",
    ]
    call = response.json()["choices"][0]["message"]["tool_calls"][0]
    assert call["function"]["name"] == "document_search"
    payload = dict(
        model=CODEX,
        params=native,
        tools=tools,
        messages=[
            dict(role="assistant", content=None, tool_calls=[call]),
            dict(role="tool", tool_call_id=call["id"], content="document excerpt"),
        ],
    )
    locked = api.post(CHAT, json=dict(payload, tools=tools[2:]), headers=headers)
    assert locked.status_code == 409 and locked.json()["error"]["code"] == "search_policy_locked"
    cid = response.headers["x-harness-conversation-id"]
    first_driver = svc.sessions.live[cid].driver
    if finish:
        payload.update(tools=[], features={"web_search": False}, tool_ids=[])
    expected = "disabled" if finish else "live"
    final = api.post(CHAT, json=payload, headers=headers)
    assert final.status_code == 200 and final.headers["x-harness-web-search-mode"] == expected
    assert final.headers["x-harness-run-id"] == rid
    assert final.headers["x-harness-conversation-id"] == cid
    assert svc.sessions.live[cid].driver.search_mode == expected
    if finish:
        assert not first_driver.healthy
    assert api.post(CHAT, json=payload, headers=headers).status_code == 409


def test_chatbot_rejects_malformed_bundles_before_dispatch(env, chatbot_key, chatbot_tools):
    api, svc, _, _ = env
    headers, _ = chatbot_key
    tools = chatbot_tools
    documents = tools[2:]
    native = {"function_calling": "native"}
    assert chat(api, headers=headers, tools=tools).status_code == 400
    assert chat(api, headers=headers, params=native, tools=tools[:-1]).status_code == 400
    documents[0]["function"]["parameters"]["additionalProperties"] = True
    assert chat(api, headers=headers, params=native, tools=tools).status_code == 400
    assert chat(api, headers=headers, params=native, tools=documents).status_code == 400
    documents[0]["function"]["parameters"]["additionalProperties"] = False
    tools[1]["function"]["parameters"]["additionalProperties"] = True
    assert chat(api, headers=headers, params=native, tools=tools).status_code == 400
    assert not svc.router.registry.commands


def test_concurrent_devices_and_revocation(env, search):
    import asyncio

    api, svc, _, _ = env
    svc.cfg.key_policies["limited"] = svc.cfg.key_policies["personal"].model_copy(deep=True)
    restricted = svc.cfg.key_policies["limited"]
    restricted.scopes.discard("search:live")
    headers = {"Authorization": "Bearer " + svc.auth.issue("alice", "limited", "limited")}
    cid, rid, _ = start(env, message="[web] hold")
    path = CONV + cid + "/runs"
    assert api.post(path, json=dict(input="private", harness=WEB), headers=headers).status_code == 403
    old = svc.sessions.live[cid].driver

    async def queue():
        return await asyncio.gather(
            *[
                api.client.post(
                    path, json=dict(input="private"), headers=headers | {"Idempotency-Key": "queued"}
                )
                for _ in range(3)
            ]
        )

    queued = api.runner.run(queue())
    assert all(x.status_code == 202 for x in queued) and len({x.json()["id"] for x in queued}) == 1
    assert queued[0].json()["web_search"]["mode"] == "disabled"
    svc.router.registry.hold.set()
    spin(api)
    assert not old.healthy and svc.sessions.live[cid].driver.search_mode == "disabled"
    assert len(svc.router.registry.commands) == 2
    svc.cfg.web_search = WebSearch(mode="disabled", allowed_modes={"disabled"})
    assert chat(api, "live").status_code == 403


def test_query_parameters_and_forged_links():
    from harness_api.search.evidence import public_url

    for value in (
        "http://169.254.169.254/",
        "https://localhost/",
        "http://[::1]/",
        "https://x:y@example.org",
        "file:///etc/passwd",
        "https://127.0.0.1",
        "javascript:bad",
    ):
        assert public_url(value) is None
    assert public_url(URL + "?token=abc#private") == URL


def test_portable_history_is_historical_only(env, search):
    import io
    import zipfile

    api, svc, _, _ = env
    response = chat(api, prompt="[web] twice")
    cid = response.headers["x-harness-conversation-id"]
    assert chat(api, prompt=ARTICLE, headers={"X-Harness-Conversation-Id": cid}).is_success
    assert api.post("/v1/harness/sessions/" + cid + "/stop").is_success
    archive = api.post(CONV + cid + "/export")
    assert archive.is_success
    with zipfile.ZipFile(io.BytesIO(archive.content)) as records:
        manifest = json.loads(records.read("manifest.json"))
    assert ARTICLE in manifest["history"][-1]["content"]
    assert len(manifest["research"]) == 3 and QUERY not in str(manifest)
    assert manifest["research"][-1]["url"] == "https://example.org/article"
    assert "private" not in str(manifest["research"])
    restored = api.post("/v1/harness/conversations/import", content=archive.content)
    assert restored.is_success, restored.text
    view = CONV + restored.json()["id"] + "/imported"
    research = api.get(view).json()["research"]
    assert research[0]["source_id"] == research[1]["source_id"] != manifest["research"][0]["source_id"]
    assert research[0]["rid"] != response.headers["x-harness-run-id"]
    svc.cfg.key_policies["personal"].scopes.discard("search:sources:read")
    assert "research" not in api.get(view).json()
    assert len(svc.router.registry.commands) == 2


def test_revocation_stops_live_worker(env, search):
    import asyncio

    api, svc, _, _ = env
    cid, rid, _ = start(env, message="[web] hold")
    driver = svc.sessions.live[cid].driver
    svc.cfg.web_search = WebSearch(mode="disabled", allowed_modes={"disabled"})
    api.runner.run(asyncio.sleep(1.15))
    assert not driver.healthy and cid not in svc.sessions.live
    assert svc.db.run(rid)["status"] == "interrupted"
    assert len(svc.router.registry.commands) == 1
    assert api.post(RUN + rid + "/resume", json={"side_effects_reconciled": True}).status_code == 403


@pytest.mark.parametrize("mode", ["disabled", "live", "cached"])
def test_search_virtual_address_space_preserves_memory_cap(env, tmp_path, monkeypatch, mode):
    import asyncio
    import sys

    from harness_api.platforms.linux import Group
    from harness_api.platforms.process import Process

    if sys.platform != "linux":
        pytest.skip("WSL cgroups")
    api, svc, _, _ = env
    cfg = svc.cfg.model_copy(deep=True)
    cfg.execution_profile = "wsl2"
    cfg.isolation.launcher["wsl2"] = "/controller"
    cfg.isolation.memory_mib = 4096
    cfg.web_search.code_mode_host_sha256 = "a" * 64
    active = mode != "disabled"
    maximum = tmp_path / "memory.max"
    swap = tmp_path / "memory.swap.max"
    swap.write_text("max")
    maximum.write_text(str(4096 * 1024**2))
    launches = []

    def group(self, limits):
        assert limits.memory_mib == 4096
        self.root = tmp_path

    async def spawn(*args, **kwargs):
        launches.append(args)

    async def receipt():
        return dict(
            sandbox_ready=True,
            profile="wsl2",
            access="workspace",
            web_search=mode,
            code_mode_host_sha256=cfg.web_search.code_mode_host_sha256 if active else None,
        )

    monkeypatch.setattr(Group, "__init__", group)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    proc = Process()
    monkeypatch.setattr(proc, "receive", receipt)

    def launch():
        api.runner.run(proc.launch(cfg, tmp_path, "codex", "normal", ["/bin/codex"], search_mode=mode))

    launch()
    (args,) = launches
    policy = json.loads(args[args.index("--policy") + 1])
    assert policy["memory_mib"] == (16384 if active else 4096)
    assert swap.read_text() == ("0" if active else "max")
    assert maximum.read_text() == str(4096 * 1024**2)
    assert any("RLIMIT_DATA" in arg for arg in args) == active
    if active:
        maximum.write_text("max")
        with pytest.raises(Fault, match="memory limits"):
            launch()
        assert len(launches) == 1


def test_search_host_pin(env, tmp_path):
    import os

    from harness_api.adapters import hash_file
    from harness_api.search.native import verified_host_hash

    if os.name != "posix":
        pytest.skip("WSL helper")
    _, svc, _, _ = env
    cfg = svc.cfg
    cfg.harnesses["codex"].executable[cfg.execution_profile] = str(tmp_path / "codex")
    host = tmp_path / "codex-code-mode-host"
    host.write_bytes(b"fixture")
    host.chmod(0o700)
    with pytest.raises(ValueError):
        verified_host_hash(cfg)
    cfg.web_search.code_mode_host_sha256 = hash_file(host)
    assert verified_host_hash(cfg) == hash_file(host)
    host.write_bytes(b"changed")
    with pytest.raises(ValueError):
        verified_host_hash(cfg)
    host.rename(tmp_path / "other")
    host.symlink_to(tmp_path / "other")
    cfg.web_search.code_mode_host_sha256 = hash_file(host)
    with pytest.raises(ValueError):
        verified_host_hash(cfg)


@pytest.mark.parametrize("version", ["0.179.0", "0.180.0", "0.181.0", "1.2.3"])
def test_real_qualified_record_binding(env, monkeypatch, tmp_path, version):
    from harness_api.adapters import identity
    from harness_api.search import native

    _, svc, _, _ = env
    strategy = NativeSearch(svc.router.registry)
    strategy.pin = "pinned"
    record = tmp_path / "proof"
    record.write_text("original")
    strategy.paths = (record,)
    strategy.assets = (identity(record),)
    values = ("mock-codex", "high", "normal", "live")
    key = native.qualification_key(strategy.pin, *values)
    monkeypatch.setitem(
        svc.router.registry.reports, CODEX, dict(transport="codex-app-server", version=version)
    )
    strategy.records[key] = dict(
        schema_version=1,
        identity="pinned",
        model=values[0],
        effort=values[1],
        run_mode="normal",
        mode="live",
        transport="codex-app-server",
        action_observed=True,
        control_passed=True,
        source_verified=True,
    )
    assert strategy.capabilities(CODEX, *values) is None
    strategy.records[key]["effective_mode_verified"] = True
    assert strategy.capabilities(CODEX, *values).observability == "actions"
    strategy.records[key]["version"] = "0.178.0"
    assert strategy.capabilities(CODEX, *values) is None
    strategy.records[key]["version"] = version
    strategy.records[key]["evidence"] = dict(
        structured_results=True,
        result_titles=True,
        result_snippets=False,
        search_retrieval_confirmation=True,
        page_access_confirmation=True,
    )
    qualified = strategy.capabilities(CODEX, *values)
    assert qualified.observability == "results" and qualified.evidence.search_retrieval_confirmation
    assert qualified.evidence.result_titles and not qualified.evidence.result_snippets
    assert not qualified.evidence.page_access_confirmation and not qualified.standard_calls
    assert strategy.capabilities(CODEX, *values[:-1], "cached") is None
    record.write_text("replaced proof")
    assert strategy.capabilities(CODEX, *values) is None


def test_waiting_continuation_retains_turn(env, search, controller):
    api, svc, _, _ = env
    cid, rid, token = start(env)
    turn = svc.db.run(rid)["search_turn"]
    controller.tool("harness_question", question="What release?")
    spin(api)
    assert send(api, rid, token).status_code == 409
    iid = svc.db.run(rid)["interaction_id"]
    res = api.post("/v1/harness/interactions/" + iid + "/answer", json={"answers": {"reply": "stable"}})
    assert res.is_success
    spin(api)
    item = dict(type="webSearch", id="observed", action={"type": "search"})
    controller.notice("item/started", item=item, turnId=controller.turn)
    controller.notice("item/completed", item=item, turnId=controller.turn)
    controller.stop(URL)
    spin(api)
    assert svc.db.run(rid)["status"] == "completed"
    assert [e["data"]["turn_id"] for e in svc.db.events(cid, 0) if e["type"] == "web_search.started"] == [
        turn
    ]
    assert len([p for p in controller.requests if p["method"] == "turn/start"]) == 1


def test_qualified_controller_projects_batch_queries_without_page_details(env, search, controller):
    import runpy
    import sys

    if sys.platform != "linux":
        pytest.skip("WSL controller")
    api, svc, _, _ = env
    svc.cfg.web_search = WebSearch(retain_queries=True, detail_retention_days=30)
    scopes = svc.cfg.key_policies["personal"].scopes
    scopes.add("search:queries:read")
    scopes.discard("search:sources:read")
    project = runpy.run_path("scripts/codex-cli-linux.py")["search_item"]
    cid, rid, _ = start(env)
    for n, action in enumerate(
        [
            dict(type="search", query=QUERY),
            dict(type="search", queries=[ARTICLE, "sk-" + "x" * 20, "第二", "x" * 1025]),
            dict(type="openPage", url=URL + "?token=private"),
        ]
    ):
        started = dict(type="webSearch", id=str(n), query="", action=None)
        end = project(dict(started, action=action, query="display only", results=["withheld"]))
        assert "display only" not in str(end) and "withheld" not in str(end)
        controller.notice("item/started", item=project(started), turnId=controller.turn)
        controller.notice("item/completed", item=end, turnId=controller.turn)
    controller.stop("Finished")
    spin(api)
    events = api.get(CONV + cid + "/events", params={"run_id": rid, "poll": "true"}).json()["data"]
    completed = [e["data"] for e in events if e["type"] == "web_search.completed"]
    assert [data.get("query") for data in completed] == [QUERY, ARTICLE + "\n第二", None]
    assert not any("url" in item for item in completed)
    assert "private" not in str(completed[-1])
    assert QUERY not in str(svc.db.events(cid, 0))


def test_probe_arguments_and_controller_projection():
    import runpy
    import sys

    if sys.platform != "linux":
        pytest.skip("WSL controller")
    gate = runpy.run_path("scripts/codex-cli-linux.py")["AppSubmission"]()
    assert gate.prepare_rpc(
        dict(id=1, method="config/read", params={"cwd": "/workspace", "includeLayers": False})
    )
    packet = {
        "id": 1,
        "result": {"config": {"other": "hidden", "web_search": "live"}, "layers": ["private"]},
    }
    gate.observe(packet)
    assert packet == {"id": 1, "result": {"mode": "live"}}
    assert gate.prepare_rpc(dict(id=2, method="configRequirements/read", params=None))
    packet = {"id": 2, "result": {"requirements": {"allowedWebSearchModes": ["live"], "other": "hidden"}}}
    gate.observe(packet)
    assert packet == {"id": 2, "result": {"allowed": ["live"]}}
    with pytest.raises(ValueError):
        gate.prepare_rpc(
            dict(id=3, method="config/read", params={"cwd": "/private", "includeLayers": True})
        )
    with pytest.raises(ValueError):
        gate.prepare_rpc(
            dict(
                id=4,
                method="thread/start",
                params=dict(
                    sandbox="read-only",
                    cwd="/workspace",
                    approvalPolicy="never",
                    config={"web_search": "live"},
                ),
            )
        )


def test_pause_resume_requires_reconciliation(env, search):
    api, svc, _, _ = env
    cid, rid, _ = start(env, message="[web] hold")
    assert api.post(RUN + rid + "/pause").is_success
    assert svc.db.run(rid)["uncertain"]
    assert api.post(RUN + rid + "/resume", json={}).status_code == 409
    assert len(svc.router.registry.commands) == 1
    assert any(e["type"] == "web_search.unconfirmed" for e in svc.db.events(cid, 0))


def test_qualification_probe_is_disposable(env, search, controller, tmp_path, monkeypatch):
    import asyncio

    from harness_api.search.qualification import exercise

    api, svc, _, _ = env
    send_packet = controller.send

    async def answer(packet):
        await send_packet(packet)
        if packet.get("packet", {}).get("method") == "turn/start":
            item = dict(type="webSearch", id="a", action=dict(type="search"))
            controller.notice("item/started", item=item, turnId=controller.turn)
            controller.notice("item/completed", item=item, turnId=controller.turn)
            controller.stop("2024-10-07 3.13.0 https://www.python.org/downloads/release/python-3130/")

    monkeypatch.setattr(controller, "send", answer)

    async def run():
        async with asyncio.timeout(2):
            return await exercise(
                svc.router.registry,
                tmp_path,
                dict(underlying_model="mock-codex", reasoning_effort="high"),
                "cached",
                "normal",
                "Check a public release.",
            )

    events = api.runner.run(run())
    assert check_answer(events, "3.13.0", "2024-10-07") == 1
    assert set(controller.allowed) == {"harness_progress"}
    assert not svc.db.sql("SELECT * FROM conversations").fetchone()


def test_stateless_research_without_uploads(env, chatbot_key, chatbot_tools):
    api, svc, _, _ = env
    auth, _ = chatbot_key
    headers = {**auth, "X-Harness-Interaction-Mode": "stateless"}
    native = {"function_calling": "native"}
    web, docs, python = chatbot_tools[:2], chatbot_tools[2:4], chatbot_tools[4:]
    for tools in [python, web + python, docs + python, chatbot_tools]:
        result = chat(api, prompt="[web]", headers=headers, tools=tools, params=native, stream=True)
        assert result.is_success, result.text
        enabled = tools[0] == web[0]
        assert result.headers["x-harness-web-search-mode"] == ("live" if enabled else "disabled")
        if enabled:
            assert any(e["type"] == "web_search.completed" for e in history(api, result, auth))
        run = svc.db.run(result.headers["x-harness-run-id"])
        assert run["tools"] == [tool for tool in tools if tool not in web]
    malformed = dict(python[0], function=dict(python[0]["function"], parameters={"type": "object"}))
    for tools in [web, python * 2, web[:1] + python, docs[:1] + python, web + [malformed], [malformed]]:
        assert chat(api, headers=headers, tools=tools, params=native).status_code == 400
    assert chat(api, headers=auth, tools=web + python, params=native).status_code == 400
    assert (
        chat(
            api, headers=headers, tools=web + python, params=native, features={"web_search": False}
        ).status_code
        == 400
    )
    assert len(svc.router.registry.commands) == 4
