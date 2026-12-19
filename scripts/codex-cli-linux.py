#!/usr/bin/python3 -I
"""Pinned WSL controller. Only the private, empty controller sees the Codex login.

The supervisor supplies a trusted executable and settings. All project access
goes through the separate command broker. This file is also the in-sandbox
PTY supervisor, managed hook and MCP stdio entry point.
"""

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import resource
import signal
import socket
import stat
import sys
import time
from pathlib import Path

SOCKET = "/tmp/harness.sock"
BRIDGE = "/opt/harness/bridge.py"
LIMIT = 32 * 1024 * 1024
HOOKS = ("SessionStart", "UserPromptSubmit", "Stop", "Interrupt")


def emit(**event):
    print(json.dumps(event, ensure_ascii=True, separators=(",", ":")), flush=True)


def relay(event):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(SOCKET)
        sock.sendall(json.dumps(event).encode() + b"\n")
        with sock.makefile("rb") as stream:
            return json.loads(stream.readline(LIMIT))


def hook(data):
    name = data["hook_event_name"]
    if name not in HOOKS:
        raise ValueError("Unexpected hook")
    ev = {"event": name, "session_id": data["session_id"], "turn_id": data.get("turn_id")}
    if name == "UserPromptSubmit":
        ev["digest"] = hashlib.sha256(data["prompt"].encode()).hexdigest()
    if name == "Stop":
        ev["message"] = data.get("last_assistant_message")
    return ev


def mcp():
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request["method"]
        params = request.get("params", {})
        if method == "initialize":
            result = dict(
                protocolVersion=params.get("protocolVersion", "2025-06-18"),
                capabilities={"tools": {}},
                serverInfo={"name": "harness", "version": "1.0"},
            )
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": relay({"event": "list"})}
        elif method == "tools/call":
            text = relay(dict(event="tool", name=params["name"], arguments=params.get("arguments", {})))
            result = {"content": [text if isinstance(text, dict) else {"type": "text", "text": text}]}
        else:
            emit(jsonrpc="2.0", id=request["id"], error={"code": -32601, "message": "Unknown method"})
            continue
        emit(jsonrpc="2.0", id=request["id"], result=result)


async def copy(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()


async def proxy(reader, writer):
    other, out = await asyncio.open_unix_connection("/provider.sock")
    await asyncio.gather(copy(reader, out), copy(other, writer), return_exceptions=True)


class Terminal:
    def __init__(self, argv):
        import pty
        import termios

        self.pid, self.fd = pty.fork()
        if not self.pid:
            termios.tcsetwinsize(0, (36, 120))
            os.execv(argv[0], argv)
        os.set_blocking(self.fd, False)

    async def write(self, data):
        while data:
            try:
                n = os.write(self.fd, data[:4096])
                data = data[n:]
            except BlockingIOError:
                await asyncio.sleep(0.005)

    async def paste(self, line):
        # Exactly one plain, escaped prompt. Clients cannot type control keys.
        if (
            not line.startswith("Harness request (JSON string): ")
            or not line.isascii()
            or not line.isprintable()
        ):
            raise ValueError("Unsafe terminal input")
        await self.write(b"\x1b[200~" + line.encode() + b"\x1b[201~")
        await asyncio.sleep(0.12)
        await self.write(b"\r")

    async def close(self):
        with contextlib.suppress(OSError):
            await self.write(b"\x03")
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if os.waitpid(self.pid, os.WNOHANG)[0]:  # noqa: ASYNC222 - WNOHANG never blocks
                break
            await asyncio.sleep(0.05)
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.pid, signal.SIGKILL)
            await asyncio.to_thread(os.waitpid, self.pid, 0)
        os.close(self.fd)


