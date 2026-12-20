"""Exercise live startup offline. Replace the provider and OS listeners, never use an account."""

import asyncio
import contextlib
import json
import os
import re
import signal
import ssl
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import yaml
from test_cli_adapter import Controller
from test_tls import connect

from harness_api import startup, startup_setup
from harness_api.adapters import Registry, hash_file
from harness_api.adapters.cli import CodexCLI
from harness_api.adapters.probe import startup_check
from harness_api.common import Clock, Fault
from harness_api.config import CODEX, Harness, Model
from harness_api.platforms import relay
from harness_api.storage import Store
from harness_api.terminal import render


@pytest.fixture
def live(tmp_path, deployment, monkeypatch):
    cfg, clock, headers = deployment
    monkeypatch.delenv("HARNESS_CA", raising=False)
    monkeypatch.delenv("HARNESS_LAUNCHER_PID", raising=False)
    monkeypatch.setenv("HARNESS_API_KEY", headers[0]["Authorization"].split()[1])
    cfg.runtime_root.mkdir()
    tls = startup_setup.local_certificate(tmp_path)
    cfg.server.certificate, cfg.server.private_key, cfg.server.dashboard_ca = map(Path, tls)
    profile = cfg.execution_profile
    monkeypatch.setattr(CodexCLI, "profiles", {profile})
    credential = tmp_path / "login"
    credential.mkdir(mode=0o700)
    login = credential / "auth.json"
    login.write_text("{}")
    login.chmod(0o600)
    # Use the interpreter only as an existing executable for the real pin checks.
    binary = Path(sys.executable)
    digest = hash_file(binary)
    cfg.isolation.launcher[profile] = str(binary)
    cfg.isolation.launcher_sha256[profile] = digest
    cfg.isolation.qualification = tmp_path / "report.json"
    cfg.isolation.qualification.write_text(
        json.dumps(
            {
                CODEX: dict(
                    transport="codex-cli",
                    profile=profile,
                    version="test",
                    credential_ref=str(credential),
                    executable_sha256=digest,
                    launcher_sha256=digest,
                    isolation_verified=True,
                    live_verified=True,
                    login_permitted=True,
                    features=["isolated_commands", "questions"],
                    models={"text": ["medium"]},
                )
            }
        )
    )
    cfg.harnesses["codex"] = Harness(
        enabled=True,
        qualified_version="test",
        credential_ref=str(credential),
        executable={profile: str(binary)},
        models={"text": Model(efforts=["medium"])},
        default_model="text",
        default_reasoning_effort="medium",
    )
    state = SimpleNamespace(
        cfg=cfg,
        channels=[],
        result="ok",
        events=[],
        credential=credential,
        key_path=tmp_path / "dashboard.key",
    )

    class CheckChannel(Controller):
        async def send(self, data):
            if data["op"] == "submit" and not self.driver.tools:
                marker = re.search(r"HARNESS_OK_[0-9a-f]{16}", data["text"])[0]
                self.reply = marker if state.result == "ok" else state.result
            await super().send(data)

        async def receive(self):
            while True:
                event = await super().receive()
                # The shared fake normally requests a progress tool. The startup turn has no tools.
                if event["event"] != "tool" or self.driver.tools:
                    return event
                if state.result == "hang":
                    await asyncio.Event().wait()
                await self.stop()

    original = CodexCLI.__init__

    def driver(self, *args):
        original(self, *args)
        self.channel = CheckChannel(self)
        state.channels.append(self.channel)

    monkeypatch.setattr(CodexCLI, "__init__", driver)
    return state


@pytest.mark.parametrize("result", ["ok", "incorrect", "", "hang"])
def test_one_disposable_confirmed_turn(live, result, monkeypatch):
    live.result = result
    registry = Registry(live.cfg)
    effective = dict(underlying_model="text", reasoning_effort="medium")
    if result == "hang":
        timeout = asyncio.timeout
        monkeypatch.setattr(asyncio, "timeout", lambda seconds: timeout(0.1 if seconds == 60 else seconds))
    error = TimeoutError if result == "hang" else Fault
    with contextlib.nullcontext() if result == "ok" else pytest.raises(error):
        asyncio.run(startup_check(registry, effective))
    (channel,) = live.channels
    assert len(channel.lines) == 1 and "harness_progress" not in channel.lines[0]
    assert channel.sent[0] == {"op": "configure", "tools": []}
    assert "text" in channel.argv and 'model_reasoning_effort="medium"' in channel.argv
    assert channel.process.returncode == 0 and not channel.driver.workspace.parent.exists()
    assert not list(live.cfg.runtime_root.iterdir())


