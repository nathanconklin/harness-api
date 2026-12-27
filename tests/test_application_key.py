"""Test the private client credential using disposable installations only."""

import os
import sys

import pytest
from conftest import Headers, gateway
from test_local_dashboard import LAUNCHER, ORIGIN, ROOT, key_id, service

from harness_api import application_key, terminal
from harness_api.cli import parser, provision
from harness_api.common import Fault
from harness_api.config import CODEX, IMAGE
from harness_api.security import TOKEN, generate_key, init_secret
from harness_api.storage import Store, atomic

REVEAL = ROOT + "/client-key/reveal"


def install(svc):
    application_key.setup(svc.auth, "alice", None)
    return Headers(Authorization="Bearer " + application_key.reveal(svc.auth, "alice"))


def test_portable_credential_restart_and_independent_revocation(deployment, tmp_path):
    cfg, clock, _ = deployment
    path = cfg.project_root / ".env"
    with gateway(deployment) as (_, svc, _, _):
        headers = install(svc)
        token = application_key.reveal(svc.auth, "alice")
        assert TOKEN.fullmatch(token)
        assert path.stat().st_mode & 0o077 == 0 or os.name == "nt"
        assert token not in "".join(svc.db.db.iterdump())
    with gateway(deployment) as (api, svc, _, _):
        assert install(svc) == headers
        assert api.get("/v1/models", headers=headers).is_success
        with pytest.raises(Fault, match="another owner"):
            application_key.setup(svc.auth, "bob", None)
    cfg2 = cfg.model_copy(update={"data_root": tmp_path / "second", "verifier_secret": tmp_path / "seal"})
    init_secret(cfg2.verifier_secret)
    db = Store(cfg2, clock)
    db.sql("INSERT INTO owners VALUES('alice','Alice')")
    db.close()
    prompts = []
    with gateway((cfg2, clock, deployment[2])) as (api, svc, _, _):
        with pytest.raises(Fault, match="declined"):
            application_key.setup(svc.auth, "alice", lambda _: "no")
        assert api.get("/v1/models", headers=headers).status_code == 401
        application_key.setup(svc.auth, "alice", lambda prompt: prompts.append(prompt) or "yes")
        assert len(prompts) == 1 and token not in prompts[0] and token.split(".")[1] not in prompts[0]
        assert api.get("/v1/models", headers=headers).is_success
        old = application_key.binding(svc.db)
        provision(svc.db, parser().parse_args(["key", "revoke", "--key-id", old["id"]]))
        with pytest.raises(Fault, match="Invalid or missing"):
            application_key.setup(svc.auth, "alice", None, replace=True)
        assert api.get("/v1/models", headers=headers).status_code == 401
    with gateway(deployment) as (api, svc, _, _):
        assert api.get("/v1/models", headers=headers).is_success


def test_env_admin_rotation_and_recovery(env, monkeypatch, capsys):
    api, svc, _, _ = env
    path = svc.cfg.project_root / ".env"
    template = '\ufeffexport HARNESS_API_KEY = "" # managed\r\nOTHER=value\r\n'
    atomic(path, template.encode())
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def command(*args):
        provision(svc.db, parser().parse_args(["key", *args]))

    command("setup-env", "--owner", "alice")
    first = application_key.reveal(svc.auth, "alice")
    first_id = application_key.binding(svc.db)["id"]
    assert path.read_bytes() == template.replace('""', f'"{first}"').encode()
    with pytest.raises(Fault, match="rotate-env"):
        command("rotate", "--key-id", first_id, "--reveal-once")
    command("rotate-env")
    second = application_key.reveal(svc.auth, "alice")
    assert first != second and path.read_bytes() == template.replace('""', f'"{second}"').encode()
    assert api.get("/v1/models", headers=Headers(Authorization="Bearer " + first)).status_code == 401
    atomic(path, f"HARNESS_API_KEY={first}\n".encode())
    with pytest.raises(Fault, match="already used"):
        command("setup-env", "--owner", "alice")
    fresh = generate_key()
    atomic(path, f"HARNESS_API_KEY={fresh}\n".encode())
    with pytest.raises(Fault, match="Check the application key"):
        application_key.setup(svc.auth, "alice", None)
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    command("setup-env", "--owner", "alice")
    assert application_key.reveal(svc.auth, "alice") == fresh
    assert api.get("/v1/models", headers=Headers(Authorization="Bearer " + second)).status_code == 401
    path.unlink()
    with pytest.raises(Fault, match="Check the application key"):
        application_key.setup(svc.auth, "alice", None)
    command("rotate-env")
    command("list")
    output = capsys.readouterr().out
    assert all(t not in output for t in (first, second, fresh, application_key.reveal(svc.auth, "alice")))


