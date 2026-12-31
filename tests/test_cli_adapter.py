import asyncio
import base64
import contextlib
import hashlib
import io
import json
import os
import runpy
import sys
import tomllib
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness_api.adapters.cli import CodexCLI, Display
from harness_api.adapters.diagnostics import Verification
from harness_api.adapters.images import collect_image, image_files
from harness_api.common import Fault
from harness_api.config import CODEX, IMAGE
from harness_api.services.files import fixture_png

LAUNCHER = Path("scripts/codex-cli-linux.py")


class Controller:
    """Simulate only the private PTY boundary. Real driver, gateway, storage and streaming."""

    def __init__(self, driver):
        self.driver = driver
        self.events = asyncio.Queue()
        self.process = SimpleNamespace(returncode=None)
        self.sent = []
        self.lines = []
        self.complete = asyncio.Event()
        self.complete.set()
        self.stale = False
        self.reply = "Fixed the bug."
        self.answered = False

    async def launch(self, cfg, workspace, provider, mode, argv, *, mcp_tools):
        self.mcp_tools = mcp_tools
        self.argv = argv
        self.session = argv[-1] if "resume" in argv else str(uuid.uuid4())
        # Codex 0.179 queues SessionStart until the first input, including resume.
        await self.events.put(dict(event="PtyReady"))
        editor = "› Ask Codex to do anything\r\n───\r\nGPT-6.3-Astra xhigh · /workspace\x1b[1;3H\x1b[?25h".encode()
        await self.events.put(dict(event="screen", data=base64.b64encode(editor).decode()))

    async def receive(self):
        event = await self.events.get()
        if event["event"] == "Stop":
            await self.complete.wait()
        return event

    async def send(self, data):
        self.sent.append(data)
        if data["op"] == "submit":
            self.lines.append(data["text"])
            if len(self.lines) == 1:
                await self.events.put(dict(event="SessionStart", session_id=self.session))
            self.turn = str(uuid.uuid4())
            await self.events.put(
                dict(
                    event="UserPromptSubmit",
                    session_id=self.session,
                    turn_id=self.turn,
                    digest=hashlib.sha256(data["text"].encode()).hexdigest(),
                )
            )
            for raw in (b"untrusted private screen", b"\r\x1b[2K", b"\x1b[6n"):
                await self.events.put(dict(event="screen", data=base64.b64encode(raw).decode()))
            if self.driver.route == IMAGE:
                folder = self.driver.home / "generated_images" / self.session
                folder.mkdir(parents=True, exist_ok=True)
                (folder / (self.turn + ".png")).write_bytes(fixture_png())
                await self.stop()
            elif "ask me" in data["text"]:
                await self.events.put(
                    dict(
                        event="tool", id="q", name="harness_question", arguments={"question": "What color?"}
                    )
                )
            else:
                await self.events.put(
                    dict(
                        event="tool",
                        id="t",
                        name="harness_progress",
                        arguments={"message": "Inspecting files."},
                    )
                )
        elif data["op"] == "result":
            self.answered = True
            await self.stop()

    async def stop(self):
        await self.events.put(
            dict(
                event="Stop",
                message=self.reply,
                turn_id="wrong" if self.stale else self.turn,
                session_id=self.session,
            )
        )

    async def shutdown(self, grace):
        self.process.returncode = 0


@pytest.fixture
def controllers(env, monkeypatch):
    _, svc, _, _ = env
    svc.cfg.harnesses["codex"].executable[svc.cfg.execution_profile] = "/bin/codex"
    registry = svc.router.registry
    registry.reports[CODEX]["features"] = ["resume", "questions", "isolated_commands"]
    items = []

    def factory(route, workspace):
        driver = CodexCLI(svc.cfg, route, workspace, registry.features(route))
        driver.channel = Controller(driver)
        items.append(driver.channel)
        return driver

    monkeypatch.setattr(registry, "driver", factory)
    return items


def chat(api, prompt, cid=None, **kw):
    return api.post(
        "/v1/chat/completions",
        headers={"X-Harness-Conversation-Id": cid} if cid else {},
        json=dict(model=CODEX, messages=[dict(role="user", content=prompt)], **kw),
    )


def test_persistent_cli_stream_and_recovery(env, controllers):
    api, svc, h, t = env
    result = chat(api, "hello!\n/quit\x1b[201~\r", stream=True)
    assert result.is_success, result.text
    cid = result.headers["x-harness-conversation-id"]
    frames = [
        json.loads(line[6:])["choices"][0]["delta"]
        for line in result.text.splitlines()
        if line.startswith("data: {")
    ]
    assert [d["reasoning_content"].strip() for d in frames if "reasoning_content" in d] == [
        "Codex started working.",
        "Inspecting files.",
        "Fixed the bug.",
    ]
    assert [d["content"] for d in frames if "content" in d] == ["Fixed the bug."]
    assert result.text.endswith("data: [DONE]\n\n") and "private screen" not in result.text
    channel = controllers[0]
    assert channel.lines[0].isprintable() and "hello!" not in str(channel.argv)
    assert "--no-daemon" in channel.argv and "app-server" not in channel.argv
    assert any(p["op"] == "cursor" for p in channel.sent)
    reply = chat(api, "second", cid).json()["choices"][0]["message"]
    assert reply["reasoning_content"].endswith(reply["content"])
    assert len(controllers) == 1 and len(channel.lines) == 2
    assert api.post("/v1/harness/sessions/" + cid + "/stop").is_success
    assert chat(api, "third", cid).is_success
    assert controllers[1].argv[-2:] == ["resume", channel.session]
    assert chat(api, "change", cid, reasoning_effort="high").is_success
    assert len(controllers) == 3 and 'model_reasoning_effort="high"' in controllers[2].argv
    assert "third" in controllers[2].lines[0]


