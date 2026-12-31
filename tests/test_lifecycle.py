import asyncio

import pytest
from conftest import gateway

from harness_api.config import AGY, CLAUDE, CODEX


def post(c, cid=None, prompt="Hi", key=None, **kwargs):
    body = dict(input=prompt, **kwargs)
    if cid:
        body["conversation"] = cid
    return c.post("/v1/responses", json=body, headers={"Idempotency-Key": key} if key else {})


def sid(cid):
    return "/v1/harness/sessions/" + cid


def test_idle_and_renewal(env):
    c, svc, auth, t = env
    first = post(c, key="original")
    cid = first.headers["x-harness-conversation-id"]
    url = sid(cid)
    session = c.get(url).json()
    assert session["idle_remaining_seconds"] == 1800
    epoch = svc.sessions.epoch[cid]
    t.value += 1740
    post(c, cid)
    t.value += 60
    assert post(c, key="original").json() == first.json()
    c.runner.run(svc.sessions.expire(cid, epoch))
    assert c.get(url).json()["idle_remaining_seconds"] == 1740
    assert c.post(url + "/start").json()["session_id"] == session["session_id"]
    t.value += 1740
    c.runner.run(svc.sessions.expire(cid, svc.sessions.epoch[cid]))
    assert c.get(url).json()["idle_deadline_at"] is None
    assert not c.get("/v1/harness/sessions").json()["data"]
    post(c, cid)
    assert c.get(url).json()["recovery_outcome"] == "native_resumed"
    assert svc.router.registry.starts == 2
    t.value += 1800
    post(c, cid)
    assert svc.router.registry.starts == 3


def test_session_controls(env):
    c, svc, auth, t = env
    cid = c.post("/v1/conversations", json={}).json()["id"]
    url = sid(cid)
    assert c.get(url).json()["state"] == "stopped"
    assert not svc.router.registry.starts
    for action in ("", "/stop", "/start", "/restart"):
        assert c.request("GET" if not action else "POST", url + action, headers=auth[2]).status_code == 404
    first = c.post(url + "/start").json()
    second = c.post(url + "/restart", headers={"Idempotency-Key": "test"}).json()
    assert second["session_id"] != first["session_id"]
    assert c.post(url + "/restart", headers={"Idempotency-Key": "test"}).json() == second
    assert svc.router.registry.commands == []
    assert not c.get("/v1/harness/sessions", headers=auth[2]).json()["data"]
    assert c.post(url + "/stop").json() == c.post(url + "/stop").json()


@pytest.mark.parametrize("model", [CODEX, CLAUDE, AGY])
def test_settings(env, model):
    c, svc, auth, t = env
    r = post(c, model=model)
    cid = r.headers["x-harness-conversation-id"]
    name = "mock-" + model.removeprefix("harness-api-")
    assert (
        post(c, cid, harness={"underlying_model": name + "-alt"}, reasoning={"effort": "high"}).status_code
        == 200
    )
    assert post(c, cid).status_code == 200
    actions = svc.router.registry.commands
    assert actions[0][1] == actions[2][1]
    assert actions[0][1]["reasoning_effort"] == ("xhigh" if model == CODEX else "provider_default")
    assert actions[1][1] == dict(underlying_model=name + "-alt", reasoning_effort="high")
    current = c.get(sid(cid)).json()
    bad = post(c, cid, harness={"reasoning_effort": "medium"}, reasoning={"effort": "high"})
    assert bad.status_code == 400
    assert post(c, cid, reasoning={"effort": "max"}).status_code == 400
    assert c.get(sid(cid)).json() == current


def test_busy_expiry_and_cancel(env):
    c, svc, auth, t = env
    cid = c.post("/v1/conversations", json={}).json()["id"]
    path = "/v1/harness/conversations/" + cid + "/runs"
    response = c.post(path, json={"input": "[hold]", "mode": "goal"})
    assert response.status_code == 202, response.text
    c.runner.run(asyncio.sleep(0.01))
    t.value += 2400
    c.runner.run(svc.sessions.expire(cid, svc.sessions.epoch[cid]))
    state = c.get(sid(cid)).json()
    assert state["idle_remaining_seconds"] == 0 and state["shutdown_deferred"]
    for action in ("stop", "restart"):
        assert c.post(sid(cid) + "/" + action).status_code == 409
    svc.router.registry.hold.set()
    c.runner.run(asyncio.sleep(0.01))
    assert c.get(sid(cid)).json()["state"] == "stopped"
    assert svc.db.run(response.json()["id"])["status"] == "completed"
    svc.router.registry.hold.clear()
    r = c.post(path, json={"input": "[hold]"}).json()
    c.runner.run(asyncio.sleep(0.01))
    assert c.post("/v1/harness/runs/" + r["id"] + "/cancel").json()["status"] == "cancelled"