@pytest.mark.parametrize(
    "content",
    [
        b"HARNESS_API_KEY=x\n",
        b"HARNESS_API_KEY=\nHARNESS_API_KEY=\n",
        b"HARNESS_API_KEY=${OTHER}\n",
        b"\xff",
        b"#" * 65537,
    ],
)
def test_invalid_env_intact(env, content):
    _, svc, _, _ = env
    path = svc.cfg.project_root / ".env"
    atomic(path, content)
    with pytest.raises(Fault):
        install(svc)
    assert not application_key.binding(svc.db)
    assert path.read_bytes() == content


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_env_permissions_and_links(env):
    _, svc, _, _ = env
    path = svc.cfg.project_root / ".env"
    other = path.with_name("other")
    atomic(other, b"")
    path.symlink_to(other)
    with pytest.raises(Fault, match="regular"):
        install(svc)
    path.unlink()
    path.hardlink_to(other)
    with pytest.raises(Fault, match="regular"):
        install(svc)
    other.unlink()
    path.chmod(0o644)
    with pytest.raises(Fault, match="0600"):
        install(svc)
    assert path.read_bytes() == b""


def test_failed_rotation_preserves_working_key(env, monkeypatch):
    api, svc, _, _ = env
    first = install(svc)

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(application_key, "atomic", fail)
    with pytest.raises(OSError):
        application_key.rotate(svc.auth)
    assert install(svc) == first
    assert api.get("/v1/models", headers=first).is_success


def test_only_authenticated_application_requests(env):
    api, svc, _, _ = env
    auth = install(svc)
    api.client.headers.pop("authorization")
    for method, path in [
        ("GET", "/v1/models"),
        ("POST", "/v1/chat/completions"),
        ("POST", "/v1/responses"),
        ("POST", "/v1/images/generations"),
        ("POST", "/v1/conversations"),
    ]:
        for headers in ({}, Headers(Authorization="Bearer " + generate_key())):
            assert api.request(method, path, headers=headers).status_code == 401
    for method, path in [
        ("GET", ROOT),
        ("POST", ROOT + "/pair"),
        ("POST", REVEAL),
        ("GET", "/v1/files"),
        ("POST", "/v1/harness/conversations/import"),
        ("POST", "/v1/harness/sessions/conv_1/start"),
        ("DELETE", "/v1/conversations/conv_1"),
        ("POST", "/v1/harness/runs/run_1/cancel"),
    ]:
        assert api.request(method, path, headers=auth).status_code == 403
    for path in ("/v1/models", "/v1/models/" + CODEX, "/v1/harness/capabilities"):
        assert api.get(path, headers=auth).is_success
    chat = dict(model=CODEX, messages=[{"role": "user", "content": "hello"}], stream=True)
    streamed = api.post("/v1/chat/completions", json=chat, headers=auth)
    assert "data: [DONE]" in streamed.text
    image = api.post("/v1/images/generations", json={"model": IMAGE, "prompt": "blue sky"}, headers=auth)
    assert image.json()["data"][0]["b64_json"]


