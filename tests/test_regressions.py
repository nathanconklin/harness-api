import json
import os
from pathlib import Path

import pytest

from harness_api.common import Fault
from harness_api.config import Settings
from harness_api.services.references import describe, read_approved


def test_retry_after_question_and_previous_response(env):
    api, svc, _, clock = env
    initial = api.post("/v1/responses", json={"input": "[ask]"})
    key = {"Idempotency-Key": "same-answer"}
    data = {"previous_response_id": initial.json()["id"], "input": "SQLite"}
    result = api.post("/v1/responses", json=data, headers=key)
    assert result.status_code == 200
    clock.value += 20
    assert api.post("/v1/responses", json=data, headers=key).json() == result.json()
    assert api.post("/v1/responses", json=data).status_code == 409
    assert (
        api.get("/v1/harness/sessions/" + result.headers["x-harness-conversation-id"]).json()[
            "idle_remaining_seconds"
        ]
        == 1780
    )
    assert len(svc.router.registry.commands) == 2


def test_response_function_call(env):
    api, svc, _, _ = env
    payload = {
        "input": "[tool]",
        "tools": [{"type": "function", "name": "search", "parameters": {"type": "object"}}],
        "stream": True,
    }
    response = api.post("/v1/responses", json=payload)
    frames = [json.loads(x[6:]) for x in response.text.splitlines() if x.startswith("data: ")]
    assert frames[-1]["type"] == "response.completed"
    assert any(x["type"] == "response.function_call_arguments.done" for x in frames)
    result = frames[-1]["response"]
    assert result == api.get("/v1/responses/" + result["id"]).json()
    output = {
        "type": "function_call_output",
        "call_id": result["output"][0]["call_id"],
        "output": "fixture data",
    }
    body = {"previous_response_id": result["id"], "input": [output]}
    assert api.post("/v1/responses", json=dict(body, reasoning={"effort": "low"})).status_code == 409
    continued = api.post("/v1/responses", json=body)
    assert continued.json()["output"][0]["content"][0]["text"] == "Received client tool result."
    assert len(svc.router.registry.commands) == 2


def test_tampered_client_call(env):
    api, svc, _, _ = env
    payload = {
        "messages": [{"role": "user", "content": "[tool]"}],
        "tools": [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}],
    }
    response = api.post("/v1/chat/completions", json=payload)
    message = response.json()["choices"][0]["message"]
    call = message["tool_calls"][0]
    call["function"]["name"] = "different"
    payload["messages"] += [message, {"role": "tool", "tool_call_id": call["id"], "content": "untrusted"}]
    assert api.post("/v1/chat/completions", json=payload).status_code == 409
    assert len(svc.router.registry.commands) == 1


def test_reference_identity(env, tmp_path):
    _, svc, _, _ = env
    asset = tmp_path / "reference.txt"
    asset.write_text("ok")
    svc.cfg.isolation.approved_read_mounts = {"doc": asset}
    op = describe(svc.cfg, "doc")
    assert read_approved(svc.cfg, op) == "ok"
    asset.write_text("changed")
    with pytest.raises(Fault, match="changed"):
        read_approved(svc.cfg, op)
    with pytest.raises(Fault):
        describe(svc.cfg, "../doc")
    svc.cfg.isolation.approved_read_mounts["doc"] = svc.cfg.verifier_secret
    with pytest.raises(Fault):
        describe(svc.cfg, "doc")


@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX paths")
def test_runtime_storage_preflight(monkeypatch):
    monkeypatch.setattr("harness_api.config.profile", lambda: "wsl2")
    with pytest.raises(ValueError, match="Linux storage"):
        Settings(data_root=Path("/mnt/c/unsafe"))


def test_existing_authorization_requires_verifier(env):
    _, svc, auth, _ = env
    who = svc.auth.verify([auth[0]["Authorization"]], "test")
    svc.cfg.verifier_secret.unlink()
    with pytest.raises(Fault) as exc:
        svc.auth.current(who.kid)
    assert exc.value.status == 503