def test_simulation_and_changed_qualification_never_prompt(live):
    with pytest.raises(Fault):
        asyncio.run(startup_check(Registry(live.cfg, simulation=True), {}))
    registry = Registry(live.cfg)
    live.cfg.isolation.qualification.write_text("{}")
    with pytest.raises(Fault):
        asyncio.run(startup_check(registry, {}))
    assert live.channels == []


@pytest.fixture
def session(live, monkeypatch):
    events = live.events
    live.ready = asyncio.Event()
    live.exit = "q"
    live.requests = []
    monkeypatch.setattr(startup, "credential_profile", lambda cfg: live.credential)
    monkeypatch.setattr(startup, "reserve", lambda server: contextlib.nullcontext("test socket"))

    @contextlib.asynccontextmanager
    async def owned(profile):
        assert profile == live.credential
        events.append("relay")
        try:
            yield SimpleNamespace(wait=asyncio.Event().wait)
        finally:
            assert live.app.state.runs.shutting_down
            events.append("reaped")

    monkeypatch.setattr(startup, "provider_relay", owned)
    create = startup.create_app

    def make_app(cfg):
        live.app = create(cfg)
        return live.app

    monkeypatch.setattr(startup, "create_app", make_app)

    client_context = ssl.create_default_context(cafile=live.cfg.server.dashboard_ca)

    async def bind(loop, factory, *, sock, ssl, backlog):
        assert sock == "test socket"
        assert live.channels[0].process.returncode == 0
        events.append("listening")
        connect(ssl, client_context)
        return SimpleNamespace(close=lambda: events.append("closed"), wait_closed=AsyncMock())

    monkeypatch.setattr(asyncio.BaseEventLoop, "create_server", bind)

    async def request(transport, req):
        assert req.url.host == "127.0.0.1" and req.headers["host"] == "localhost:9443"
        assert req.extensions["sni_hostname"] == "localhost"
        live.requests.append(req.url.path)
        asgi = httpx.ASGITransport(app=live.app)
        return await asgi.handle_async_request(req)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", request)

    def notice(status):
        assert status in ("ready", "attached") and live.app.state.startup_token is None
        events.append(status)
        live.ready.set()

    monkeypatch.setattr(startup, "notify", notice)

    class TestDashboard(startup.Dashboard):
        async def run_async(self):
            async def pilot(ui):
                await asyncio.wait_for(live.ready.wait(), 3)
                assert self.data is not None
                assert "X-Harness-Startup" not in self.api.headers
                if self.attached:
                    assert "q Detach" in render(self.data, 0, self.dashboard_url, attached=True).plain
                assert (await self.api.get("models")).status_code == 200
                if live.exit == "failure":
                    raise RuntimeError("terminal crashed")
                if live.exit == "hangup":
                    response = await self.api.post("responses", json={"input": "check the app"})
                    response.raise_for_status()
                    live.cid = response.headers["x-harness-conversation-id"]
                    signal.raise_signal(signal.SIGHUP)
                    return
                await ui.press(live.exit)

            return await super().run_async(headless=True, size=(120, 32), auto_pilot=pilot)

    monkeypatch.setattr(startup, "Dashboard", TestDashboard)
    return live


@pytest.mark.parametrize("key", ["q", "ctrl+c", "failure"])
def test_terminal_owns_server_and_immediate_restart(session, key):
    session.exit = key
    for _ in range(2):
        session.events.clear()
        session.requests.clear()
        session.ready = asyncio.Event()
        with (
            pytest.raises(RuntimeError, match="terminal crashed")
            if key == "failure"
            else contextlib.nullcontext()
        ):
            asyncio.run(startup.lifetime(session.cfg, session.key_path))
        assert session.events == ["relay", "listening", "ready", "closed", "reaped"]
        assert session.requests[:4] == [
            "/v1/models",
            "/v1/harness/capabilities",
            "/v1/harness/dashboard",
            "/dashboard",
        ]
        with contextlib.closing(Store(session.cfg, Clock(), supervisor=True)) as db:
            assert db.sql("SELECT count(*) FROM conversations").fetchone()[0] == 0
    assert len(session.channels) == 2