def test_visible_activity_before_final_and_no_poll_renewal(env, controllers):
    api, svc, h, t = env
    cid = api.post("/v1/conversations", json={}).json()["id"]
    path = "/v1/harness/sessions/" + cid
    assert api.post(path + "/start").is_success
    assert not controllers[0].lines and controllers[0].driver.native_id is None
    assert not svc.db.conv(cid).get("native")
    controllers[0].complete.clear()
    r = api.post("/v1/harness/conversations/" + cid + "/runs", json={"input": "work"})
    api.runner.run(asyncio.sleep(0.04))
    assert svc.db.run(r.json()["id"])["status"] == "running"
    events = svc.db.events(cid, 0)
    assert [e["data"]["text"].strip() for e in events if e["type"] == "activity.delta"][
        -1
    ] == "Inspecting files."
    assert not any(e["type"] == "text.delta" for e in events)
    controllers[0].complete.set()
    api.runner.run(asyncio.sleep(0.04))
    assert svc.db.run(r.json()["id"])["status"] == "completed"
    assert svc.db.conv(cid)["native"]["id"] == controllers[0].session
    assert len(controllers[0].lines) == 1


def test_cli_question_and_response_activity(env, controllers):
    api, svc, h, t = env
    r = api.post("/v1/responses", json={"input": "ask me"})
    assert "What color?" in r.text
    cid = r.headers["x-harness-conversation-id"]
    result = api.post(
        "/v1/responses",
        json={"input": "blue", "conversation": cid, "stream": True},
        headers={**h[1], "X-Harness-Activity": "true"},
    )
    assert "event: harness.activity.delta" in result.text
    assert "event: response.completed" in result.text and len(controllers) == 1
    assert controllers[0].answered and len(controllers[0].lines) == 1


def wait_for_worker_cleanup(api, svc, cid):
    # The HTTP error is available before the worker finishes closing its controller.
    if worker := svc.tasks.get(cid):
        api.runner.run(asyncio.wait_for(worker, timeout=3))


def test_cli_wrong_turn_fails_closed(env, controllers):
    api, svc, h, t = env
    first = chat(api, "hello")
    cid = first.headers["x-harness-conversation-id"]
    controllers[0].stale = True
    bad = chat(api, "second", cid)
    assert bad.status_code == 502 and bad.json()["error"]["code"] == "turn_mismatch"
    wait_for_worker_cleanup(api, svc, cid)
    assert controllers[0].process.returncode == 0


@pytest.mark.parametrize(
    "bad,code", [("SessionStart", "session_mismatch"), ("UserPromptSubmit", "dispatch_mismatch")]
)
def test_unconfirmed_resume_never_retries_input(env, controllers, monkeypatch, bad, code):
    api, svc, _, _ = env
    cid = chat(api, "hello").headers["x-harness-conversation-id"]
    assert api.post("/v1/harness/sessions/" + cid + "/stop").is_success
    receive = Controller.receive

    async def corrupt(self):
        event = await receive(self)
        if event["event"] == bad:
            if bad == "SessionStart":
                event["session_id"] = str(uuid.uuid4())
            else:
                event["digest"] = "0" * 64
        return event

    monkeypatch.setattr(Controller, "receive", corrupt)
    assert api.post("/v1/harness/sessions/" + cid + "/start").is_success
    assert svc.db.conv(cid)["recovery"] == "resume_pending"
    assert not controllers[1].lines
    answer = chat(api, "second", cid)
    assert answer.status_code == 502 and answer.json()["error"]["code"] == code
    assert not svc.db.conv(cid).get("native")
    wait_for_worker_cleanup(api, svc, cid)
    assert len(controllers) == 2 and len(controllers[1].lines) == 1
    assert controllers[1].process.returncode == 0


def test_cli_image_path(env, controllers):
    api, svc, h, t = env
    svc.router.registry.reports[IMAGE]["features"] = ["image", "resume"]
    res = api.post("/v1/images/generations", json={"prompt": "sample", "model": IMAGE, "size": "1024x1024"})
    assert res.is_success, res.text
    assert base64.b64decode(res.json()["data"][0]["b64_json"]) == fixture_png()
    assert not controllers[0].driver.tools
    assert 'features.code_mode.direct_only_tool_namespaces=["image_gen"]' in controllers[0].argv
    assert "image_gen.imagegen" in controllers[0].lines[0]
    assert not controllers[0].mcp_tools
    assert controllers[0].process.returncode == 0 and not svc.sessions.live
    cid = res.headers["x-harness-conversation-id"]
    second = api.post(
        "/v1/images/generations",
        json={"prompt": "another", "model": IMAGE, "harness": {"conversation_id": cid}},
    )
    assert second.is_success and second.headers["x-harness-conversation-id"] == cid
    assert second.headers["x-harness-run-id"] != res.headers["x-harness-run-id"]
    assert controllers[1].argv[-2:] == ["resume", controllers[0].session]
    assert controllers[1].process.returncode == 0 and not svc.sessions.live
    assert svc.db.sql("SELECT count(*) FROM files WHERE cid=?", cid).fetchone()[0] == 2


def test_deferred_image_identity_rejects_existing_directory(env, controllers, monkeypatch):
    api, _, _, _ = env
    launch = Controller.launch

    async def stale_directory(self, *args, **kwargs):
        await launch(self, *args, **kwargs)
        folder = self.driver.home / "generated_images" / self.session
        folder.mkdir(parents=True)
        (folder / "stale.png").write_bytes(fixture_png())

    monkeypatch.setattr(Controller, "launch", stale_directory)
    res = api.post("/v1/images/generations", json={"prompt": "sample", "model": IMAGE, "size": "1024x1024"})
    assert res.status_code == 502 and res.json()["error"]["code"] == "invalid_image"
    assert len(controllers[0].lines) == 1