def test_chatbot_fields_preserve_application_permissions_and_general_functions(env, monkeypatch):
    api, svc, _, _ = env
    monkeypatch.delenv("HARNESS_API_KEY", raising=False)
    app = install(svc)
    body = dict(model=CODEX, messages=[{"role": "user", "content": "hello"}])
    endpoint = "/v1/chat/completions"
    for extra, status in [
        (dict(tool_ids=["server:websearch"]), 403),
        (dict(features={"web_search": True}), 403),
        (dict(features={"web_search": "false"}), 400),
        (dict(features={"web_search": False, "unknown": True}), 400),
        (dict(tool_ids=["unknown"]), 400),
        (dict(params={"function_calling": "legacy"}), 400),
        (dict(tool_ids=["server:websearch"], features={"web_search": False}), 400),
    ]:
        assert api.post(endpoint, json=body | extra, headers=app).status_code == status
    # Enrolled non-chatbot devices and Responses retain their original wire contracts.
    assert api.post(endpoint, json=body | dict(tool_ids=[])).status_code == 400
    assert api.post("/v1/responses", json=dict(input="hello", tool_ids=[]), headers=app).status_code == 400
    assert not svc.router.registry.commands
    custom = dict(type="function", function=dict(name="lookup", parameters={"type": "object"}))
    result = api.post(
        endpoint,
        headers=app,
        json=dict(model=CODEX, messages=[{"role": "user", "content": "[tool] lookup"}], tools=[custom]),
    )
    assert result.json()["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "lookup"


def test_application_conversations_and_retries_remain_separate_after_rotation(env):
    api, svc, _, _ = env
    app = install(svc)
    idem = {"Idempotency-Key": "same-client-request"}
    data = {"input": "test"}
    personal = api.post("/v1/responses", json=data, headers=idem)
    private = personal.headers["x-harness-conversation-id"]
    oid = personal.json()["id"]
    for path in (
        "/v1/responses/" + oid,
        "/v1/conversations/" + private,
        "/v1/conversations/" + private + "/items",
    ):
        assert api.get(path, headers=app).status_code == 404
    for more, headers in [
        ({"previous_response_id": oid}, {}),
        ({"conversation": private}, {}),
        ({"harness": {"conversation_id": private}}, {}),
        ({}, {"X-Harness-Conversation-Id": private}),
    ]:
        assert (
            api.post("/v1/responses", json={**data, **more}, headers={**app, **headers}).status_code == 404
        )
    body = {"metadata": {"application": True}}
    personal_id = api.post("/v1/conversations", json=body).json()["id"]
    assert api.get("/v1/conversations/" + personal_id, headers=app).status_code == 404
    created = api.post("/v1/conversations", json=body, headers=app).json()["id"]
    result = api.post("/v1/responses", json=data, headers={**app, **idem})
    cid = result.headers["x-harness-conversation-id"]
    assert private != cid
    assert {cid, private} <= {r["id"] for r in api.get(ROOT).json()["data"]}
    application_key.rotate(svc.auth)
    assert api.get("/v1/models", headers=app).status_code == 401
    new = install(svc)
    assert {r["id"] for r in api.get("/v1/harness/conversations", headers=new).json()["data"]} == {
        cid,
        created,
    }
    assert api.get("/v1/conversations/" + cid + "/items", headers=new).json()["data"]
    assert api.post("/v1/responses", json=data, headers={**new, **idem}).json() == result.json()
    assert api.post("/v1/responses", json=data, headers=idem).json() == personal.json()
    follow = {**data, "previous_response_id": result.json()["id"]}
    assert api.post("/v1/responses", json=follow, headers=new).headers["x-harness-conversation-id"] == cid


def test_unbound_tool_response_respects_application_boundary(env):
    api, svc, _, _ = env
    app = install(svc)
    query = {
        "input": "[tool]",
        "tools": [{"type": "function", "name": "search", "parameters": {"type": "object"}}],
    }
    for headers, expected in [({}, 404), (app, 200)]:
        result = api.post("/v1/responses", json=query, headers=headers).json()
        output = {
            "type": "function_call_output",
            "call_id": result["output"][0]["call_id"],
            "output": "result",
        }
        response = api.post("/v1/responses", json={"input": [output]}, headers=app)
        assert response.status_code == expected
        if expected == 200:
            assert "Received client tool result" in response.text


def test_reveal_only_from_launcher_terminal_and_local_browser(deployment):
    with service(deployment, None) as (api, svc, h, _):
        app = install(svc)
        token = application_key.reveal(svc.auth, "alice")
        assert api.post(REVEAL, headers=h[0]).status_code == 403
        api.client._transport.app.state.pairing.enable_launcher(key_id(deployment))
        session = api.get("/dashboard/session", headers=LAUNCHER).json()
        write = {**LAUNCHER, "Origin": ORIGIN, "X-CSRF-Token": session["csrf"]}
        for path in (
            "/dashboard",
            "/dashboard/dashboard.js",
            "/dashboard/session",
            ROOT,
            ROOT + "/history",
        ):
            assert (
                token
                not in api.get(
                    path, headers=LAUNCHER if path not in ("/dashboard", "/dashboard/dashboard.js") else {}
                ).text
            )
        for headers in (h[0], write):
            result = api.post(REVEAL, headers=headers, json={})
            assert result.json() == {"api_key": token}
            assert "no-store" in result.headers["cache-control"]
        assert token not in "".join(svc.db.db.iterdump())
        assert api.post(REVEAL).status_code == 401
        for headers in (
            h[1],
            h[2],
            app,
            LAUNCHER,
            {**LAUNCHER, "Origin": ORIGIN},
            {**write, "X-CSRF-Token": "wrong"},
            {**write, "Cookie": "test=1"},
            {**write, "Forwarded": "for=127.0.0.1"},
            {**write, "Origin": "https://other.example"},
            {**h[0], "X-Forwarded-For": "127.0.0.1"},
        ):
            assert api.post(REVEAL, headers=headers).status_code == 403
        api.client._transport.client = ("192.168.0.9", 1234)
        for headers in (h[0], write):
            assert api.post(REVEAL, headers=headers).status_code == 403
        api.client._transport.client = ("127.0.0.1", 1234)
        path = svc.cfg.project_root / ".env"
        original = path.read_bytes()
        atomic(path, f"HARNESS_API_KEY={generate_key()}\n".encode())
        assert api.post(REVEAL, headers=h[0]).status_code == 409
        atomic(path, original)
        row = application_key.binding(svc.db)
        svc.db.sql("UPDATE keys SET revoked=? WHERE id=?", svc.db.clock.now(), row["id"])
        assert api.post(REVEAL, headers=write).status_code == 409


def test_paired_browser_cannot_reveal_even_with_local_socket(deployment):
    with service(deployment, None) as (api, svc, h, _):
        install(svc)
        api.client._transport.app.state.pairing.enable_launcher(key_id(deployment))
        code = api.post(ROOT + "/pair", headers=h[0]).json()["code"]
        assert api.post("/dashboard/login", headers={"Origin": ORIGIN}, json={"code": code}).is_success
        session = api.get("/dashboard/session").json()
        assert session["mode"] == "paired"
        headers = {"Origin": ORIGIN, "X-CSRF-Token": session["csrf"]}
        assert api.post(REVEAL, headers=headers).status_code == 403
        assert api.post(REVEAL, headers={**headers, **LAUNCHER}).status_code == 403


def test_terminal_reveal_and_timeout(deployment, monkeypatch):
    with gateway(deployment) as (api, svc, _, _):
        install(svc)
        token = application_key.reveal(svc.auth, "alice")
        api.client._transport.app.state.pairing.enable_launcher(key_id(deployment))
        api.client.base_url = ORIGIN + "/v1/"
        monkeypatch.setattr(terminal, "REVEAL_SECONDS", 0.5)

        async def check():
            app = terminal.Dashboard(
                api.client, dashboard_url=ORIGIN + "/dashboard", attached=True, show_pairing=False
            )
            async with app.run_test(size=(80, 32)) as pilot:
                await pilot.pause(0.1)
                assert token not in app.board.render().plain
                await pilot.press("k")
                assert token in app.board.render().plain.splitlines()
                await pilot.press("k")
                assert token not in app.board.render().plain
                await pilot.press("k")
                assert token in app.board.render().plain
                await pilot.pause(0.6)
                assert token not in app.board.render().plain and app.revealed_key is None
            standalone = terminal.Dashboard(api.client, show_pairing=False)
            async with standalone.run_test() as pilot:
                await pilot.pause(0.1)
                await pilot.press("k")
                assert "API Key" not in standalone.board.render().plain and standalone.revealed_key is None

        api.runner.run(check())