@pytest.mark.skipif(sys.platform != "linux", reason="WSL dashboard credential")
def test_attached_dashboard_reuses_ready_server_and_detaches(session, monkeypatch):
    marker = session.key_path.with_name("launcher.pid")

    class OwnerAndViewer(startup.Dashboard):
        async def run_async(self):
            if self.attached:
                return await super().run_async()
            self.ready()
            assert marker.read_text() == str(os.getpid())
            session.ready.clear()
            startup.atomic(session.key_path, os.environ["HARNESS_API_KEY"].encode())
            monkeypatch.delenv("HARNESS_API_KEY")
            session.key_path.chmod(0o644)
            with pytest.raises(Fault, match="0600"):
                await startup.attach(session.cfg, session.key_path)
            session.key_path.chmod(0o600)
            await startup.attach(session.cfg, session.key_path)
            assert marker.is_file()
            assert not session.app.state.runs.shutting_down
            assert (await self.api.get("models")).status_code == 200

    monkeypatch.setattr(startup, "Dashboard", OwnerAndViewer)
    asyncio.run(startup.lifetime(session.cfg, session.key_path))
    assert session.events == ["relay", "listening", "ready", "attached", "closed", "reaped"]
    assert not marker.exists()
    assert len(session.channels) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="WSL installation lock")