def test_image_correlation_rejects_stale_and_extra_files(tmp_path, monkeypatch):
    monkeypatch.setattr("harness_api.adapters.images.SETTLE_SECONDS", 0)
    sid = str(uuid.uuid4())
    folder = tmp_path / "generated_images" / sid
    folder.mkdir(parents=True)
    (folder / "stale.png").write_bytes(b"old")
    before = set(image_files(tmp_path, sid))
    with pytest.raises(Fault, match="No new PNG"):
        asyncio.run(collect_image(tmp_path, sid, before, 30))
    for name in ["a.png", "b.png"]:
        (folder / name).write_bytes(b"two")
    with pytest.raises(Fault, match="Multiple new PNGs"):
        asyncio.run(collect_image(tmp_path, sid, before, 30))


def test_redraw_and_cursor():
    screen = Display()
    for raw in [b"old", b"\x1b[", b"2K\rnew", b"\x1b[6n"]:
        screen.stream.feed(raw)
    assert screen.display[0].strip() == "new"
    assert screen.replies == ["\x1b[1;4R"]


@pytest.mark.skipif(sys.platform != "linux", reason="WSL/Linux PTY")
def test_raw_pty_readiness_once_across_split_escapes():
    import pty
    import tty

    cls = runpy.run_path(str(LAUNCHER))["Terminal"]
    term = cls.__new__(cls)
    master, slave = pty.openpty()
    try:
        term.fd, term.tail = master, b""
        term.ready = term.paste_enabled = False
        assert not term.input_ready(b"\x1b[?2004h\x1b[?25h")
        tty.setraw(slave)
        assert not term.input_ready(b"\x1b[?2004l\x1b[?25h")
        assert not term.input_ready(b"\r\nloading\x1b[?20")
        assert not term.input_ready(b"04h\x1b[?2")
        assert term.input_ready(b"5h")
        assert not term.input_ready(b"\x1b[?25h")
    finally:
        os.close(master)
        os.close(slave)


@pytest.mark.parametrize(
    "screen,code",
    [
        ("Sign in with ChatGPT", "codex_login"),
        ("Error sending request", "codex_connection"),
        ("Hooks need review", "codex_hook_failed"),
        ("relay_error", "codex_connection"),
    ],
)
def test_codex_failures_before_prompt(env, controllers, monkeypatch, screen, code):
    api, _, _, _ = env

    async def splash(self, *args, **kwargs):
        # Codex can show a cursor and a placeholder on the way to sign-in.
        for text in ["› Ask Codex\r\nloading\x1b[1;3H\x1b[?25h", "\r\nprivate-url " + screen]:
            await self.events.put(dict(event="screen", data=base64.b64encode(text.encode()).decode()))
            if "loading" in text:
                await self.events.put(dict(event="PtyReady"))
        if screen == "relay_error":
            await self.events.put(dict(event="relay_error"))

    monkeypatch.setattr(Controller, "launch", splash)
    res = chat(api, "hello")
    assert res.status_code == 503 and res.json()["error"]["code"] == code
    assert "private-url" not in res.text and not controllers[0].lines


@pytest.mark.skipif(sys.platform != "linux", reason="WSL/Linux PTY")
def test_real_pty_and_hook_projection():
    bridge = runpy.run_path(str(LAUNCHER))
    cfg = tomllib.loads(bridge["requirements"]())
    assert "Stop" in cfg["hooks"]
    assert cfg["hooks"]["Interrupt"][0]["hooks"][0]["timeout"] == 3
    hook = bridge["hook"](
        dict(hook_event_name="UserPromptSubmit", session_id="s", turn_id="t", prompt="private")
    )
    assert "private" not in str(hook)

    async def exercise():
        terminal = bridge["Terminal"](
            [
                sys.executable,
                "-u",
                "-c",
                "import sys; print('READY'); a=input(); print('SUBMITTED',len(a)); input()",
            ]
        )

        async def read_until(marker):
            result = b""
            async with asyncio.timeout(3):
                while marker not in result:
                    try:
                        result += os.read(terminal.fd, 8192)
                    except BlockingIOError:
                        await asyncio.sleep(0.01)
            return result

        try:
            await read_until(b"READY")
            with pytest.raises(ValueError):
                await terminal.paste("/quit\r")
            await terminal.paste('Harness request (JSON string): "hello"')
            assert b"SUBMITTED" in await read_until(b"SUBMITTED")
        finally:
            await terminal.close()

    asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Bubblewrap launch arguments")