@pytest.mark.parametrize(("model", "turns"), [("codex", 1), ("claude", 3), ("antigravity", 3)])
def test_overrides_and_reversion(env, model, turns):
    api, svc, _, _ = env
    body = {"model": "harness-api-" + model, "input": "one"}
    a = api.post("/v1/responses", json=body)
    body["conversation"] = a.headers["x-harness-conversation-id"]
    b = api.post(
        "/v1/responses",
        json={**body, "reasoning": {"effort": "high"}},
        headers={"X-Harness-Underlying-Model": "mock-" + model + "-alt"},
    )
    c = api.post("/v1/responses", json=body)
    assert a.status_code == b.status_code == c.status_code == 200
    assert svc.router.registry.starts == turns
    assert svc.router.registry.commands[0][1] == svc.router.registry.commands[2][1]
    if model == "codex":
        assert (
            api.post(
                "/v1/responses", json={**body, "reasoning": {"effort": "provider_default"}}
            ).status_code
            == 200
        )
        assert svc.router.registry.starts == 2


def test_every_route_authenticates_before_request_parsing(env):
    api, svc, _, _ = env
    svc.cfg.limits.failures_per_minute = 1000
    from harness_api.api import inference, resources

    seen = set()
    for route in [*inference.router.routes, *resources.router.routes]:
        import re

        path = "/v1" + re.sub(r"{[^}]+}", "unknown", route.path)
        for method in route.methods:
            seen.add((method, path))
            for header in ["", "Bearer bad"]:
                response = api.request(method, path, headers={"Authorization": header}, content=b"invalid")
                assert response.status_code == 401, (method, path)
    assert len(seen) >= 30
    assert svc.router.registry.starts == 0
    assert not svc.db.sql("SELECT 1 FROM conversations").fetchall()


def test_wsl_mount_aliases():
    from harness_api.platforms.wsl import filesystem

    table = r"""5 1 8:0 / / rw - ext4 /dev/sdd rw
6 5 0:5 / /src rw - 9p C: rw
7 6 8:1 / /src/native\040data rw - ext4 /dev/sde rw"""
    assert filesystem(Path("/src/harness-api/data"), table) == "9p"
    assert filesystem(Path("/src/native data/project"), table) == "ext4"
    assert filesystem(Path("/home/user"), table) == "ext4"


def test_live_qualification_invalidated_on_change(env, tmp_path):
    from harness_api.adapters import Registry, hash_file
    from harness_api.config import CODEX

    _, svc, _, _ = env
    cfg = svc.cfg
    # Only check the registry. No test binary is executed.
    program = tmp_path / "fixture.exe"
    launcher = tmp_path / "launcher.exe"
    for path in (program, launcher):
        path.write_bytes(b"fixture")
        path.chmod(0o700)
    cfg.execution_profile = "wsl2"
    profile = cfg.execution_profile
    h = cfg.harnesses["codex"]
    h.executable = {profile: str(program)}
    h.credential_ref = "fixture"
    h.qualified_version = "fixture"
    cfg.isolation.launcher = {profile: str(launcher)}
    cfg.isolation.launcher_sha256 = {profile: hash_file(launcher)}
    cfg.isolation.qualification = tmp_path / "report.json"
    record = dict(
        transport="codex-cli",
        profile=profile,
        version="fixture",
        executable_sha256=hash_file(program),
        launcher_sha256=hash_file(launcher),
        credential_ref="fixture",
        login_permitted=True,
        isolation_verified=True,
        live_verified=True,
        features=[],
        models={name: model.efforts for name, model in h.models.items()},
    )
    for invalid in (
        dict(transport="app-server"),
        dict(live_verified=False),
        dict(features=["turn_settings"]),
    ):
        cfg.isolation.qualification.write_text(json.dumps({CODEX: record | invalid}))
        assert not Registry(cfg).available(CODEX)
    cfg.isolation.qualification.write_text(json.dumps({CODEX: record}))
    registry = Registry(cfg)
    assert list(registry.reports) == [CODEX]
    assert registry.available(CODEX)
    program.write_bytes(b"different")
    assert not registry.available(CODEX)
    assert not Registry(cfg).available(CODEX)


def test_rotation_keeps_owner(env, monkeypatch):
    import io
    import sys

    from harness_api.cli import parser, provision

    api, svc, headers, _ = env
    cid = api.post("/v1/conversations", json={}).json()["id"]
    who = svc.auth.verify([headers[0]["Authorization"]], "test")
    args = parser().parse_args(["key", "rotate", "--key-id", who.kid, "--reveal-once"])
    terminal = io.StringIO()
    terminal.isatty = lambda: True
    with monkeypatch.context() as local:
        local.setattr(sys, "stdout", terminal)
        provision(svc.db, args)
    new_headers = {"Authorization": "Bearer " + terminal.getvalue().strip()}
    assert api.get("/v1/conversations/" + cid).status_code == 401
    assert api.get("/v1/conversations/" + cid, headers=new_headers).status_code == 200
    assert api.get("/v1/conversations/" + cid, headers=headers[2]).status_code == 404


