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

from harness_api import application_key, startup, startup_setup
from harness_api.adapters import Registry, hash_file
from harness_api.adapters.cli import CodexCLI
from harness_api.adapters.diagnostics import FAILURE_FILE, verification
from harness_api.adapters.probe import startup_check
from harness_api.common import Clock, Fault
from harness_api.config import CODEX, IMAGE, Harness, Model
from harness_api.platforms import relay
from harness_api.security import generate_key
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
            if data["op"] == "submit" and self.driver.route != IMAGE and not self.driver.tools:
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
    with contextlib.nullcontext() if result == "ok" else pytest.raises(Fault) as error:
        asyncio.run(startup_check(registry, effective))
    if result == "hang":
        assert error.value.code == "codex_reply_timeout"
        assert "60s" in error.value.message
    (channel,) = live.channels
    assert len(channel.lines) == 1 and "harness_progress" not in channel.lines[0]
    assert channel.sent[0] == {"op": "configure", "tools": []}
    assert not any("direct_only_tool_namespaces" in arg for arg in channel.argv)
    assert "text" in channel.argv and 'model_reasoning_effort="medium"' in channel.argv
    assert channel.process.returncode == 0 and not channel.driver.workspace.parent.exists()
    assert not list(live.cfg.runtime_root.iterdir())


@pytest.mark.parametrize("stalled", ["PtyReady", "SessionStart", "UserPromptSubmit"])
def test_startup_identifies_missing_editor_or_hook(live, stalled, monkeypatch, capsys):
    receive = Controller.receive

    async def stall(self):
        event = await receive(self)
        if event["event"] == stalled:
            await asyncio.Event().wait()
        return event

    monkeypatch.setattr(Controller, "receive", stall)
    timeout = asyncio.timeout
    monkeypatch.setattr(
        asyncio, "timeout", lambda seconds: timeout(0.15 if seconds == live.cfg.limits.startup else seconds)
    )
    with pytest.raises(Fault) as error:
        asyncio.run(
            startup_check(Registry(live.cfg), dict(underlying_model="text", reasoning_effort="medium"))
        )
    (channel,) = live.channels
    terminal = stalled == "PtyReady"
    assert len(channel.lines) == (0 if terminal else 1)
    assert error.value.code == ("codex_terminal_timeout" if terminal else "codex_hook_timeout")
    step = "terminal readiness" if terminal else stalled
    assert step in error.value.message and "limit" in error.value.message
    output = capsys.readouterr().out
    assert step in output and "HARNESS_OK_" not in output
    assert channel.process.returncode == 0 and not channel.driver.workspace.parent.exists()


@pytest.mark.parametrize(
    "error,expected",
    [
        (TimeoutError("private"), "Startup operation timed out"),
        (subprocess.TimeoutExpired("private", 15), "Codex version check timed out"),
        (ssl.SSLError("private"), "Local HTTPS check failed"),
        (Fault(504, "codex_hook_timeout", "Waiting for SessionStart"), "SessionStart"),
    ],
)
def test_startup_separates_codex_and_tls_errors(monkeypatch, error, expected):
    monkeypatch.setattr(startup, "profile", lambda: "wsl2")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(startup, "launch", Mock(side_effect=error))
    with pytest.raises(SystemExit) as exc:
        startup.start("config")
    assert expected in str(exc.value) and "private" not in str(exc.value)
    assert ("Local HTTPS" in str(exc.value)) == isinstance(error, ssl.SSLError)


@pytest.mark.parametrize(
    "status,code", [(None, "https_timeout"), (401, "dashboard_access"), (503, "https_status")]
)
def test_dashboard_discovery_errors_are_local_and_sanitized(monkeypatch, status, code):
    request = httpx.Request("GET", "https://localhost/private-path")
    if status is None:
        error = httpx.ReadTimeout("private", request=request)
    else:
        error = httpx.HTTPStatusError("private", request=request, response=httpx.Response(status))
    monkeypatch.setattr(startup, "discover", AsyncMock(side_effect=error))
    with pytest.raises(Fault) as exc:
        asyncio.run(startup.terminal(None, None, ""))
    assert exc.value.code == code and "private-path" not in exc.value.message