def test_worker_and_controller_require_a_user_namespace(tmp_path, monkeypatch):
    import resource
    import stat

    from harness_api.platforms.linux import command

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    commands = [command(workspace, ["true"], readonly=True)]
    # Capture the actual controller argv without an account, sockets or process changes.
    profile = tmp_path / "profile"
    profile.mkdir(mode=0o700)
    (profile / "auth.json").touch(mode=0o600)
    (profile / "provider.sock").touch()
    monkeypatch.setattr(stat, "S_ISSOCK", lambda mode: True)
    monkeypatch.setattr(resource, "setrlimit", lambda *args: None)
    monkeypatch.setattr(os, "execv", lambda binary, argv: commands.append(argv))
    policy = dict(
        credential_ref=str(profile),
        session_home=str(tmp_path / "session"),
        profile="wsl2",
        provider="codex",
        mode="normal",
        mcp_tools=["harness_progress"],
        access="read",
        memory_mib=512,
        max_workspace=1024,
    )
    launch = runpy.run_path(str(LAUNCHER))["launch"]
    mounted = {}

    def capture(content, target):
        mounted[target] = tomllib.loads(content)
        return []

    monkeypatch.setitem(launch.__globals__, "readonly", capture)
    launch(
        policy,
        "/bin/codex",
        ["--no-daemon", "--no-alt-screen", "--sandbox", "read-only", "--ask-for-approval", "never"],
    )
    assert len(commands) == 2
    config = mounted["/private/codex/config.toml"]
    # Codex 0.180 writes TUI diagnostics under CODEX_HOME/log/tui.
    # Keep this in the private session, outside the project and its file API.
    args = commands[1]
    home = args.index("CODEX_HOME")
    assert args[home + 1] == "/private/codex" and "log_dir" not in config
    mount = args.index(policy["session_home"])
    assert args[mount - 1 : mount + 2] == ["--bind", policy["session_home"], "/private/codex"]
    assert str(workspace) not in args
    assert config["features"]["shell_tool"] is False
    assert config["web_search"] == "disabled"
    assert mounted["/etc/codex/requirements.toml"]["allowed_web_search_modes"] == []
    server = config["mcp_servers"]["harness"]
    assert server["enabled_tools"] == policy["mcp_tools"]
    assert server["tools"] == {"harness_progress": {"approval_mode": "approve"}}
    for argv in commands:
        options = argv[: argv.index("--")]
        assert options[0] == "/usr/bin/bwrap"
        assert {"--unshare-all", "--unshare-user", "--disable-userns"} <= set(options)
        assert "--share-net" not in options
        assert options[options.index("--cap-drop") + 1] == "ALL"
    helper = tmp_path / "codex-code-mode-host"
    helper.write_bytes(b"fixture")
    helper.chmod(0o700)
    pin = hashlib.sha256(helper.read_bytes()).hexdigest()
    binary = str(tmp_path / "codex")
    for run in ("normal", "plan", "goal"):
        for mode in ("live", "cached", "disabled"):
            for tools in (policy["mcp_tools"], []):
                launch(
                    dict(policy, mode=run, web_search=mode, mcp_tools=tools, code_mode_host_sha256=pin),
                    binary,
                    ["app-server", "--listen", "stdio://"],
                )
                cfg = mounted["/private/codex/config.toml"]
                assert cfg["web_search"] == mode
                assert cfg["features"]["shell_tool"] is False
                expected = ["mcp__harness"] if tools else []
                direct = cfg["features"].get("code_mode", {}).get("direct_only_tool_namespaces", [])
                assert direct == expected
                assert cfg.get("mcp_servers", {}).get("harness", {}).get("enabled_tools", []) == tools
                allowed = mounted["/etc/codex/requirements.toml"]["allowed_web_search_modes"]
                assert allowed == ([] if mode == "disabled" else [mode])
                assert "--share-net" not in commands[-1]
                if mode == "disabled":
                    assert not any("code-mode-host" in value for value in commands[-1])
                else:
                    index = commands[-1].index(str(helper))
                    assert commands[-1][index - 1 : index + 2] == [
                        "--ro-bind",
                        str(helper),
                        "/bin/codex-code-mode-host",
                    ]
                    assert pin in commands[-1]
                assert not any("codex-exec-server" in value for value in commands[-1])
    for wrong in (None, "1" * 64):
        with pytest.raises(ValueError):
            launch(
                dict(policy, web_search="live", code_mode_host_sha256=wrong),
                binary,
                ["app-server", "--listen", "stdio://"],
            )
    helper.chmod(0o722)
    with pytest.raises(ValueError):
        launch(
            dict(policy, web_search="live", code_mode_host_sha256=pin),
            binary,
            ["app-server", "--listen", "stdio://"],
        )
    prefix = ["--no-daemon", "--no-alt-screen", "--sandbox", "read-only", "--ask-for-approval", "never"]
    for extra in (["--search"], ["-c", 'web_search="live"'], ["--profile", "other"]):
        with pytest.raises(SystemExit):
            launch(policy, "/bin/codex", prefix + extra)
    with pytest.raises(SystemExit):
        launch(dict(policy, web_search="live"), "/bin/codex", prefix)


def test_sandbox_diagnostics_explain_known_failures_without_echoing_output():
    from harness_api.platforms.linux import sandbox_message

    assert "--unshare-user" in sandbox_message("bwrap: --disable-userns requires --unshare-user\n")
    assert "loopback" in sandbox_message("bwrap: loopback: Failed to create NETLINK_ROUTE socket")
    assert "secret" not in sandbox_message("bwrap: unexpected /home/secret\nprivate output")


def test_resume_failure_before_input_reconstructs_once(env, controllers, monkeypatch):
    api, svc, _, _ = env
    first = chat(api, "remember the lighthouse")
    cid = first.headers["x-harness-conversation-id"]
    assert api.post("/v1/harness/sessions/" + cid + "/stop").is_success
    original = Controller.launch
    replacement = Controller(controllers[0].driver)

    async def reject_resume(self, cfg, workspace, provider, mode, argv, *, mcp_tools):
        if "resume" in argv:
            raise Fault(502, "worker_exited", "Missing native thread")
        await original(self, cfg, workspace, provider, mode, argv, mcp_tools=mcp_tools)

    monkeypatch.setattr(Controller, "launch", reject_resume)
    monkeypatch.setattr("harness_api.adapters.cli.Process", lambda: replacement)
    answer = chat(api, "what do you recall", cid)
    assert answer.is_success, answer.text
    assert not controllers[1].lines and controllers[1].process.returncode == 0
    assert len(replacement.lines) == 1 and "lighthouse" in replacement.lines[0]
    assert svc.db.conv(cid)["recovery"] == "reconstructed"