class Submission:
    """Authorize exactly the prepared record at the pre-submit hook."""

    def __init__(self):
        self.session = None
        self.expected = None
        self.turn = None
        self.seen = set()

    def prepare(self, text):
        if not self.session or self.expected or self.turn:
            raise ValueError("Terminal not ready for input")
        self.expected = hashlib.sha256(text.encode()).hexdigest()

    def accept(self, req):
        event = req["event"]
        if event == "SessionStart" and not self.session:
            self.session = req["session_id"]
            return bool(self.session)
        if not self.session or req["session_id"] != self.session:
            return False
        turn = req.get("turn_id")
        if event == "UserPromptSubmit":
            digest, self.expected = self.expected, None
            if not digest or req.get("digest") != digest or not turn or turn in self.seen:
                return False
            self.turn = turn
            self.seen.add(turn)
            return True
        if event in ("Stop", "Interrupt") and self.turn and self.turn == turn:
            self.turn = None
            return True
        return False


async def supervise(profile, access, argv):
    emit(sandbox_ready=True, profile=profile, access=access)
    config = json.loads(sys.stdin.buffer.readline(LIMIT))
    if config["op"] != "configure":
        raise ValueError("Missing tool configuration")
    loop = asyncio.get_running_loop()
    pending = {}
    submission = Submission()
    lock = asyncio.Lock()

    async def handle(reader, writer):
        try:
            req = json.loads(await reader.readline())
            event = req["event"]
            result = {}
            if event == "list":
                result = config["tools"]
            elif event in HOOKS:
                if submission.accept(req):
                    emit(**req)
                else:
                    emit(event="rejected")
                    if event == "UserPromptSubmit":
                        result = {"decision": "block", "reason": "Unexpected terminal submission."}
            elif event == "tool":
                async with lock:
                    if not submission.turn:
                        raise ValueError("No active turn")
                    ident = os.urandom(16).hex()
                    pending[ident] = loop.create_future()
                    emit(id=ident, **req)
                    try:
                        result = await pending[ident]
                    finally:
                        del pending[ident]
            else:
                raise ValueError("Unknown event")
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()

    async with (
        await asyncio.start_server(proxy, "127.0.0.1", 8164),
        await asyncio.start_unix_server(handle, SOCKET, limit=LIMIT),
    ):
        reader = asyncio.StreamReader(limit=LIMIT)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
        term = Terminal(argv)

        def screen():
            try:
                data = os.read(term.fd, 8192)
            except BlockingIOError:
                return
            except OSError:
                data = b""
            if not data:
                loop.remove_reader(term.fd)
                reader.feed_eof()
                return
            emit(event="screen", data=base64.b64encode(data).decode())

        loop.add_reader(term.fd, screen)
        try:
            while line := await reader.readline():
                cmd = json.loads(line)
                op = cmd["op"]
                if op == "close":
                    if cmd["interrupt"]:
                        await term.write(b"\x1b")
                        await asyncio.sleep(0.15)
                    break
                if op == "submit":
                    submission.prepare(cmd["text"])
                    await term.paste(cmd["text"])
                elif op == "result":
                    pending[cmd["id"]].set_result(cmd["content"] if "content" in cmd else cmd["text"])
                elif op == "cursor" and re.fullmatch(r"\x1b\[\d{1,3};\d{1,3}R", cmd["reply"]):
                    await term.write(cmd["reply"].encode())
                else:
                    raise ValueError("Unexpected supervisor command")
        finally:
            loop.remove_reader(term.fd)
            await term.close()


def readonly(content, target):
    fd = os.memfd_create("harness-config", 0)
    os.write(fd, content.encode())
    os.lseek(fd, 0, 0)
    os.set_inheritable(fd, True)
    return ["--ro-bind-data", str(fd), target]


def requirements():
    config = (
        'allow_managed_hooks_only = true\n[features]\nhooks = true\n[hooks]\nmanaged_dir = "/opt/harness"\n'
    )
    for event in HOOKS:
        config += f'[[hooks.{event}]]\n[[hooks.{event}.hooks]]\ntype = "command"\ncommand = "/usr/bin/python3 -I {BRIDGE} hook"\ntimeout = 10\n'
    return config