def test_dashboard_wait_deadline_is_separate_from_tls(monkeypatch):
    monkeypatch.setattr(startup, "discover", AsyncMock())
    board = SimpleNamespace(run_async=asyncio.Event().wait)
    monkeypatch.setattr(startup, "Dashboard", Mock(return_value=board))
    timeout = asyncio.timeout
    monkeypatch.setattr(asyncio, "timeout", lambda seconds: timeout(0.01))
    with pytest.raises(Fault) as exc:
        asyncio.run(startup.terminal(None, None, ""))
    assert exc.value.code == "terminal_timeout"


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
        def paint(self):
            super().paint()
            if self.pairing:
                self.code_visible.set()

        async def run_async(self):
            self.code_visible = asyncio.Event()

            async def pilot(ui):
                await asyncio.wait_for(live.ready.wait(), 3)
                assert self.data is not None
                assert "X-Harness-Startup" not in self.api.headers
                await asyncio.wait_for(self.code_visible.wait(), 2)
                assert self.pairing[0] in self.board.render().plain
                if getattr(live, "check_reveal", False):
                    token = application_key.read_env(live.cfg.project_root / ".env")[1]
                    assert token and token not in self.board.render().plain
                    await ui.press("k")
                    assert token in self.board.render().plain
                    await ui.press("k")
                    assert token not in self.board.render().plain
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=live.app),
                    base_url="https://localhost:9443",
                    headers={"X-Harness-Local-Dashboard": "1", "Sec-Fetch-Site": "same-origin"},
                ) as browser:
                    session = await browser.get("/dashboard/session")
                    assert session.json()["mode"] == "launcher"
                    assert (await browser.get("/v1/harness/dashboard")).is_success
                    assert not browser.cookies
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


def test_activate_only_after_authenticated_discovery(session):
    def activate():
        assert session.requests[:4] == [
            "/v1/models",
            "/v1/harness/capabilities",
            "/v1/harness/dashboard",
            "/dashboard",
        ]
        assert session.app.state.startup_token
        session.events.append("activate")

    asyncio.run(startup.lifetime(session.cfg, session.key_path, pending=SimpleNamespace(activate=activate)))
    assert session.events == ["relay", "listening", "activate", "ready", "closed", "reaped"]


def test_launcher_imports_existing_client_key_once(session, monkeypatch):
    session.check_reveal = True
    token = generate_key()
    application_key.write_env(session.cfg.project_root / ".env", None, token)
    confirm = Mock(return_value="yes")
    monkeypatch.setattr(startup, "ask", confirm)
    for _ in range(2):
        session.ready = asyncio.Event()
        asyncio.run(startup.lifetime(session.cfg, session.key_path))
    confirm.assert_called_once()
    assert token not in confirm.call_args.args[0]


def test_interrupt_application_key_import_before_live_check(session, monkeypatch):
    application_key.write_env(session.cfg.project_root / ".env", None, generate_key())
    monkeypatch.setattr(startup, "ask", Mock(side_effect=Fault(400, "cancelled", "Setup cancelled.")))
    with pytest.raises(Fault, match="Setup cancelled"):
        asyncio.run(startup.lifetime(session.cfg, session.key_path))
    assert not session.channels and not session.events


@pytest.mark.skipif(sys.platform != "linux", reason="WSL dashboard credential")
def test_attached_dashboard_reuses_ready_server_and_detaches(session, monkeypatch):
    session.check_reveal = True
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
        for mode in ("1", "image", "upgrade", "rollback"):
            monkeypatch.setenv("HARNESS_QUALIFY", mode)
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