def test_only_verified_final_answer_replayed(env, controllers, monkeypatch):
    api, svc, _, _ = env
    svc.cfg.goal_checks = [["check"]]

    async def check(cfg, workspace, argv, readonly):
        assert readonly
        controllers[0].reply = "Verified answer."
        return {"output": "correct this", "exit_code": int(len(controllers[0].lines) == 1)}

    monkeypatch.setattr("harness_api.platforms.linux.execute", check)
    response = chat(api, "/goal implement and check", stream=True)
    assert response.is_success and len(controllers[0].lines) == 2
    assert response.text.count("Verified answer.") == 2 and "Fixed the bug." not in response.text


def test_probe_is_explicit_and_never_advertises_a_route(env, monkeypatch):
    from harness_api.adapters import Registry
    from harness_api.adapters.probe import probe

    api, svc, _, _ = env
    cfg = svc.cfg
    cfg.runtime_root.mkdir(parents=True, exist_ok=True)
    args = SimpleNamespace(live=False, image=False, model=None, effort=None)
    with pytest.raises(Fault):
        api.runner.run(probe(cfg, args))
    args.live = True

    class ProbeDriver:
        native_id = "fixture"

        def __init__(self, cfg, route, workspace, features):
            self.workspace = workspace

        async def start(self, c, r):
            return "native_resumed" if c.get("native") else "started"

        async def turn(self, c, r):
            yield {"type": "activity", "text": "probe-start"}
            yield {"type": "tool", "kind": "harness_exec"}
            yield {"type": "text", "text": (self.workspace / "probe.txt").read_text()}

        async def close(self):
            pass

    def validate(self, route, provider, *, probe=False):
        if not probe:
            raise ValueError("Unverified")
        return dict(transport="codex-cli", features=["resume", "isolated_commands"])

    monkeypatch.setattr(Registry, "validate", validate)
    monkeypatch.setattr("harness_api.adapters.probe.CodexCLI", ProbeDriver)
    result = api.runner.run(probe(cfg, args))
    assert result["native_resume"] and result["turns"] == 3 and result["progress"]

    async def no_resume(self, c, r):
        return "reconstructed" if c.get("native") else "started"

    monkeypatch.setattr(ProbeDriver, "start", no_resume)
    with pytest.raises(Fault, match="resume was not confirmed"):
        api.runner.run(probe(cfg, args))
    args.optional_resume = True
    result = api.runner.run(probe(cfg, args))
    assert result["turns"] == 2 and not result["native_resume"]
    assert not Registry(cfg).reports and not list(cfg.runtime_root.rglob("probe.txt"))


@pytest.mark.skipif(sys.platform != "linux", reason="WSL/Linux controller")
def test_paste_must_match_prepared_submission_before_dispatch():
    bridge = runpy.run_path(str(LAUNCHER))
    gate = bridge["Submission"]()
    session = str(uuid.uuid4())

    def submit(prompt, turn):
        return bridge["hook"](
            dict(hook_event_name="UserPromptSubmit", session_id=session, turn_id=turn, prompt=prompt)
        )

    assert gate.accept(dict(event="SessionStart", session_id=session))
    assert not gate.accept(submit("unsolicited", "1"))
    gate.prepare("hello")
    assert not gate.accept(submit("different", "2"))
    assert not gate.accept(submit("hello", "2"))
    gate.prepare("hello")
    assert gate.accept(submit("hello", "3"))
    with pytest.raises(ValueError):
        gate.prepare("another")
    assert not gate.accept(dict(event="Stop", session_id=session, turn_id="4"))
    assert gate.accept(dict(event="Stop", session_id=session, turn_id="3"))
    gate.prepare("hello")
    assert not gate.accept(submit("hello", "3"))


@pytest.mark.skipif(sys.platform != "linux", reason="WSL/Linux controller")
def test_managed_submission_after_first_paste_checks_session_and_turn():
    submission = runpy.run_path(str(LAUNCHER))["Submission"]
    session = str(uuid.uuid4())
    start = dict(event="SessionStart", session_id=session)
    submit = dict(
        event="UserPromptSubmit",
        session_id=session,
        turn_id="1",
        digest=hashlib.sha256(b"hello").hexdigest(),
    )
    gate = submission(session)
    gate.prepare("hello")
    with pytest.raises(ValueError):
        gate.prepare("hello")
    assert gate.accept(start)
    assert gate.accept(submit)
    assert gate.accept(dict(event="Stop", session_id=session, turn_id="1"))
    assert not gate.accept(start)
    for wrong in (None, "bad", str(uuid.uuid4())):
        assert not submission(session).accept(dict(start, session_id=wrong))
    gate = submission()
    gate.prepare("hello")
    assert not gate.accept(submit)
    assert gate.accept(start)
    assert not gate.accept(submit)
    gate.prepare("hello")
    assert not gate.accept(dict(submit, turn_id=1))


@pytest.mark.skipif(sys.platform != "linux", reason="WSL/Linux controller")
def test_secondary_start_exception_requires_active_turn_and_unambiguous_startup(capsys):
    bridge = runpy.run_path(str(LAUNCHER))
    primary, other = str(uuid.uuid4()), str(uuid.uuid4())
    gate = bridge["Submission"]()
    start = dict(hook_event_name="SessionStart", source="startup", session_id=other)

    def rejected(**changes):
        reply = gate.handle_hook(bridge["hook"]({**start, **changes}))
        assert reply["continue"] is False
        event = json.loads(capsys.readouterr().out)
        assert event["event"] == "rejected" and event["reason"] == "wrong_session"

    assert gate.accept(dict(event="SessionStart", session_id=primary))
    gate.prepare("hello")
    rejected()  # Still waiting for the primary UserPromptSubmit.
    assert gate.expected is None
    gate.prepare("hello")
    assert gate.accept(
        bridge["hook"](
            dict(hook_event_name="UserPromptSubmit", session_id=primary, turn_id="t", prompt="hello")
        )
    )
    for invalid in (None, "", 1, "invalid", other.replace("-", "")):
        rejected(session_id=invalid)
    for source in (None, "resume", "fork", "clear", "compact", "unknown"):
        rejected(source=source)
    rejected(turn_id="t")
    assert gate.accept(dict(event="Stop", session_id=primary, turn_id="t"))
    rejected()  # No longer working.


