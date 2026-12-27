"""Offline warm-worker comparison. Run with pytest -s to print local measurements."""

import statistics
import time

import pytest
from test_web_search import search as search


@pytest.mark.parametrize("scenario", ["disabled", "auto", "observed"])
def test_request_overhead(env, request, scenario, monkeypatch):
    api, svc, _, _ = env
    if scenario != "disabled":
        request.getfixturevalue("search")
    timings = []
    admission = []
    sizes = []
    events = []
    original = svc.admit

    def admit(*args, **kwargs):
        before = time.perf_counter()
        ticket = original(*args, **kwargs)
        admission.append((time.perf_counter() - before) * 1000)
        return ticket

    monkeypatch.setattr(svc, "admit", admit)
    headers = {}
    for _ in range(21):
        data = {"messages": [{"role": "user", "content": "[web]" if scenario == "observed" else "Hello"}]}
        before = time.perf_counter()
        response = api.post("/v1/chat/completions", json=data, headers=headers)
        timings.append((time.perf_counter() - before) * 1000)
        assert response.status_code == 200
        cid = response.headers["x-harness-conversation-id"]
        headers = {"X-Harness-Conversation-Id": cid}
        rid = response.headers["x-harness-run-id"]
        events.append(len(svc.db.events(cid, 0, rid=rid)))
        sizes.append(len(response.content) + sum(len(k) + len(v) + 4 for k, v in response.headers.items()))
    assert svc.router.registry.starts == 1 and len(svc.router.registry.commands) == 21
    assert max(sizes) < 4096
    print(
        scenario,
        dict(
            warm_median_ms=round(statistics.median(timings[1:]), 3),
            admission_p95_ms=round(sorted(admission[1:])[18], 3),
            events=statistics.median(events[1:]),
            bytes=statistics.median(sizes[1:]),
            worker_restarts=svc.router.registry.stops,
        ),
    )