@pytest.mark.skipif(sys.platform != "linux", reason="WSL private storage")
def test_private_failure_replaced_and_cleared_on_success(session, monkeypatch, capsys):
    target = session.key_path.parent / FAILURE_FILE
    previous = target.with_name("unrelated")
    previous.write_text("keep")
    target.symlink_to(previous)
    receive = Controller.receive

    async def terminate(self):
        event = await receive(self)
        if event["event"] == "tool":
            # A startup check has no tools. Insert the controller notice
            # between UserPromptSubmit and the completion of the original turn.
            await self.stop()
            return dict(event="secondary_start_blocked", session_id="private-id", message="private-reply")
        if event["event"] == "Stop":
            if session.result == "interrupt":
                self.driver.screen.stream.feed(b"\r\n429 too many requests private-url")
                event["event"] = "Interrupt"
            elif session.result == "stale":
                event = dict(
                    event="rejected",
                    hook="Stop",
                    turn_match=False,
                    session_match=True,
                    reason="wrong_turn",
                    message="private-reply",
                    source="private-source",
                )
        return event

    monkeypatch.setattr(Controller, "receive", terminate)
    for result, code in [("interrupt", "codex_interrupted"), ("stale", "turn_mismatch")]:
        session.result = result
        with pytest.raises(Fault) as error:
            asyncio.run(startup.lifetime(session.cfg, session.key_path))
        assert error.value.code == code
        assert session.requests == [] and "listening" not in session.events
        assert previous.read_text() == "keep" and not target.is_symlink()
        assert target.stat().st_mode & 0o777 == 0o600
        raw = target.read_text()
        report = json.loads(raw)
        output = capsys.readouterr().out
        assert report["check"] == "startup" and report["error"] == code
        assert report["last_success"] == "UserPromptSubmit"
        assert "Last confirmed step was UserPromptSubmit" in output and FAILURE_FILE in output
        channel = session.channels[-1]
        assert len(channel.lines) == 1 and channel.process.returncode == 0
        assert not any(
            key in raw + output + error.value.message
            for key in (
                channel.session,
                channel.turn,
                "HARNESS_OK_",
                "private-url",
                "private-reply",
                "private-id",
                "private-source",
                "untrusted private screen",
                os.environ["HARNESS_API_KEY"],
            )
        )
        events = report["events"]
        assert [e["event"] for e in events[:-1]] == [
            "TerminalReady",
            "SessionStart",
            "UserPromptSubmit",
            "secondary_start_blocked",
        ]
        assert set(events[-2]) == {"event", "elapsed_ms"}
        times = [e["elapsed_ms"] for e in events] + [report["elapsed_ms"]]
        assert times == sorted(times)
        if result == "interrupt":
            assert report["hint"] == "codex_capacity"
            assert events[-1]["event"] == "Interrupt" and events[-1]["turn_match"]
        else:
            assert report["hint"] is None
            assert events[-1]["hook"] == "Stop" and events[-1]["reason"] == "wrong_turn"
            assert events[-1]["session_match"] and not events[-1]["turn_match"]
    session.result = "ok"
    asyncio.run(startup.lifetime(session.cfg, session.key_path))
    assert "ready" in session.events and not target.exists()
    assert len(session.channels[-1].lines) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="WSL private storage")
def test_diagnostics_are_bounded_and_do_not_mask_failure(live, tmp_path, monkeypatch, capsys):
    target = tmp_path / FAILURE_FILE
    failure = Fault(502, "codex_hook_rejected", "sensitive message")
    with pytest.raises(Fault) as error, verification(live.cfg, tmp_path, "qualification") as trace:
        for _ in range(80):
            trace.observe(
                {"event": "tool", "name": "sensitive tool", "arguments": {"sensitive": "input"}}, None, None
            )
        trace.observe(
            {
                "event": "rejected",
                "hook": "sensitive hook",
                "reason": "sensitive reason",
                "session_match": "sensitive",
            },
            None,
            None,
        )
        raise failure
    assert error.value is failure
    data = target.read_text()
    assert "sensitive" not in data + capsys.readouterr().out
    assert len(json.loads(data)["events"]) == 32
    monkeypatch.setattr(
        "harness_api.adapters.diagnostics.atomic", Mock(side_effect=OSError("private location"))
    )
    with pytest.raises(Fault) as error, verification(live.cfg, tmp_path, "startup"):
        raise failure
    assert error.value is failure
    output = capsys.readouterr().out
    assert "Could not save" in output and "private location" not in output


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
    assert api.get("/dashboard/session", headers={"X-Harness-Local-Dashboard": "1"}).status_code == 503
    assert api.post("/v1/harness/dashboard/pair/current", headers=token).status_code == 503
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
            key, kid, effective = startup_setup.dashboard_key(app.state.runs, key_path)
            assert app.state.runs.auth.current(kid).kid == kid
            assert effective == {"underlying_model": "text", "reasoning_effort": "medium"}
            assert key not in path.read_text() and key_path.read_text() == key
            assert startup_setup.dashboard_key(app.state.runs, key_path)[0] == key
            assert app.state.runs.db.sql("SELECT count(*) FROM keys").fetchone()[0] == 1

    asyncio.run(enroll())
    assert all(
        p.stat().st_mode & 0o077 == 0 for p in [path, key_path, cfg.verifier_secret, cfg.server.private_key]
    )
    assert startup_setup.configure(path)[0] == cfg