def test_cross_device_image_recovery(deployment):
    import asyncio
    import base64
    import struct

    from conftest import gateway

    with gateway(deployment) as (api, svc, _, clock):
        payload = {"model": "harness-api-codex", "prompt": "fixture", "size": "1024x1024"}
        result = api.post("/v1/images/generations", json=payload, headers={"Idempotency-Key": "image"})
        cid = result.headers["x-harness-conversation-id"]
        pixels = base64.b64decode(result.json()["data"][0]["b64_json"], validate=True)
        assert struct.unpack(">II", pixels[16:24]) == (1024, 1024)
        clock.value += 1800
        api.runner.run(svc.sessions.expire(cid, svc.sessions.epoch[cid]))
        assert cid not in svc.sessions.live
        api.runner.run(asyncio.sleep(0))
    with gateway(deployment) as (api, svc, auth, _):
        other = {**auth[1], "Idempotency-Key": "image"}
        assert api.post("/v1/images/generations", json=payload, headers=other).content == result.content
        assert not svc.router.registry.starts
        row = api.get(f"/v1/harness/conversations/{cid}/files", headers=auth[1]).json()["data"][0]
        content = "/v1/files/" + row["id"] + "/content"
        assert api.get(content, headers=auth[1]).content == pixels
        assert api.get(content, headers=auth[2]).status_code == 404


def test_session_shutdown_race(env):
    import asyncio

    api, svc, _, clock = env
    first = api.post("/v1/responses", json={"input": "first"})
    cid = first.headers["x-harness-conversation-id"]
    original = svc.sessions.live[cid]
    clock.value += 1800
    closing, release = asyncio.Event(), asyncio.Event()
    close = original.driver.close

    async def delayed_close():
        closing.set()
        await release.wait()
        await close()

    original.driver.close = delayed_close

    async def exercise():
        expiry = asyncio.create_task(svc.sessions.expire(cid, svc.sessions.epoch[cid]))
        await closing.wait()
        queue = []
        for name in ("second", "third"):
            queue.append(
                asyncio.create_task(
                    api.client.post("/v1/responses", json={"conversation": cid, "input": name})
                )
            )
        await asyncio.sleep(0.01)
        assert len(svc.router.registry.commands) == 1
        release.set()
        await expiry
        responses = await asyncio.gather(*queue)
        assert all(r.status_code == 200 for r in responses)

    api.runner.run(asyncio.wait_for(exercise(), 2))
    assert svc.router.registry.starts == 2
    assert len(svc.router.registry.commands) == 3
    assert svc.sessions.live[cid].sid != original.sid
    assert [m["content"] for m in svc.db.conv(cid)["history"] if m["role"] == "user"] == [
        "first",
        "second",
        "third",
    ]


def test_recovery_requires_unchanged_review(env):
    import asyncio

    api, svc, auth, _ = env
    cid = api.post("/v1/conversations", json={}).json()["id"]
    path = f"/v1/harness/conversations/{cid}/runs"
    first = api.post(path, json={"input": "[hold]"})
    rid = first.json()["id"]
    api.runner.run(asyncio.sleep(0.01))
    asset = svc.db.workspace(cid) / "part.txt"
    asset.write_text("first")
    url = f"/v1/harness/runs/{rid}"
    assert api.post(url + "/pause").json()["status"] == "paused"
    assert api.get(url + "/recovery", headers=auth[2]).status_code == 404
    review = api.get(url + "/recovery").json()
    assert review["changes"][0]["path"] == "part.txt"
    data = {"side_effects_reconciled": True, "workspace_digest": review["workspace_digest"]}
    asset.write_text("second")
    assert api.post(url + "/resume", json=data).status_code == 409
    data["workspace_digest"] = api.get(url + "/recovery").json()["workspace_digest"]
    svc.router.registry.hold.set()
    assert api.post(url + "/resume", json=data, headers=auth[1]).status_code == 200
    api.runner.run(asyncio.sleep(0.02))
    assert svc.db.run(rid)["status"] == "completed"
    files = api.get(f"/v1/harness/conversations/{cid}/files").json()
    assert files["data"][0]["path"] == "part.txt"
