"""Native result payloads exercised through the pinned filter, App Server driver, API and replay."""

import json
import runpy
import sys
from contextlib import contextmanager
from dataclasses import asdict, replace

import pytest
from pydantic import ValidationError
from test_app_steering import controller as controller
from test_application_key import install
from test_steering import RUN
from test_web_search import QUERY, chat, history
from test_web_search import search as search

from harness_api.config import WebSearch
from harness_api.search.evidence import PUBLIC_EVENTS, native_results
from harness_api.search.models import SearchEvidence
from harness_api.search.qualification import check_evidence
from harness_api.services.portable import snapshot
from harness_api.storage import Store

URL = "https://www.python.org/downloads/release/python-3153/?lang=ja#notes"
RESULT = dict(
    type="text_result",
    url=URL,
    title="Python release",
    snippet="Short public excerpt 日本語",
    ref_id="turn0search0",
)
PROOF = SearchEvidence(True, True, True, True)
HEADER = {"X-Harness-Search-Evidence": "true"}


@pytest.fixture
def projection():
    if sys.platform != "linux":
        pytest.skip("WSL controller")
    return runpy.run_path("scripts/codex-cli-linux.py")["search_item"]


@pytest.fixture
def research(env, search, controller, projection, monkeypatch):
    _, svc, _, _ = env
    monkeypatch.delenv("HARNESS_API_KEY", raising=False)
    app = install(svc)
    svc.cfg.web_search = WebSearch(
        detail_retention_days=30,
        retain_queries=True,
        application_source_details=True,
        application_query_details=True,
    )
    original = search.capabilities

    def caps(*args):
        base = original(*args)
        if base:
            return replace(
                base, evidence=PROOF, standard_calls=False, complete_sources=False, citations=False
            )

    monkeypatch.setattr(search, "capabilities", caps)
    actions = [dict(results=[RESULT])]
    send = controller.send

    async def drive(event):
        await send(event)
        if event.get("packet", {}).get("method") != "turn/start":
            return
        for index, data in enumerate(actions):
            item = dict(type="webSearch", id=str(index))
            if not data.get("missing_start"):
                controller.notice(
                    "item/started", turnId=controller.turn, item=projection(dict(item, action=None))
                )
            action = data.get("action", dict(type="search", query=QUERY))
            end = projection({**item, **data, "action": action})
            for _ in range(2):
                controller.notice("item/completed", turnId=controller.turn, item=end)
        controller.stop("Public answer https://example.org/answer?id=42#part")

    monkeypatch.setattr(controller, "send", drive)
    return app, actions


def test_chatbot_example_uses_one_request(env, research, controller):
    api, _, _, _ = env
    app, _ = research
    requests = []

    class Client:
        @staticmethod
        @contextmanager
        def stream(method, path, *, headers, json):
            requests.append((method, path))
            yield api.request(method, "/v1/" + path, headers=app | headers, json=json)

    example = runpy.run_path("examples/chatbot/search_evidence.py")
    items = list(example["research"](Client(), "Find a public release."))
    assert requests == [("POST", "chat/completions")]
    assert len([p for p in controller.requests if p["method"] == "turn/start"]) == 1
    assert items[0][0] == "binding"
    cid, rid = items[0][1]
    events = [value for kind, value in items if kind == "evidence"]
    assert all((e["conversation_id"], e["run_id"]) == (cid, rid) for e in events)
    assert [e["data"]["url"] for e in events if e["type"] == "source.discovered"] == [URL]
    assert events[-1]["data"]["counts"]["verified_searches"] == 1
    assert "".join(value for kind, value in items if kind == "answer") == (
        "Public answer https://example.org/answer?id=42#part"
    )


