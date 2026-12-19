import asyncio
import secrets

import pytest
from conftest import gateway

from harness_api.backup import backup
from harness_api.common import Fault
from harness_api.config import CODEX, Policy
from harness_api.services.broker import resolve_source
from harness_api.storage import Store


def test_backup(deployment, tmp_path):
    cfg, clock, headers = deployment
    with gateway(deployment) as (client, svc, _, _):
        cid = client.post("/v1/responses", json={"input": "[ask]"}).headers["x-harness-conversation-id"]
    key = tmp_path / "backup-key"
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    archive = tmp_path / "backup.enc"
    backup(cfg, archive, key)
    assert cid.encode() not in archive.read_bytes()
    restored = cfg.model_copy(update={"data_root": tmp_path / "restored"})
    backup(restored, archive, key, restore=True)
    db = Store(restored, clock)
    try:
        assert db.pending(cid)[0]["status"] == "awaiting_input"
        assert db.workspace(cid).is_dir()
        assert not db.sql("SELECT * FROM keys WHERE revoked IS NULL").fetchall()
    finally:
        db.close()


def test_malformed_and_unauthorized(env):
    c, svc, auth, t = env
    svc.cfg.key_policies["restricted"] = Policy(
        scopes={"runs:execute", "models:read", "conversations:write"}, allowed_routes={CODEX}
    )
    headers = {"Authorization": "Bearer " + svc.auth.issue("alice", "client", "restricted")}
    for body in (
        {"input": "Hi", "harness": {"underlying_model": "mock-codex-alt"}},
        {"input": "Hi", "reasoning": {"effort": "high"}},
    ):
        assert c.post("/v1/responses", json=body, headers=headers).status_code == 403
    expired = svc.auth.issue("alice", "expired", expires=t.now() - 1)
    for value in ["", "Basic test", "Bearer broken", "Bearer " + expired]:
        assert (
            c.post("/v1/responses", headers={"Authorization": value}, json={"input": "Hi"}).status_code
            == 401
        )
    assert svc.router.registry.starts == 0 and not c.get("/v1/harness/conversations").json()["data"]


def test_unexpected_change_stops_recovery(env):
    c, svc, auth, t = env
    cid = c.post("/v1/responses", json={"input": "one"}).headers["x-harness-conversation-id"]
    (svc.db.workspace(cid) / "unexpected").write_text("uncertain")
    assert c.post("/v1/responses", json={"input": "two", "conversation": cid}).status_code == 409
    assert len(svc.router.registry.commands) == 1
    assert svc.db.conv(cid)["recovery"] == "blocked"


def test_pinned_download_policy():
    data = {"github": {"project/sample": {"revision": "a" * 40, "sha256": "b" * 64}}}
    url, sha = resolve_source("github", data, "project/sample")
    assert url == "https://codeload.github.com/project/sample/tar.gz/" + "a" * 40
    for dangerous in ["../secret", "https://a", "project/sample@master", "file:///etc/passwd"]:
        with pytest.raises(Fault):
            resolve_source("github", data, dangerous)


def test_live_unavailable_does_not_fallback(deployment):
    import httpx

    from harness_api.app import create_app

    cfg, clock, auth = deployment
    app = create_app(cfg, clock=clock, testing=True)

    async def exercise():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://localhost", headers=auth[0]
            ) as client,
        ):
            assert (await client.get("/v1/models")).json()["data"] == []
            assert (await client.post("/v1/responses", json={"input": "test"})).status_code == 503
            assert not (await client.get("/v1/harness/conversations")).json()["data"]

    asyncio.run(exercise())