def test_concurrent_and_queued_dedup(env):
    c, svc, auth, t = env
    cid = c.post("/v1/conversations", json={}).json()["id"]

    async def go():
        async def send(num):
            return await c.client.post(
                "/v1/responses",
                json={"input": str(num), "conversation": cid},
                headers={"Idempotency-Key": str(num)},
            )

        return await asyncio.gather(*(send(num) for num in [1, 2, 3, 2, 1]))

    results = c.runner.run(go())
    assert all(x.status_code == 200 for x in results)
    assert svc.router.registry.starts == 1
    assert len(svc.router.registry.commands) == 3
    assert [m["content"] for m in svc.db.conv(cid)["history"] if m["role"] == "user"] == ["1", "2", "3"]


def test_pending_across_boot(deployment):
    with gateway(deployment) as (c, svc, auth, t):
        cid = post(c, prompt="[ask]").headers["x-harness-conversation-id"]
        t.value += 1800
        c.runner.run(svc.sessions.expire(cid, svc.sessions.epoch[cid]))
        assert c.get(sid(cid)).json()["run_status"] == "awaiting_input"
    with gateway(deployment) as (c, svc, auth, t):
        assert not svc.router.registry.starts
        svc.router.registry.fail_resume = True
        result = c.post("/v1/responses", headers=auth[1], json=dict(input="yes", conversation=cid))
        assert result.status_code == 200
        assert c.get(sid(cid)).json()["recovery_outcome"] == "reconstructed"


def test_permission(env):
    c, svc, auth, t = env
    first = post(c, prompt="[permission]")
    cid = first.headers["x-harness-conversation-id"]
    path = f"/v1/harness/conversations/{cid}"
    assert post(c, cid, "yes").status_code == 409
    i = c.get(path + "/interactions").json()["data"][0]
    api = "/v1/harness/interactions/" + i["id"] + "/decision"
    body = {"decision": "allow_once", "operation_digest": i["operation_digest"]}
    assert c.post(api, headers=auth[2], json=body).status_code == 404
    assert c.post(api, json=dict(body, operation_digest="other")).status_code == 409
    t.value += 1801
    c.runner.run(svc.sessions.expire(cid, svc.sessions.epoch[cid]))
    h = {**auth[1], "Idempotency-Key": "answer"}
    assert c.post(api, json=body, headers=h).status_code == 200
    assert c.post(api, json=body, headers=h).status_code == 200
    assert c.post(api, json=dict(body, decision="deny"), headers=h).status_code == 409
    c.runner.run(asyncio.sleep(0.02))
    assert svc.db.run(i["run_id"])["status"] == "completed"
    events = c.get(path + "/events?poll=true").json()["data"]
    assert any(e["type"] == "permission.resolved" for e in events)
    assert len(c.get(path + "/events?poll=true&after=2").json()["data"]) == len(events) - 2


def test_uncertain_crash(env):
    c, svc, auth, t = env
    first = post(c, prompt="[crash]", key="crash")
    assert first.status_code == 502
    rid = first.headers["x-harness-run-id"]
    assert c.post("/v1/harness/runs/" + rid + "/resume").status_code == 409
    assert post(c, prompt="[crash]", key="crash").status_code == 502
    assert len(svc.router.registry.commands) == 1


def test_codex_version_change_reconstructs_without_reusing_thread(env):
    c, svc, _, _ = env
    h = svc.cfg.harnesses["codex"]
    h.qualified_version = "0.179.0"
    cid = post(c, prompt="first").headers["x-harness-conversation-id"]
    thread = svc.db.conv(cid)["native"]["id"]
    assert c.post(sid(cid) + "/stop").is_success
    h.qualified_version = "0.180.0"
    assert post(c, cid, prompt="second").is_success
    assert c.get(sid(cid)).json()["recovery_outcome"] == "reconstructed"
    conversation = svc.db.conv(cid)
    assert conversation["native"]["id"] != thread
    assert [m["content"] for m in conversation["history"] if m["role"] == "user"] == ["first", "second"]