def test_result_stream_matches_replay_and_expiry(env, research, controller):
    api, svc, keys, clock = env
    app, actions = research
    actions.extend(
        [dict(results=[RESULT]), dict(action={"type": "openPage", "url": URL}, results=[RESULT])]
    )
    headers = app | HEADER | {"Idempotency-Key": "results"}
    res = chat(api, headers=headers, stream=True, tool_ids=["server:websearch"])
    assert res.status_code == 200, res.text
    rid = res.headers["x-harness-run-id"]
    cid = res.headers["x-harness-conversation-id"]
    frames = [json.loads(line[6:]) for line in res.text.splitlines() if line.startswith("data: {")]
    inline = [f["harness"]["event"] for f in frames if "harness" in f]
    assert inline and inline == [e for e in history(api, res, app) if e["type"].startswith(PUBLIC_EVENTS)]
    assert (
        "".join(f["choices"][0]["delta"].get("content", "") for f in frames)
        == "Public answer https://example.org/answer?id=42#part"
    )
    assert all(f["choices"][0]["delta"] == {} for f in frames if "harness" in f)
    assert res.text.endswith("data: [DONE]\n\n")
    assert QUERY in res.text
    assert chat(api, headers=headers, stream=True, tool_ids=["server:websearch"]).text == res.text
    assert len([p for p in controller.requests if p["method"] == "turn/start"]) == 1
    assert (
        chat(
            api, headers=app | {"Idempotency-Key": "results"}, stream=True, tool_ids=["server:websearch"]
        ).status_code
        == 409
    )
    assert [e["id"] for e in inline] == sorted(set(e["id"] for e in inline))
    results = [e["data"] for e in inline if e["type"] == "source.discovered"]
    assert len(results) == 2
    assert results[0]["source_id"] == results[1]["source_id"]
    assert results[0]["search_id"] != results[1]["search_id"]
    assert (
        results[0]["position"] == 1 and results[0]["ref_id"] == "turn0search0" and "rank" not in results[0]
    )
    assert results[0]["snippet"] == RESULT["snippet"] and results[0]["url"] == URL
    ended = [e["data"] for e in inline if e["type"] == "web_search.completed"]
    assert [e["retrieval"] for e in ended] == ["verified", "verified", "unknown"]
    assert ended[-1]["page_access"] == "unknown" and ended[-1]["url"] == URL
    assert not any(e["type"] in ("web_page.opened", "citation.created") for e in inline)
    assert inline[-1]["data"]["counts"]["verified_searches"] == 2
    assert inline[-1]["data"]["counts"]["unknown"] == 1
    path = RUN + rid + "?include=web_search.sources"
    rows = api.get(path, headers=app).json()["sources"]["data"]
    assert [s["relation"] for s in rows] == ["discovered", "discovered", "requested", "mentioned"]
    assert rows[0]["snippet"] == RESULT["snippet"] and rows[0]["title"] == RESULT["title"]
    assert (
        api.get(path + "&after=" + str(rows[1]["seq"]), headers=app).json()["sources"]["data"] == rows[2:]
    )
    assert api.get(path, headers=keys[2]).status_code == 404
    assert api.get(path).json()["sources"]["data"] == rows
    svc.cfg.key_policies["personal"].scopes.remove("search:sources:read")
    assert api.get(path).status_code == 403
    assert RESULT["snippet"] not in str(history(api, res))
    assert RESULT["title"] not in str(history(api, res))
    assert "turn0search0" not in str(history(api, res))
    assert "python-3153" not in str(snapshot(svc.db, svc.db.conv(cid), include_sources=True))
    assert "python-3153" not in str(svc.db.events(cid, 0))
    assert not svc.db.sql("SELECT 1 FROM search_sources WHERE url LIKE '%python-3153%'").fetchone()
    clock.value += 30 * 86400
    replay = history(api, res, app)
    assert "python-3153" not in str(replay) and "turn0search0" not in str(replay)
    assert [e["data"]["details"] for e in replay if e["type"] == "source.discovered"] == ["expired"] * 2
    assert [s["relation"] for s in api.get(path, headers=app).json()["sources"]["data"]] == ["mentioned"]
    svc.db.expire_search_details()
    assert not svc.db.sql("SELECT 1 FROM search_result_details").fetchone()
    assert "Short public excerpt" not in "".join(svc.db.db.iterdump())