@pytest.mark.skipif(sys.platform != "linux", reason="WSL/Linux controller")
def test_mcp_tool_calls_only_reach_the_confirmed_session(monkeypatch):
    bridge = runpy.run_path(str(LAUNCHER))
    gate = bridge["Submission"]()
    sid, other = str(uuid.uuid4()), str(uuid.uuid4())
    assert gate.accept(dict(event="SessionStart", session_id=sid))
    gate.prepare("hello")
    assert gate.accept(
        bridge["hook"](
            dict(hook_event_name="UserPromptSubmit", session_id=sid, turn_id="t", prompt="hello")
        )
    )
    dispatched = []

    def relay(req):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            ident = gate.dispatch_tool(req, gate.turn)
        if ident is None:
            assert not output.getvalue()
            return None
        event = json.loads(output.getvalue())
        assert event["id"] == ident and "session_id" not in event
        dispatched.append(event)
        return "Delivered."

    mcp = bridge["mcp"]
    monkeypatch.setitem(mcp.__globals__, "relay", relay)

    def call(meta, **args):
        params = dict(name="harness_progress", arguments=args, _meta=meta)
        request = dict(jsonrpc="2.0", id=1, method="tools/call", params=params)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request) + "\n"))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            mcp()
        return json.loads(output.getvalue())["result"]

    for meta in (None, {}, "bad", {"sessionId": other, "threadId": sid}):
        assert call(meta, sessionId=sid)["isError"]
    assert gate.dispatch_tool(dict(session_id=sid), "stale") is None
    assert call({"sessionId": sid}, message="working")["content"][0]["text"] == "Delivered."
    assert gate.accept(dict(event="Stop", session_id=sid, turn_id="t"))
    assert call({"sessionId": sid})["isError"]
    assert len(dispatched) == 1 and dispatched[0]["arguments"] == {"message": "working"}