@pytest.mark.skipif(sys.platform != "linux", reason="WSL filesystem")
def test_packaged_controller_change_prompts_review_before_replacing_pins(live, tmp_path, monkeypatch):
    monkeypatch.setattr("harness_api.config.profile", lambda: "wsl2")
    monkeypatch.delenv("HARNESS_QUALIFY", raising=False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    packaged = tmp_path / "share/harness-api/codex-cli-linux.py"
    packaged.parent.mkdir(parents=True)
    packaged.write_text("# new controller")
    base = tmp_path / "installation"
    base.mkdir(mode=0o700)
    path = base / "harness.yaml"
    data = live.cfg.model_dump(mode="json")
    data["execution_profile"] = "auto"
    previous = "a" * 64
    data["isolation"].update(
        launcher={"wsl2": str(base / "bin" / ("codex-cli-" + previous[:16] + ".py"))},
        launcher_sha256={"wsl2": previous},
    )
    path.write_text(yaml.safe_dump(data))
    before = path.read_bytes()
    wizard = Mock(side_effect=Fault(400, "declined", "Declined"))
    monkeypatch.setattr(startup_setup, "setup_route", wizard)
    with pytest.raises(Fault, match="Declined"):
        startup_setup.configure(path)
    wizard.assert_called_once_with(base, data, True)
    assert path.read_bytes() == before
    data["isolation"]["launcher"]["wsl2"] = str(base / "bin" / "custom.py")
    path.write_text(yaml.safe_dump(data))
    startup_setup.configure(path)
    assert wizard.call_count == 1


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
                    "/v1/harness/dashboard/pair/current",
                    "/v1/harness/dashboard/client-key/reveal",
                    "/v1/harness/dashboard/history",
                ]:
                    assert (await api.get(path)).status_code == 404
                for name, value in [
                    ("host", "localhost"),
                    ("x-harness-local-dashboard", "1"),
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
@pytest.mark.parametrize(
    "selection", ["decline", "skip", "saved", "defaults", "image_failed", "custom", "hook_failure"]
)
def test_guided_evidence_needs_review(live, tmp_path, monkeypatch, selection):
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
    existing = selection == "saved"
    accept = selection != "decline"
    if not existing:
        # Simulate the old, unfinished template left on disk after a failed check.
        data["harnesses"]["codex"].update(
            default_model="<CODEX_MODEL>",
            image_generator="<VERIFIED_IMAGE_GENERATOR>",
            default_reasoning_effort="medium",
            models={"<CODEX_MODEL>": {"efforts": ["medium"], "default_effort": "medium"}},
        )
    answers = iter(
        [
            str(Path(sys.executable).resolve()),
            str(live.credential),
            "yes",
            "alternate" if selection == "custom" else "",
            "",
            "second",
            "",
            "",
            "",
            "",
            {"skip": "SKIP", "custom": "other-image"}.get(selection, ""),
            "test",
            "approve" if accept else "cancel",
        ]
    )

    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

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

    async def probe(cfg, args):
        if selection == "hook_failure":
            args.trace.observe(
                {"event": "rejected", "reason": "duplicate_submit", "hook": "UserPromptSubmit"}, None, None
            )
            raise Fault(502, "codex_duplicate_submit", "duplicate")
        if args.image and selection == "image_failed":
            raise Fault(502, "image_failed", "Image test failed.")
        if args.image:
            return {"turns": 1, "image_bytes": 1024}
        return {
            "native_resume": True,
            "steering": "passed",
            "transport": "codex-app-server",
            "requested": {"underlying_model": args.model, "reasoning_effort": args.effort},
        }

    probes = AsyncMock(side_effect=probe)
    monkeypatch.setattr(qualification, "probe", probes)
    summaries = AsyncMock(return_value={"accepted": True})
    monkeypatch.setattr(qualification, "reasoning_probe", summaries)
    monkeypatch.setattr(qualification, "interaction_test", AsyncMock())
    monkeypatch.setattr(qualification, "vision_test", AsyncMock(side_effect=TimeoutError()))
    if selection == "hook_failure":
        with pytest.raises(Fault, match="duplicate"):
            qualification.guided(base, data, startup_setup.ask)
        failure = json.loads((folder / FAILURE_FILE).read_text())
        assert failure["check"] == "qualification" and failure["codex_version"] == "0.179.0"
        assert failure["events"][-1]["reason"] == "duplicate_submit"
        assert probes.await_count == 1 and not list(folder.glob("qualification*.json"))
        return
    with contextlib.nullcontext() if accept else pytest.raises(Fault, match="No qualification"):
        qualification.guided(base, data, startup_setup.ask)
    if accept:
        cfg = Settings.model_validate(data)
        registry = Registry(cfg)
        report = registry.reports[CODEX]
        expected = "medium" if existing else "xhigh"
        model = {"saved": "text", "custom": "alternate"}.get(selection, "gpt-6.3-astra")
        image = {"saved": None, "skip": None, "custom": "other-image"}.get(selection, "gpt-image-2")
        h = cfg.harnesses["codex"]
        assert (h.default_model, h.default_reasoning_effort, h.image_generator) == (model, expected, image)
        assert report["models"] == {
            model: [expected, "provider_default"] if image else [expected],
            "second": ["xhigh"],
        }
        assert sum(call.args[1].image for call in probes.await_args_list) == int(bool(image))
        text_probes = [call.args[1] for call in probes.await_args_list if not call.args[1].image]
        assert len(text_probes) == sum(len(efforts) for efforts in report["models"].values())
        assert all(probe.optional_resume for probe in text_probes)
        assert summaries.await_count == len(text_probes) * 4
        assert report["reasoning"][model][expected]["detailed"]["accepted"]
        assert report["evidence"]["resume"] == "passed" and "resume" in report["features"]
        assert registry.available(CODEX)
        assert registry.available(IMAGE) == bool(image and selection != "image_failed")
        if selection == "image_failed":
            assert report["evidence"]["image"] == "image_failed"
        assert report["live_verified"] and "image_input" not in report["features"]
        assert "client_tools" in report["features"] and not report["internet_permitted"]
        assert report["transport"] == "codex-app-server" and registry.steering(CODEX).native
        saved = cfg.isolation.qualification.read_bytes()
        incomplete = json.loads(saved)
        incomplete[CODEX]["evidence"]["text"][0].pop("steering")
        cfg.isolation.qualification.write_text(json.dumps(incomplete))
        assert not Registry(cfg).available(CODEX)
        cfg.isolation.qualification.write_bytes(saved)
        cfg.isolation.memory_mib += 1
        assert not Registry(cfg).available(CODEX)
    else:
        assert not list(folder.glob("qualification*.json"))


@pytest.mark.skipif(sys.platform != "linux", reason="WSL launcher")
@pytest.mark.parametrize(
    "case", ["accept", "decline", "cancel", "failed", "stale", "controller", "changed"]
)
def test_qualify_image_alone_preserves_text(live, tmp_path, monkeypatch, case):
    from harness_api import qualification
    from harness_api.adapters import qualification_identity
    from harness_api.adapters.diagnostics import IMAGE_FAILURE_FILE
    from harness_api.config import Settings, load_config

    monkeypatch.setattr("harness_api.config.profile", lambda: "wsl2")
    monkeypatch.setattr(CodexCLI, "profiles", {"wsl2"})
    monkeypatch.setenv("HARNESS_QUALIFY", "image")
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    source = tmp_path / "share/harness-api/codex-cli-linux.py"
    source.parent.mkdir(parents=True)
    source.write_text("# reviewed controller")
    source.chmod(0o700)
    cfg = live.cfg
    cfg.execution_profile = "wsl2"
    cfg.isolation.launcher = {"wsl2": str(source)}
    cfg.isolation.launcher_sha256 = {"wsl2": hash_file(source)}
    h = cfg.harnesses["codex"]
    h.executable = {"wsl2": str(Path(sys.executable))}
    h.image_generator = "gpt-image-2"
    h.image_orchestrator = "text"
    h.models["text"].efforts.append("provider_default")
    cfg = Settings.model_validate(cfg.model_dump(mode="json"))
    approved = json.loads(cfg.isolation.qualification.read_bytes())[CODEX]
    approved.update(
        profile="wsl2",
        launcher_sha256=hash_file(source),
        models={"text": ["medium", "provider_default"]},
        environment=qualification_identity(cfg),
        evidence={"isolation": "passed", "image": "image_count"},
    )
    old_report = json.dumps({CODEX: approved}).encode()
    cfg.isolation.qualification.write_bytes(old_report)
    if case == "stale":
        cfg.isolation.memory_mib += 1
    if case == "controller":
        source.write_text("# changed controller")
    path = tmp_path / "harness.yaml"
    original = yaml.safe_dump(cfg.model_dump(mode="json")).encode()
    path.write_bytes(original)
    monkeypatch.setattr(qualification, "provider_relay", lambda profile: contextlib.nullcontext())
    monkeypatch.setattr(startup, "supervise", AsyncMock())
    notify = Mock()
    monkeypatch.setattr(startup, "notify", notify)
    monkeypatch.setattr("harness_api.adapters.images.SETTLE_SECONDS", 0 if case == "failed" else 1)
    monkeypatch.setattr("harness_api.adapters.images.POLL_SECONDS", 0.01)

    stop = Controller.stop

    async def finish(self):
        assert self.driver.route == IMAGE
        assert "image_gen.imagegen" in self.lines[0]
        assert not Registry(load_config(path)).available(IMAGE)
        if case == "failed":
            self.reply = "QUOTA_EXCEEDED"
            folder = self.driver.home / "generated_images" / self.session
            (folder / (self.turn + ".png")).unlink()
            log = self.driver.home / "sessions" / "2026" / "12" / "20"
            log.mkdir(parents=True)
            event = {
                "type": "event_msg",
                "payload": {
                    "type": "image_generation_end",
                    "status": "failed",
                    "revised_prompt": "private text",
                },
            }
            (log / f"rollout-test-{self.session}.jsonl").write_text(json.dumps(event) + "\n")
        await stop(self)

    monkeypatch.setattr(Controller, "stop", finish)

    def confirm(prompt):
        if "test" in prompt:
            return "" if case == "cancel" else "test"
        if case == "changed":
            path.write_bytes(original + b"\n")
        return "" if case == "decline" else "approve"

    ask = Mock(side_effect=confirm)
    monkeypatch.setattr(startup, "ask", ask)
    if case == "accept":
        startup.launch(path)
        registry = Registry(load_config(path))
        assert registry.available(IMAGE) and registry.available(CODEX)
        assert registry.reports[CODEX] == approved
        report = registry.reports[IMAGE]
        assert report["image_generator"] == "gpt-image-2" and not report["internet_permitted"]
        assert report["evidence"]["image"]["image_bytes"] > 0
        assert report["evidence"]["image"]["collection"]["new_pngs"] == 1
        notify.assert_called_once_with("qualified")
    else:
        with pytest.raises(Fault) as error:
            startup.launch(path)
        assert (
            error.value.code
            == {
                "decline": "declined",
                "cancel": "cancelled",
                "failed": "codex_capacity",
                "stale": "text_unqualified",
                "controller": "text_unqualified",
                "changed": "qualification_changed",
            }[case]
        )
        assert path.read_bytes() == original + (b"\n" if case == "changed" else b"")
        assert not list((tmp_path / "private").glob("qualification-*.json"))
        if case == "failed":
            log = (tmp_path / "private" / IMAGE_FAILURE_FILE).read_text()
            diagnostic = json.loads(log)
            assert diagnostic["error"] == "codex_capacity"
            assert diagnostic["image"]["invocation"] == "failed"
            assert diagnostic["image"]["new_pngs"] == 0
            assert "private text" not in log and live.channels[0].session not in log
        if case in {"stale", "controller"}:
            ask.assert_not_called()
    startup.supervise.assert_not_awaited()
    assert len(live.channels) == int(case not in {"cancel", "controller", "stale"})
    assert all(len(ch.lines) == 1 for ch in live.channels)
    assert cfg.isolation.qualification.read_bytes() == old_report
    assert not list(cfg.runtime_root.rglob("generated_images"))