@pytest.mark.parametrize(
    "item,status,available,count",
    [
        ({}, "ended", False, None),
        (dict(results=None), "ended", False, None),
        (dict(results=[]), "empty", True, 0),
        (dict(results=["opaque", {"type": "unknown", "url": URL}]), "ended", False, None),
        (dict(results=[RESULT], missing_start=True), "ended", False, None),
        (dict(results=[RESULT]), "verified", True, 1),
        (dict(results=[None, RESULT]), "verified", True, 2),
        (dict(results=[RESULT] * 101), "verified", True, 101),
    ],
)
def test_classify_native_completion(env, research, item, status, available, count):
    api, svc, _, _ = env
    app, actions = research
    actions[:] = [item]
    res = chat(api, headers=app)
    events = history(api, res, app)
    ended = [e["data"] for e in events if e["type"] == "web_search.completed"]
    if count == 101:
        events += history(api, res, app, events[-1]["id"])
        ended = [e["data"] for e in events if e["type"] == "web_search.completed"]
    assert len(ended) == 1
    end = ended[0]
    assert (end["status"], end["results_available"], end.get("result_count")) == (status, available, count)
    assert QUERY in str(end)
    if count == 2:
        source = next(e["data"] for e in events if e["type"] == "source.discovered")
        assert source["position"] == 2 and end["partial"] and end["returned_count"] == 1
    if count == 101:
        assert end["truncated"] and end["returned_count"] == 100
    if status != "verified":
        assert not svc.db.sql("SELECT 1 FROM search_result_details").fetchone()


def test_native_projection_and_control(projection):
    raw = dict(
        id="id",
        action=dict(type="search"),
        results=[
            dict(RESULT, private="hidden", rank=3),
            dict(RESULT, url="http://127.0.0.1/private"),
            dict(RESULT, url="https://example.org/?token=hidden"),
            dict(RESULT, url="http://169.254.169.254/"),
            dict(RESULT, url="https://user:hidden@example.org"),
            dict(
                RESULT, snippet="Bearer " + "x" * 20, title="private?token=hidden", ref_id="a?token=hidden"
            ),
            dict(RESULT, snippet="x" * 1500),
            dict(type="other", data="hidden"),
        ],
    )
    item = projection(raw)
    assert "hidden" not in str(item) and "Bearer" not in str(item)
    assert item["result_count"] == 8 and item["results_truncated"]
    batch = native_results(item, asdict(PROOF))
    a, b, c = batch["native_results"]
    assert a.rank == 3 and b.position == 6 and b.title is b.snippet is b.ref_id is None
    assert len(c.snippet) == 1024
    assert not native_results(item, {})
    events = [
        dict(type="search", phase="started", provider_id="id", turn_id="t"),
        dict(type="search", phase="ended", provider_id="id", turn_id="t", action="search", **batch),
    ]
    record = check_evidence(events)
    assert record["structured_results"] and record["public_control_entries"] == 3
    assert record["result_titles"] and record["result_snippets"] and not record["page_access_confirmation"]
    assert "python-3153" not in str(record) and "snippet" not in str(record.values())
    events[0]["turn_id"] = "different"
    assert not check_evidence(events)["structured_results"]


def test_header_permissions_and_disabled_by_default(env, research):
    api, svc, _, _ = env
    app, actions = research
    assert chat(api, headers=app | HEADER).status_code == 400
    assert chat(api, headers={"X-Harness-Search-Evidence": "invalid"}, stream=True).status_code == 400
    assert (
        api.post("/v1/responses", json=dict(input="hello", stream=True), headers=HEADER).status_code == 400
    )
    assert not svc.db.sql("SELECT 1 FROM runs").fetchone()
    result = chat(api, stream=True)
    assert '"harness":' not in result.text
    path = RUN + result.headers["x-harness-run-id"] + "?include=web_search.sources"
    assert api.get(path, headers=app).status_code == 404
    svc.cfg.web_search.application_source_details = False
    assert chat(api, headers=app | HEADER, stream=True).status_code == 403
    with pytest.raises(ValidationError):
        WebSearch(application_source_details=True)


def test_v5_result_migration_and_shorter_retention(env, research, tmp_path):
    api, svc, _, clock = env
    app, _ = research
    cfg = svc.cfg.model_copy(deep=True)
    cfg.data_root = tmp_path / "db"
    backup = Store(cfg, clock)
    svc.db.db.backup(backup.db)
    backup.sql("DROP TABLE search_result_details")
    backup.sql("PRAGMA user_version=5")
    backup.close()
    backup = Store(cfg, clock)
    assert backup.sql("PRAGMA user_version").fetchone()[0] == 6
    result = chat(api, headers=app)
    assert "Short public" in str(history(api, result, app))
    svc.db.db.backup(backup.db)
    backup.close()
    clock.value += 86400
    cfg.web_search.detail_retention_days = 1
    backup = Store(cfg, clock)
    assert not backup.sql("SELECT 1 FROM search_result_details").fetchone()
    assert backup.sql("SELECT 1 FROM events WHERE kind='source.discovered'").fetchone()
    backup.close()