@pytest.mark.skipif(sys.platform != "linux", reason="WSL/Linux controller")
@pytest.mark.parametrize(
    "case,code",
    [
        ("secondary", None),
        ("early_notice", "session_mismatch"),
        ("foreign_submit", "session_mismatch"),
        ("foreign_interrupt", "session_mismatch"),
        ("raw_start", "session_mismatch"),
        ("old_controller", "session_mismatch"),
        ("compact", None),
        ("resume", None),
        ("interrupt", "codex_interrupted"),
        ("wrong_session", "session_mismatch"),
        ("foreign_compact", "session_mismatch"),
        ("wrong_turn", "turn_mismatch"),
        ("missing_turn", "codex_missing_turn"),
        ("duplicate_session", "codex_duplicate_session"),
        ("duplicate_submit", "codex_duplicate_submit"),
        ("unknown", "codex_unexpected_event"),
        ("legacy_rejection", "codex_hook_rejected"),
    ],
)
def test_controller_to_driver_turn_sequence(tmp_path, case, code):
    """Replay actual projected hooks through both controller and driver gates."""
    bridge = runpy.run_path(str(LAUNCHER))
    sid, tid, secondary = (str(uuid.uuid4()) for _ in range(3))
    resume = case == "resume"
    gate = bridge["Submission"](sid if resume else None)
    cfg = SimpleNamespace(
        limits=SimpleNamespace(startup=2, restore=2, shutdown=1),
        execution_profile="wsl2",
        goal_checks=[],
        harnesses={"codex": SimpleNamespace(executable={"wsl2": "/bin/codex"}, disabled_managed_tools=[])},
    )
    driver = CodexCLI(cfg, CODEX, tmp_path / "workspace", ["resume"])
    driver.trace = Verification()
    channel = Controller(driver)
    driver.channel = channel
    sent = []

    def hook(name, session=sid, turn=tid, **extra):
        packet = bridge["hook"](dict(hook_event_name=name, session_id=session, turn_id=turn, **extra))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            response = gate.handle_hook(packet)
        event = json.loads(output.getvalue())
        if event["event"] == "secondary_start_blocked":
            assert event == {"event": "secondary_start_blocked"}
        if event["event"] == "rejected":
            assert "private" not in output.getvalue()
            assert "session_id" not in event and "turn_id" not in event and "digest" not in event
        channel.events.put_nowait(event)
        return response

    async def send(data):
        sent.append(data)
        if data["op"] != "submit":
            return
        line = data["text"]
        gate.prepare(line)
        hook("SessionStart", source="resume" if resume else "startup", turn=None)
        if case == "early_notice":
            channel.events.put_nowait({"event": "secondary_start_blocked"})
            return
        if case != "secondary":
            hook("SessionStart", source="compact", turn=None)
        assert gate.expected == hashlib.sha256(line.encode()).hexdigest()
        assert hook("UserPromptSubmit", prompt=line) == {}
        if case in ("foreign_submit", "foreign_interrupt", "wrong_session"):
            assert not hook("SessionStart", session=secondary, source="startup", turn=None)["continue"]
        if case in ("secondary", "compact", "resume"):
            for ident in ("one", "two"):
                if case in ("secondary", "resume"):
                    reply = hook("SessionStart", session=secondary, source="startup", turn=None)
                    assert reply["continue"] is False
                    assert gate.session == sid and gate.turn == tid and gate.seen == {tid}
                channel.events.put_nowait(
                    dict(
                        event="tool",
                        id=ident,
                        name="harness_progress",
                        arguments={"message": "private activity"},
                    )
                )
                if case != "secondary":
                    assert hook("SessionStart", source="compact", turn=None) == {}
                assert gate.turn == tid and gate.session == sid
            hook("Stop", last_assistant_message="private answer")
        elif case == "interrupt":
            hook("Interrupt")
        elif case == "wrong_session":
            hook("Stop", session=secondary, last_assistant_message="private response")
        elif case == "foreign_submit":
            assert hook("UserPromptSubmit", session=secondary, prompt=line)["decision"] == "block"
        elif case == "foreign_interrupt":
            hook("Interrupt", session=secondary)
        elif case == "raw_start":
            channel.events.put_nowait(dict(event="SessionStart", source="startup", session_id=secondary))
        elif case == "old_controller":
            channel.events.put_nowait(
                dict(
                    event="rejected",
                    hook="SessionStart",
                    reason="wrong_session",
                    source="startup",
                    session_match=False,
                    turn_match=False,
                )
            )
        elif case == "wrong_turn":
            hook("Stop", turn="private turn", last_assistant_message="private response")
        elif case == "missing_turn":
            hook("Stop", turn=None)
        elif case == "foreign_compact":
            assert not hook("SessionStart", session=str(uuid.uuid4()), source="compact")["continue"]
        elif case == "duplicate_session":
            assert not hook("SessionStart", source="startup")["continue"]
        elif case == "duplicate_submit":
            assert hook("UserPromptSubmit", prompt=line)["decision"] == "block"
        elif case == "legacy_rejection":
            channel.events.put_nowait(dict(event="rejected"))
        else:
            channel.events.put_nowait(dict(event="private event", message="private answer"))

    channel.send = send

    async def replay():
        conv = {"history": [], "plans": []}
        if resume:
            conv["native"] = {"id": sid}
        run = dict(
            mode="normal",
            prompt="private prompt",
            effective=dict(underlying_model="model", reasoning_effort="xhigh"),
        )
        try:
            await driver.start(conv, run)
            results = [event async for event in driver.turn(conv, run)]
            assert results[-1] == {"type": "text", "text": "private answer"}
            assert [d["id"] for d in sent if d["op"] == "result"] == ["one", "two"]
            assert driver.native_id == sid and not driver.turn_id
        finally:
            await driver.close()

    with pytest.raises(Fault) if code else contextlib.nullcontext() as exc:
        asyncio.run(replay())
    if code:
        assert exc.value.code == code
        assert "private" not in exc.value.message
    assert sum(d["op"] == "submit" for d in sent) == 1
    if case == "interrupt":
        assert sent[-1] == {"op": "close", "interrupt": False}
    assert channel.process.returncode == 0
    trace = json.dumps(list(driver.trace.events))
    assert not any(value in trace for value in ("private", sid, tid, secondary))
    if case in ("secondary", "resume"):
        names = [entry["event"] for entry in driver.trace.events]
        assert names.count("secondary_start_blocked") == 2
        assert names[-1] == "Stop" and driver.trace.events[-1]["turn_match"]
        if case == "secondary":
            assert names[:4] == [
                "TerminalReady",
                "SessionStart",
                "UserPromptSubmit",
                "secondary_start_blocked",
            ]
    if case in ("compact", "resume"):
        assert trace.count('"compact"') == 3
        assert driver.trace.events[-1]["turn_match"]


@pytest.mark.parametrize("result", ["verified", "unavailable", "no checks"])
def test_review_proposed_verification_on_second_device(env, controllers, monkeypatch, result):
    api, svc, auth, _ = env
    original = Controller.send
    checks = [] if result == "no checks" else [["python3", "-B", "check.py"]]

    async def send(channel, data):
        await original(channel, data)
        if data["op"] == "submit" and "harness_propose_checks" in channel.driver.allowed:
            # Replace the test controller's default progress frame with a concrete plan.
            events = channel.events
            buffer = []
            while not events.empty():
                event = events.get_nowait()
                if event["event"] == "tool":
                    event.update(
                        name="harness_propose_checks",
                        arguments=dict(criteria=["Correct output"], tasks=["Implement"], checks=checks),
                    )
                buffer.append(event)
            for item in buffer:
                events.put_nowait(item)

    calls = []

    async def check(cfg, workspace, argv, readonly):
        calls.append(argv)
        assert readonly and workspace == svc.db.workspace(cid)
        if result == "unavailable":
            raise FileNotFoundError()
        return dict(exit_code=0, output="passed")

    monkeypatch.setattr(Controller, "send", send)
    monkeypatch.setattr("harness_api.platforms.linux.execute", check)
    r = chat(api, "/plan a change")
    assert r.is_success, r.text
    cid = r.headers["x-harness-conversation-id"]
    plan = svc.db.conv(cid)["plans"][-1]
    assert plan["checks"] == checks and not calls
    assert chat(api, "/goal", cid).status_code == 409
    path = "/v1/harness/plans/" + plan["id"] + "/approve"
    assert api.post(path, headers=auth[1], json={"conversation_id": cid, "revision": 1}).is_success
    answer = chat(api, "/goal", cid)
    assert answer.is_success, answer.text
    run = svc.db.run(answer.headers["x-harness-run-id"])
    assert calls == checks
    assert run["status"] == ("completed" if result == "verified" else "paused")
    assert run["tasks"][0]["text"] == "Implement" and run["criteria"] == ["Correct output"]
    if checks:
        assert run["steps"][-1]["status"] == result
    else:
        assert not controllers[-1].lines


