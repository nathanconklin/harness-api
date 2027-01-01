import asyncio

from harness_api.config import CODEX
from harness_api.services.observations import display, observation, observe_commands, result


def test_managed_workspace(env):
    client, svc, auth, _ = env
    c = client.post("/v1/conversations", json={}).json()
    path = f"/v1/harness/conversations/{c['id']}"
    assert client.get(path + "/snapshot", headers=auth[2]).status_code == 404
    assert client.get("/v1/harness/capabilities").json()["managed_actions"]["goal_preview"]
    snap = client.get(path + "/snapshot").json()
    headers = {"If-Match": str(snap["revision"]), "Idempotency-Key": "sync-history-once"}
    body = dict(replace=True, items=[dict(role="user", content="earlier")])
    policy = svc.cfg.key_policies["personal"]
    policy.scopes.discard("conversations:delete")
    assert client.put(path + "/context", json=body, headers=headers).status_code == 403
    policy.scopes.add("conversations:sync")
    updated = client.put(path + "/context", json=body, headers=headers)
    assert updated.status_code == 200, updated.text
    assert client.put(path + "/context", json=body, headers=headers).json() == updated.json()
    assert (
        client.put(
            path + "/context",
            json=body,
            headers={"If-Match": headers["If-Match"], "Idempotency-Key": "other"},
        ).status_code
        == 409
    )
    svc.cfg.goal_checks = [["pytest", "-q"]]
    rev = updated.json()["revision"]
    preview = client.post(
        path + "/goal-preview", json={"objective": "Tests"}, headers={"If-Match": str(rev)}
    ).json()
    assert preview["direct"] and preview["checks"] == [["pytest", "-q"]]
    data = dict(
        mode="goal",
        model=CODEX,
        input="Tests",
        goal_confirmation=preview["confirmation"],
        expected_conversation_version=rev,
        client_turn="turn1",
    )
    svc.cfg.goal_checks = [["other"]]
    assert client.post(path + "/runs", json=data).status_code == 409
    svc.cfg.goal_checks = preview["checks"]
    r = client.post(path + "/runs", json=data)
    assert r.status_code == 202, r.text
    snap = client.get(path + "/snapshot").json()
    assert snap["run"]["client_turn"] == "turn1"
    assert snap["cursor"] >= 1


def test_sanitized_observation(env):
    client, svc, _, _ = env
    assert display(["cat", "src/a.py"]) == ["cat", "src/a.py"]
    assert display(["cat", "secrets.py"]) == ["cat", "[withheld]"]
    assert display(["bash", "-c", "sensitive"]) is None
    c = client.post("/v1/conversations", json={}).json()
    policy = svc.cfg.key_policies["personal"]
    policy.scopes.add("commands:read")
    kid = svc.db.sql("select id from keys order by rowid").fetchone()[0]
    run = dict(
        id="run_demo",
        kid=kid,
        model=CODEX,
        mode="normal",
        status="completed",
        conversation_id=c["id"],
        created_at=1,
    )
    svc.db.put_run(run)

    @observe_commands
    async def fake(self, c, r):
        with observation(["pytest", "-q"], False) as obs:
            obs[0]()
            result(obs, 0, "sensitive diagnostic\n3 passed in 0.5s")

    asyncio.run(fake(svc, c, run))
    path = "/v1/harness/conversations/" + c["id"] + "/events?poll=true"
    response = client.get(path)
    assert "sensitive" not in response.text
    assert response.json()["data"][-1]["data"]["excerpt"] == "3 passed in 0.5s"
    policy.scopes.discard("commands:read")
    assert client.get(path).json()["data"][-1]["data"] == {}


def test_bounded_command_previews():
    from harness_api.services.command_display import evidence

    assert evidence(["python3", "-c", "import docx"])["preview"] == "import docx"
    assert evidence(
        ["python3", "-B", "-c", "import importlib.util\nprint(importlib.util.find_spec('docx'))"]
    )["preview"].endswith("('docx'))")
    assert evidence(["bash", "-lc", "which libreoffice && ls -la /workspace"])["preview"].startswith(
        "which"
    )
    partial = evidence(["python3", "-c", "from docx import Document; Document('private input')"])
    assert "from docx import Document" in partial["description"] and "private input" not in str(partial)
    for argv in (
        ["python3", "-c", "import docx; print('private input')"],
        ["sh", "-c", "ls -la; cat .env"],
        ["bash", "-c", "ls $(pwd)"],
        ["cat", "../secrets.py"],
        ["python3", "-c", "import docx\n" * 1000],
        ["ls", "sk-" + "x" * 18 + ".md"],
        ["which", "unlisted"],
    ):
        data = evidence(argv)
        assert data["redacted"] and not data.get("preview") and argv[-1] not in str(data)
    assert display(["file", "/workspace/docs/report.docx"]) == ["file", "/workspace/docs/report.docx"]