def test_launch_elects_one_owner_before_setup(tmp_path, monkeypatch):
    import fcntl

    path = tmp_path / "harness.yaml"
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    key = private / "dashboard.key"
    marker = private / "launcher.pid"
    marker.write_text("123")
    configure = Mock(return_value=("owner", key))
    supervise = AsyncMock()
    monkeypatch.setattr(startup, "configure", configure)
    monkeypatch.setattr(startup, "load_config", lambda path: "viewer")
    monkeypatch.setattr(startup, "supervise", supervise)
    monkeypatch.delenv("HARNESS_QUALIFY", raising=False)
    startup.launch(path)
    supervise.assert_awaited_once_with("owner", key)
    assert not marker.exists()
    fd = os.open(private, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setenv("HARNESS_QUALIFY", "1")
        with pytest.raises(Fault, match="before requalifying"):
            startup.launch(path)
        monkeypatch.delenv("HARNESS_QUALIFY")
        monkeypatch.setattr(startup.time, "sleep", lambda _: marker.write_text(str(os.getpid())))
        startup.launch(path)
        supervise.assert_awaited_with("viewer", key, owner_pid=os.getpid())
        marker.unlink()
        monkeypatch.setattr(startup.time, "sleep", lambda _: fcntl.flock(fd, fcntl.LOCK_UN))
        with pytest.raises(Fault, match="first launcher stopped"):
            startup.launch(path)
    finally:
        os.close(fd)
    configure.assert_called_once_with(path)
    assert supervise.await_count == 2


@pytest.mark.skipif(sys.platform != "linux", reason="WSL owner process monitoring")
def test_viewer_stops_when_owner_exits(monkeypatch):
    monkeypatch.delenv("HARNESS_LAUNCHER_PID", raising=False)
    stopped = asyncio.Event()
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"]) as owner:

        async def viewer(cfg, key):
            owner.terminate()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async def run():
            async with asyncio.timeout(3):
                await startup.supervise(None, None, owner_pid=owner.pid)

        monkeypatch.setattr(startup, "attach", viewer)
        try:
            asyncio.run(run())
        finally:
            owner.terminate()
    assert stopped.is_set()


def test_failed_check_never_listens(session):
    session.result = "wrong"
    with pytest.raises(Fault, match="did not confirm"):
        asyncio.run(startup.lifetime(session.cfg, session.key_path))
    assert session.events == ["relay", "reaped"]
    assert not session.requests
    Store(session.cfg, Clock(), supervisor=True).close()


@pytest.mark.skipif(sys.platform != "linux", reason="WSL terminal hangup")
def test_terminal_close_checkpoints_a_served_request(session):
    session.exit = "hangup"
    asyncio.run(startup.supervise(session.cfg, session.key_path))
    assert session.events == ["relay", "listening", "ready", "closed", "reaped"]
    assert len(session.channels) == 2
    assert all(c.process.returncode == 0 for c in session.channels)
    with contextlib.closing(Store(session.cfg, Clock(), supervisor=True)) as db:
        assert db.conv(session.cid)["shutdown"] == "service_shutdown"


def test_another_supervisor_blocks_before_prompt(session):
    with contextlib.closing(Store(session.cfg, Clock(), supervisor=True)):
        with pytest.raises(RuntimeError, match="Another supervisor"):
            asyncio.run(startup.lifetime(session.cfg, session.key_path))
    assert session.events == session.channels == []


def test_foreground_startup_gate(env):
    api, svc, headers, clock = env
    app = api.client._transport.app
    app.state.startup_token = "local-readiness"
    token = {"X-Harness-Startup": "local-readiness"}
    assert api.get("/v1/models").status_code == 503
    assert api.get("/dashboard").status_code == 503
    assert api.post("/v1/responses", headers=token, json={"input": "no"}).status_code == 503
    assert api.get("/v1/models", headers=token).status_code == 200
    assert api.get("/v1/models", headers={**token, "Authorization": "wrong"}).status_code == 401
    app.state.startup_token = None
    assert api.get("/dashboard").status_code == 200


def test_untrusted_certificate_fails_before_prompt(session):
    session.cfg.server.dashboard_ca = None
    with pytest.raises(ssl.SSLCertVerificationError):
        asyncio.run(startup.lifetime(session.cfg, session.key_path))
    assert not session.events and not session.channels


def test_bad_credentials_do_not_start_relay(session, monkeypatch):
    monkeypatch.setenv("HARNESS_API_KEY", "invalid")
    with pytest.raises(Fault, match="Invalid or missing API key"):
        asyncio.run(startup.lifetime(session.cfg, session.key_path))
    assert session.channels == session.events == []


@pytest.mark.skipif(sys.platform != "linux", reason="WSL signal handling")
@pytest.mark.parametrize("stop", ["SIGHUP", "SIGINT", "SIGTERM"])
def test_interrupt_in_flight_cleans_up(session, stop):
    session.result = "hang"

    async def run():
        owner = asyncio.create_task(startup.supervise(session.cfg, session.key_path))
        async with asyncio.timeout(5):
            while not session.channels or not session.channels[0].lines:
                if owner.done():
                    owner.result()
                await asyncio.sleep(0.01)
            signal.raise_signal(getattr(signal, stop))
            await owner

    asyncio.run(run())
    assert session.events == ["relay", "reaped"]
    assert session.channels[0].process.returncode == 0
    assert not list(session.cfg.runtime_root.iterdir())
    Store(session.cfg, Clock(), supervisor=True).close()


@pytest.mark.skipif(sys.platform != "linux", reason="WSL filesystem")
def test_private_setup_is_restartable_and_does_not_attest(live, tmp_path, monkeypatch):
    monkeypatch.setattr("harness_api.config.profile", lambda: "wsl2")
    monkeypatch.delenv("HARNESS_API_KEY")
    monkeypatch.setitem(sys.modules, "keyring", SimpleNamespace(get_password=lambda *args: None))
    monkeypatch.setattr(CodexCLI, "profiles", {"wsl2"})
    data = yaml.safe_load(Path("config/harness.example.yaml").read_text())
    base = tmp_path / "new"
    base.mkdir(mode=0o700)
    private = base / "private"
    data.update(
        runtime_root=str(base / "runtime"),
        data_root=str(base / "data"),
        verifier_secret=str(private / "verifier"),
    )
    path = base / "harness.yaml"
    path.write_text(yaml.safe_dump(data))
    report = json.loads(live.cfg.isolation.qualification.read_text())
    report[CODEX].update(profile="wsl2", live_verified=False)
    report_path = live.cfg.isolation.qualification
    report_path.write_text(json.dumps(report))
    answers = iter(["", str(report_path)])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    with pytest.raises(Fault, match="qualification"):
        startup_setup.configure(path)
    assert json.loads(report_path.read_text()) == report
    saved = (private / "localhost.key").read_bytes()
    report[CODEX]["live_verified"] = True
    report_path.write_text(json.dumps(report))
    answers = iter([str(report_path), sys.executable, sys.executable, "", "", ""])
    cfg, key_path = startup_setup.configure(path)
    assert Registry(cfg).available(CODEX)
    assert (private / "localhost.key").read_bytes() == saved
    assert cfg.server.access == "loopback"
    app = startup.create_app(cfg)

    async def enroll():
        async with app.router.lifespan_context(app):
            key, effective = startup_setup.dashboard_key(app.state.runs, key_path)
            assert effective == {"underlying_model": "text", "reasoning_effort": "medium"}
            assert key not in path.read_text() and key_path.read_text() == key
            assert startup_setup.dashboard_key(app.state.runs, key_path)[0] == key
            assert app.state.runs.db.sql("SELECT count(*) FROM keys").fetchone()[0] == 1

    asyncio.run(enroll())
    assert all(
        p.stat().st_mode & 0o077 == 0 for p in [path, key_path, cfg.verifier_secret, cfg.server.private_key]
    )
    assert startup_setup.configure(path)[0] == cfg


@pytest.mark.skipif(sys.platform != "linux", reason="WSL profile permissions")
def test_relay_reuse_and_login_checks(live, monkeypatch):
    assert relay.credential_profile(live.cfg) == live.credential
    login = live.credential / "auth.json"
    login.chmod(0o644)
    with pytest.raises(Fault, match="private WSL profile"):
        relay.credential_profile(live.cfg)
    login.unlink()
    with pytest.raises(Fault):
        relay.credential_profile(live.cfg)

    async def check():
        path = live.credential / "provider.sock"
        path.write_bytes(b"unrelated")
        with pytest.raises(Fault, match="provider.sock"):
            async with relay.provider_relay(live.credential):
                pytest.fail("unsafe socket")
        assert path.read_bytes() == b"unrelated"
        monkeypatch.setattr(relay, "running", AsyncMock(return_value=True))
        spawn = AsyncMock()
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        async with relay.provider_relay(live.credential) as process:
            assert process is None
        spawn.assert_not_awaited()
        assert path.read_bytes() == b"unrelated"

    asyncio.run(check())


@pytest.mark.skipif(sys.platform != "linux", reason="WSL relay")
def test_relay_owned_socket_and_process_cleanup(tmp_path, monkeypatch):
    async def check():
        path = tmp_path / "provider.sock"
        script = tmp_path / "share/harness-api/provider-proxy.py"
        script.parent.mkdir(parents=True)
        script.touch()
        monkeypatch.setattr(sys, "prefix", str(tmp_path))
        sock = Mock()
        sock.bind.side_effect = lambda address: Path(address).touch()
        monkeypatch.setattr(relay.socket, "socket", lambda *a: contextlib.nullcontext(sock))
        process = Mock(returncode=None, wait=AsyncMock())
        spawn = AsyncMock(return_value=process)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        with pytest.raises(RuntimeError):
            async with relay.provider_relay(tmp_path) as child:
                assert path.exists() and child is process
                raise RuntimeError("test failure")
        assert not path.exists()
        process.terminate.assert_called_once()
        process.wait.assert_awaited_once()
        assert spawn.await_args.kwargs["pass_fds"] == (sock.fileno(),)

    asyncio.run(check())


def test_power_shell_readiness_markers(tmp_path, monkeypatch):
    directory = tmp_path / "harness-12345678-1234-1234-1234-123456789abc.status"
    directory.mkdir()
    monkeypatch.setenv("HARNESS_START_NOTICE", str(directory))
    startup_setup.notify("setup")
    assert not (directory / "ready").exists()
    startup_setup.notify("ready")
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == {"setup": b"", "ready": b""}


@pytest.mark.skipif(sys.platform != "linux", reason="WSL installation")
def test_live_wizard_preserves_fixture_installation(tmp_path, monkeypatch):
    monkeypatch.setattr("harness_api.config.profile", lambda: "wsl2")
    base = tmp_path / "fixture"
    base.mkdir(mode=0o700)
    data = yaml.safe_load(Path("config/harness.example.yaml").read_text())
    data.update(
        runtime_root=str(base / "runtime"),
        data_root=str(base / "data"),
        verifier_secret=str(base / "private/verifier"),
    )
    path = base / "harness.yaml"
    original = yaml.safe_dump(data)
    path.write_text(original)
    with contextlib.closing(Store(startup_setup.load_config(path), Clock())) as db:
        db.sql("INSERT INTO instance VALUES('backend','fixture')")
    with pytest.raises(Fault, match="separate live installation"):
        startup_setup.configure(path)
    assert path.read_text() == original
    assert not list((base / "private").iterdir())


def public_config(live, tmp_path, revoked=False):
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from test_tls import issue

    from harness_api.config import Internet

    server_ca = issue(tmp_path, "server-ca")
    device_ca = issue(tmp_path, "device-ca")
    gateway = issue(tmp_path, "api.example.test", server_ca)
    gateway[3].chmod(0o600)
    device = issue(tmp_path, "enrolled", device_ca)
    crl = tmp_path / "client.crl"
    now = datetime.now(UTC)
    builder = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(device_ca[1].subject)
        .last_update(now - timedelta(minutes=1))
        .next_update(now + timedelta(minutes=5))
    )
    if revoked:
        builder = builder.add_revoked_certificate(
            x509.RevokedCertificateBuilder()
            .serial_number(device[1].serial_number)
            .revocation_date(now)
            .build()
        )
    crl.write_bytes(builder.sign(device_ca[0], hashes.SHA256()).public_bytes(serialization.Encoding.PEM))
    live.cfg.internet = Internet(
        enabled=True,
        hostname="api.example.test",
        certificate=gateway[2],
        private_key=gateway[3],
        client_ca=device_ca[2],
        client_crl=crl,
    )
    client = ssl.create_default_context(cafile=server_ca[2])
    client.load_cert_chain(*device[2:])
    path = live.cfg.isolation.qualification
    data = json.loads(path.read_bytes())
    data[CODEX]["internet_permitted"] = True
    path.write_text(json.dumps(data))
    return client, device[1].fingerprint(hashes.SHA256()).hex()


