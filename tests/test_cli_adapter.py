import asyncio
import base64
import hashlib
import json
import os
import runpy
import sys
import tomllib
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness_api.adapters.cli import CodexCLI, Display, image_files, new_image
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

    async def launch(self, cfg, workspace, provider, mode, argv):
        self.argv = argv
        self.session = argv[-1] if "resume" in argv else str(uuid.uuid4())
        await self.events.put(dict(event="SessionStart", session_id=self.session))

    async def receive(self):
        event = await self.events.get()
        if event["event"] == "Stop":
            await self.complete.wait()
        return event

    async def send(self, data):
        self.sent.append(data)
        if data["op"] == "submit":
            self.lines.append(data["text"])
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


def test_cli_wrong_turn_fails_closed(env, controllers):
    api, svc, h, t = env
    first = chat(api, "hello")
    controllers[0].stale = True
    bad = chat(api, "second", first.headers["x-harness-conversation-id"])
    assert bad.status_code == 502 and bad.json()["error"]["code"] == "turn_mismatch"
    assert controllers[0].process.returncode == 0


def test_cli_image_path(env, controllers):
    api, svc, h, t = env
    res = api.post("/v1/images/generations", json={"prompt": "sample", "model": IMAGE, "size": "1024x1024"})
    assert res.is_success, res.text
    assert base64.b64decode(res.json()["data"][0]["b64_json"]) == fixture_png()
    assert not controllers[0].driver.tools


def test_image_correlation_rejects_stale_and_extra_files(tmp_path):
    sid = str(uuid.uuid4())
    folder = tmp_path / "generated_images" / sid
    folder.mkdir(parents=True)
    (folder / "stale.png").write_bytes(b"old")
    before = set(image_files(tmp_path, sid))
    with pytest.raises(Fault):
        new_image(tmp_path, sid, before, 30)
    for name in ["a.png", "b.png"]:
        (folder / name).write_bytes(b"two")
    with pytest.raises(Fault):
        new_image(tmp_path, sid, before, 30)


def test_redraw_and_cursor():
    screen = Display()
    for raw in [b"old", b"\x1b[", b"2K\rnew", b"\x1b[6n"]:
        screen.stream.feed(raw)
    assert screen.display[0].strip() == "new"
    assert screen.replies == ["\x1b[1;4R"]


@pytest.mark.skipif(sys.platform != "linux", reason="WSL/Linux PTY")
def test_real_pty_and_hook_projection():
    bridge = runpy.run_path(str(LAUNCHER))
    cfg = tomllib.loads(bridge["requirements"]())
    assert "Stop" in cfg["hooks"]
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


def test_resume_failure_before_input_reconstructs_once(env, controllers, monkeypatch):
    api, svc, _, _ = env
    first = chat(api, "remember the lighthouse")
    cid = first.headers["x-harness-conversation-id"]
    assert api.post("/v1/harness/sessions/" + cid + "/stop").is_success
    original = Controller.launch
    replacement = Controller(controllers[0].driver)

    async def reject_resume(self, cfg, workspace, provider, mode, argv):
        if "resume" in argv:
            raise Fault(502, "worker_exited", "Missing native thread")
        await original(self, cfg, workspace, provider, mode, argv)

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
    assert not Registry(cfg).reports and not list(cfg.runtime_root.rglob("probe.txt"))


@pytest.mark.skipif(sys.platform != "linux", reason="WSL/Linux controller")
def test_paste_must_match_prepared_submission_before_dispatch():
    bridge = runpy.run_path(str(LAUNCHER))
    gate = bridge["Submission"]()

    def submit(prompt, turn):
        return bridge["hook"](
            dict(hook_event_name="UserPromptSubmit", session_id="s", turn_id=turn, prompt=prompt)
        )

    assert gate.accept(dict(event="SessionStart", session_id="s"))
    assert not gate.accept(submit("unsolicited", "1"))
    gate.prepare("hello")
    assert not gate.accept(submit("different", "2"))
    assert not gate.accept(submit("hello", "2"))
    gate.prepare("hello")
    assert gate.accept(submit("hello", "3"))
    with pytest.raises(ValueError):
        gate.prepare("another")
    assert not gate.accept(dict(event="Stop", session_id="s", turn_id="4"))
    assert gate.accept(dict(event="Stop", session_id="s", turn_id="3"))
    gate.prepare("hello")
    assert not gate.accept(submit("hello", "3"))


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