def test_tool_policy_changes_replace_compatible_worker(env, controllers):
    api, svc, _, _ = env
    first = chat(api, "hello")
    cid = first.headers["x-harness-conversation-id"]
    channel = controllers[0]
    assert channel.mcp_tools == sorted(t["name"] for t in channel.sent[0]["tools"])
    assert "harness_question" in channel.mcp_tools
    override = 'features.code_mode.direct_only_tool_namespaces=["mcp__harness"]'
    assert channel.argv[channel.argv.index(override) - 1] == "-c"
    assert "mcp__harness namespace directly" in channel.lines[0]
    svc.cfg.harnesses["codex"].disabled_managed_tools = ["harness_question"]
    assert chat(api, "hello again", cid).is_success
    assert len(controllers) == 2 and channel.process.returncode == 0
    assert "harness_question" not in controllers[1].mcp_tools
    assert override in controllers[1].argv
    assert "resume" not in controllers[1].argv
    denied = chat(api, "ask me", cid)
    assert denied.status_code == 502 and denied.json()["error"]["code"] == "tool_not_authorized"


def test_delayed_partial_image_is_collected_once(env, controllers, monkeypatch):
    api, svc, _, _ = env
    monkeypatch.setattr("harness_api.adapters.images.POLL_SECONDS", 0.01)
    monkeypatch.setattr("harness_api.adapters.images.SETTLE_SECONDS", 1)
    stop = Controller.stop

    async def delayed(self):
        folder = self.driver.home / "generated_images" / self.session
        path = folder / (self.turn + ".png")
        raw = path.read_bytes()
        path.unlink()
        folder.rmdir()
        await stop(self)

        async def write():
            await asyncio.sleep(0.02)
            folder.mkdir()
            path.write_bytes(raw[:50])
            await asyncio.sleep(0.04)
            path.write_bytes(raw)

        self.writer = asyncio.create_task(write())

    monkeypatch.setattr(Controller, "stop", delayed)

    payload = {"prompt": "delayed output", "model": IMAGE}

    def generate():
        return api.post("/v1/images/generations", json=payload, headers={"Idempotency-Key": "delay"})

    result = generate()
    assert result.status_code == 200
    assert base64.b64decode(result.json()["data"][0]["b64_json"]) == fixture_png()
    assert controllers[0].writer.done()
    assert generate().content == result.content and len(controllers[0].lines) == 1


@pytest.mark.parametrize(
    "problem, code",
    [
        ("symlink", "invalid_image"),
        ("hardlink", "invalid_image"),
        ("dirlink", "invalid_image"),
        ("incomplete", "invalid_image"),
        ("malformed", "invalid_image"),
        ("oversized", "invalid_image"),
        ("foreign", "image_directory_missing"),
        ("no_file", "image_missing"),
        ("additional", "image_ambiguous"),
        ("wrong_turn", "turn_mismatch"),
    ],
)
def test_unusable_image_never_returns_bytes_or_regenerates(env, controllers, monkeypatch, problem, code):
    api, svc, _, _ = env
    monkeypatch.setattr("harness_api.adapters.images.POLL_SECONDS", 0.005)
    monkeypatch.setattr("harness_api.adapters.images.SETTLE_SECONDS", 0.045)
    stop = Controller.stop

    async def corrupt(self):
        root = self.driver.home / "generated_images"
        directory = root / self.session
        image = directory / (self.turn + ".png")
        if problem == "symlink":
            image.rename(root / "outside.png")
            image.symlink_to(root / "outside.png")
        elif problem == "hardlink":
            (root / "other").hardlink_to(image)
        elif problem == "dirlink":
            directory.rename(root / "foreign")
            directory.symlink_to(root / "foreign")
        elif problem == "incomplete":
            image.write_bytes(fixture_png()[:60])
        elif problem == "malformed":
            image.write_bytes(b"invalid" + fixture_png()[-12:])
        elif problem == "oversized":
            svc.cfg.limits.max_image = 64
        elif problem == "foreign":
            directory.rename(root / str(uuid.uuid4()))
        elif problem == "no_file":
            image.unlink()
        elif problem == "additional":
            (directory / "other.png").write_bytes(fixture_png())
        elif problem == "wrong_turn":
            self.stale = True
        await stop(self)

    monkeypatch.setattr(Controller, "stop", corrupt)
    for _ in range(2):
        response = api.post(
            "/v1/images/generations",
            headers={"Idempotency-Key": "unsafe"},
            json={"prompt": "sky", "model": IMAGE},
        )
        assert response.status_code == 502
        assert response.json()["error"]["code"] == code
        assert "b64_json" not in response.text
    assert len(controllers) == 1 and len(controllers[0].lines) == 1
    assert svc.db.sql("SELECT count(*) FROM files").fetchone()[0] == 0


@pytest.mark.parametrize(
    "hint, code",
    [
        ("TOOL_NOT_FOUND", "image_tool_unavailable"),
        ("TOOL_DENIED", "image_provider_denied"),
        ("TOOL_ERROR", "image_tool_failed"),
        ("QUOTA_EXCEEDED", "codex_capacity"),
    ],
)
def test_disposable_image_probe_hints_are_allowlisted(hint, code):
    trace = Verification()
    trace.image_hint("private text " + hint, None)
    assert trace.hint is None
    trace.image_hint(hint, None)
    with pytest.raises(Fault) as error:
        trace.raise_image_hint()
    assert error.value.code == code
    assert trace.image["invocation"] == "unconfirmed"