@pytest.mark.skipif(sys.platform != "linux", reason="WSL server certificate modes")
@pytest.mark.parametrize("revoked", [False, True])
def test_public_certificate_and_private_dashboard(live, tmp_path, revoked, monkeypatch):
    from harness_api.internet import public_server

    ctx, fingerprint = public_config(live, tmp_path, revoked)
    cfg = live.cfg
    app = startup.create_app(cfg)
    registry = Registry(cfg)
    external, gate = public_server(app, cfg, registry)
    if revoked:
        with pytest.raises(ssl.SSLError, match="revoked"):
            connect(external.config.ssl, ctx, hostname=cfg.internet.hostname)
        return
    connect(external.config.ssl, ctx, hostname=cfg.internet.hostname)

    async def run():
        async with app.router.lifespan_context(app):
            app.state.startup_token = None
            auth = app.state.runs.auth
            token = auth.issue("alice", "new", certificate=fingerprint)

            async def transport(scope, receive, send):
                scope["client_cert_sha256"] = fingerprint
                await gate(scope, receive, send)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=transport),
                base_url="https://api.example.test",
                headers={"authorization": "Bearer " + token},
            ) as api:
                assert (await api.get("/v1/models")).status_code == 200
                for path in [
                    "/dashboard",
                    "/dashboard/local/enroll",
                    "/v1/harness/dashboard",
                    "/v1/harness/dashboard/pair",
                    "/v1/harness/dashboard/history",
                ]:
                    assert (await api.get(path)).status_code == 404
                for name, value in [
                    ("host", "localhost"),
                    ("cookie", "session=bogus"),
                    ("X-Forwarded-For", "127.0.0.1"),
                ]:
                    assert (await api.get("/v1/models", headers={name: value})).status_code == 400
                assert (
                    await api.get(
                        "/v1/models", headers={"authorization": "Bearer " + auth.issue("alice", "private")}
                    )
                ).status_code == 401
                app.state.startup_token = "still starting"
                assert (await api.get("/v1/models")).status_code == 503
                app.state.startup_token = None
                cfg.internet.requests_per_minute = 1
                assert (await api.get("/v1/models")).status_code == 429
                cfg.internet.client_crl.touch()
                cfg.internet.client_crl.write_bytes(b"new trust")
                assert (await api.get("/v1/models")).status_code == 503

    asyncio.run(run())


