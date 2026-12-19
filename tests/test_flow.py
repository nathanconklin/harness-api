import base64
import io
import zipfile

from harness_api.config import CODEX, IMAGE


def test_auth(env):
    client, svc, auth, clock = env
    for path in [
        "models",
        "files",
        "harness/sessions",
        "conversations/bad",
        "harness/conversations/no/events",
        "no",
    ]:
        assert client.get("/v1/" + path, headers={"authorization": ""}).status_code == 401
    assert svc.db.sql("SELECT count(*) FROM conversations").fetchone()[0] == 0
    assert svc.router.registry.starts == 0
    assert len(client.get("/v1/models").json()["data"]) == 4
    assert client.get("/v1/models/harness-api/agy").json()["id"] == "harness-api-antigravity"


def test_turn(env):
    client, svc, auth, clock = env
    payload = {"model": CODEX, "messages": [{"role": "user", "content": "Hello"}]}
    first = client.post("/v1/chat/completions", json=payload)
    assert first.status_code == 200, first.text
    cid = first.headers["x-harness-conversation-id"]
    assert first.json()["choices"][0]["message"]["content"] == "Mock response: Hello"
    assert client.get("/v1/conversations/" + cid, headers=auth[2]).status_code == 404
    other = client.post("/v1/responses", json={"conversation": cid, "input": "another"}, headers=auth[1])
    assert other.status_code == 200, other.text
    assert svc.router.registry.starts == 1
    assert (
        client.get(f"/v1/conversations/{cid}/items")
        .json()["data"][0]["content"][0]["text"]
        .endswith("another")
    )


def test_goal(env):
    client, svc, auth, clock = env
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        z.writestr("project/main.py", "print(42)")
    file = client.post(
        "/v1/files", files={"file": ("project.zip", raw.getvalue())}, data={"purpose": "user_data"}
    )
    assert file.status_code == 200, file.text
    plan = client.post(
        "/v1/responses",
        json={
            "input": "/plan Prepare",
            "harness": {"attachments": [{"file_id": file.json()["id"], "extract": True}]},
        },
    )
    assert plan.status_code == 200, plan.text
    cid = plan.headers["x-harness-conversation-id"]
    base = f"/v1/harness/conversations/{cid}"
    assert (svc.db.workspace(cid) / "uploads/project/main.py").is_file()
    i = client.get(base + "/interactions").json()["data"][0]
    session = f"/v1/harness/sessions/{cid}"
    assert client.post(session + "/stop").status_code == 200
    answer = client.post("/v1/responses", json={"conversation": cid, "input": "SQLite"}, headers=auth[1])
    assert answer.status_code == 200, answer.text
    assert (
        client.post(
            "/v1/harness/interactions/" + i["id"] + "/answer", json={"answers": {"choice": "no"}}
        ).status_code
        == 409
    )
    p = svc.db.conv(cid)["plans"][-1]
    denied = client.post("/v1/responses", json={"conversation": cid, "input": "/goal"})
    assert denied.status_code == 409
    goal = client.post("/v1/responses", json={"conversation": cid, "input": "/goal " + p["id"] + "@1"})
    assert goal.status_code == 200, goal.text
    rows = client.get(base + "/files").json()["data"]
    result = next(row for row in rows if row["filename"] == "result.txt")
    url = "/v1/files/" + result["id"] + "/content"
    assert client.get(url).content.startswith(b"Deterministic")
    assert client.get(url, headers=auth[2]).status_code == 404


def test_images(env):
    client, svc, auth, clock = env
    data = {"model": IMAGE, "prompt": "an autumn tree", "n": 1, "size": "1024x1024", "output_format": "png"}

    def image(key, payload=data):
        return client.post("/v1/images/generations", json=payload, headers={"Idempotency-Key": key})

    a = image("a")
    assert a.status_code == 200, a.text
    b = image("a")
    assert a.content == b.content
    assert a.headers["x-harness-conversation-id"] == b.headers["x-harness-conversation-id"]
    assert image("b").headers["x-harness-conversation-id"] != a.headers["x-harness-conversation-id"]
    assert image("a", dict(data, prompt="changed")).status_code == 409
    assert image("c", dict(data, n=2)).status_code == 400
    assert base64.b64decode(a.json()["data"][0]["b64_json"]).startswith(b"\x89PNG")