def launch(policy, binary, args):
    profile = Path(policy["credential_ref"])
    login = profile / "auth.json"
    proxy_path = profile / "provider.sock"
    if (
        policy["profile"] != "wsl2"
        or policy["provider"] != "codex"
        or args[:6]
        != ["--no-daemon", "--no-alt-screen", "--sandbox", "read-only", "--ask-for-approval", "never"]
        or not profile.is_absolute()
        or profile.is_symlink()
        or profile.stat().st_uid != os.getuid()
        or login.stat().st_uid != os.getuid()
        or profile.stat().st_mode & 0o077
        or not login.is_file()
        or login.is_symlink()
        or login.stat().st_mode & 0o077
        or not stat.S_ISSOCK(proxy_path.lstat().st_mode)
    ):
        raise SystemExit(3)
    home = Path(policy["session_home"])
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (
        home.is_symlink()
        or home.stat().st_mode & 0o077
        or any((home / name).is_symlink() for name in ("auth.json", "config.toml", "generated_images"))
    ):
        raise SystemExit(4)
    memory = policy["memory_mib"] * 1024**2
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_FSIZE, (policy["max_workspace"], policy["max_workspace"]))
    cfg = """cli_auth_credentials_store = "file"
web_search = "disabled"
check_for_update_on_startup = false
[projects."/workspace"]
trust_level = "trusted"
[features]
shell_tool = false
shell_snapshot = false
view_image = false
apps = false
plugins = false
memories = false
multi_agent = false
multi_agent_v2 = false
hooks = true
"""
    if policy["mode"] != "image":
        cfg += f'''
image_generation = false
[mcp_servers.harness]
command = "/usr/bin/python3"
args = ["-I", "{BRIDGE}", "mcp"]
required = true
tool_timeout_sec = 3600
'''
    else:
        cfg += "image_generation = true\n"
    cmd = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--new-session",
        "--die-with-parent",
        "--disable-userns",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/workspace",
        "--chdir",
        "/workspace",
        "--dir",
        "/private",
        "--ro-bind",
        binary,
        "/bin/codex",
        "--ro-bind",
        "/usr/bin/python3",
        "/usr/bin/python3",
        "--ro-bind",
        "/usr/bin/dash",
        "/bin/sh",
        "--ro-bind",
        "/usr/lib",
        "/usr/lib",
        "--symlink",
        "usr/lib",
        "/lib",
        "--ro-bind",
        "/etc/ssl/certs",
        "/etc/ssl/certs",
        "--ro-bind",
        str(Path(__file__).resolve()),
        BRIDGE,
        "--bind",
        str(home),
        "/private/codex",
        "--ro-bind",
        str(login),
        "/private/codex/auth.json",
        "--ro-bind",
        str(proxy_path),
        "/provider.sock",
    ]
    if Path("/usr/lib64").exists():
        cmd += ["--ro-bind", "/usr/lib64", "/usr/lib64", "--symlink", "usr/lib64", "/lib64"]
    cmd += readonly(requirements(), "/etc/codex/requirements.toml")
    cmd += readonly(cfg, "/private/codex/config.toml")
    for key, val in dict(
        HOME="/private",
        CODEX_HOME="/private/codex",
        PATH="/usr/bin:/bin",
        LANG="C.UTF-8",
        TERM="xterm-256color",
        HTTPS_PROXY="http://127.0.0.1:8164",
    ).items():
        cmd += ["--setenv", key, val]
    cmd += [
        "--",
        "/usr/bin/python3",
        "-I",
        BRIDGE,
        "control",
        policy["profile"],
        policy["access"],
        "/bin/codex",
        *args,
    ]
    os.execv(cmd[0], cmd)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1] == "--policy" and sys.argv[3] == "--":
        launch(json.loads(sys.argv[2]), sys.argv[4], sys.argv[5:])
    elif sys.argv[1] == "control":
        asyncio.run(supervise(sys.argv[2], sys.argv[3], sys.argv[4:]))
    elif sys.argv[1] == "hook":
        packet = hook(json.load(sys.stdin))
        try:
            emit(**relay(packet))
        except (OSError, ValueError):
            # The CLI treats an exit code of 2 on UserPromptSubmit as blocking.
            raise SystemExit(2) from None
    elif sys.argv[1] == "mcp":
        mcp()
    else:
        raise SystemExit(2)