def test_public_invalid_configuration_stops_before_prompt(session):
    session.cfg.internet.enabled = True
    with pytest.raises(Fault, match="separate private key"):
        asyncio.run(startup.lifetime(session.cfg, session.key_path))
    assert session.channels == [] and session.events == []


@pytest.mark.skipif(sys.platform != "linux", reason="WSL host")
def test_dashboard_owns_both_listeners(session, tmp_path, monkeypatch):
    client, _ = public_config(session, tmp_path)
    private = asyncio.BaseEventLoop.create_server

    async def bind(loop, factory, *, sock, ssl, backlog):
        if not ssl.verify_mode:
            return await private(loop, factory, sock=sock, ssl=ssl, backlog=backlog)
        connect(ssl, client, hostname=session.cfg.internet.hostname)
        session.events.append("public")
        return SimpleNamespace(
            close=lambda: session.events.append("public-closed"), wait_closed=AsyncMock()
        )

    monkeypatch.setattr(asyncio.BaseEventLoop, "create_server", bind)
    asyncio.run(startup.lifetime(session.cfg, session.key_path))
    assert session.events == ["relay", "listening", "public", "ready", "public-closed", "closed", "reaped"]
    assert len(session.channels) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="WSL host")
@pytest.mark.parametrize("accept", [False, True])
def test_guided_evidence_needs_review(live, tmp_path, monkeypatch, accept):
    from harness_api import qualification
    from harness_api.config import Settings

    monkeypatch.setattr("harness_api.config.profile", lambda: "wsl2")
    monkeypatch.setattr(CodexCLI, "profiles", {"wsl2"})
    base = tmp_path / "guided"
    folder = base / "private"
    folder.mkdir(parents=True, mode=0o700)
    pkg = tmp_path / "share/harness-api"
    pkg.mkdir(parents=True)
    (pkg / "codex-cli-linux.py").write_text("# test launcher")
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    data = live.cfg.model_dump(mode="json")
    data["execution_profile"] = "auto"
    data["isolation"]["qualification"] = None
    answers = iter(
        [
            str(Path(sys.executable).resolve()),
            str(live.credential),
            "yes",
            "text",
            "medium",
            "",
            "",
            "",
            "test",
            "approve" if accept else "cancel",
        ]
    )
    monkeypatch.setattr(
        qualification.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout="codex-cli 0.179.0", returncode=0),
    )

    @contextlib.asynccontextmanager
    async def relay(profile):
        yield None

    monkeypatch.setattr(qualification, "provider_relay", relay)
    monkeypatch.setattr(qualification, "isolation_test", AsyncMock())
    monkeypatch.setattr(
        "harness_api.services.parsing.isolated", AsyncMock(return_value={"test.csv.txt": b"first\tsecond"})
    )
    monkeypatch.setattr(qualification, "probe", AsyncMock(return_value={"native_resume": True}))
    monkeypatch.setattr(qualification, "interaction_test", AsyncMock())
    monkeypatch.setattr(qualification, "vision_test", AsyncMock(side_effect=TimeoutError()))
    with contextlib.nullcontext() if accept else pytest.raises(Fault, match="No qualification"):
        qualification.guided(base, data, lambda *a: next(answers))
    if accept:
        cfg = Settings.model_validate(data)
        report = Registry(cfg).reports[CODEX]
        assert report["live_verified"] and "image_input" not in report["features"]
        assert "client_tools" in report["features"] and not report["internet_permitted"]
        cfg.isolation.memory_mib += 1
        assert not Registry(cfg).available(CODEX)
    else:
        assert not list(folder.glob("qualification*.json"))
