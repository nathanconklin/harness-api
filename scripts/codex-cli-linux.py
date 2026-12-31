#!/usr/bin/python3 -I
"""Pinned WSL controller. Only the private, empty controller sees the Codex login.

The supervisor supplies a trusted executable and settings. All project access
goes through the separate command broker. This file is also the in-sandbox
terminal and App Server supervisor, managed hook and MCP stdio entry point.
"""

import asyncio
import base64
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import resource
import signal
import socket
import stat
import sys
import time
import tomllib
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit
from uuid import UUID

SOCKET = "/tmp/harness.sock"
BRIDGE = "/opt/harness/bridge.py"
LIMIT = 32 * 1024 * 1024
HOOKS = ("SessionStart", "UserPromptSubmit", "Stop", "Interrupt")
START_SOURCES = ("startup", "resume", "compact", "clear", "fork")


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
    ev = {"event": name, "session_id": data.get("session_id"), "turn_id": data.get("turn_id")}
    if name == "SessionStart":
        source = data.get("source")
        ev["source"] = source if source in START_SOURCES else "unknown"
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
            # Codex supplies the hook session identity in MCP request metadata.
            # Tool arguments are model input and cannot establish an identity.
            meta = params.get("_meta")
            text = relay(
                dict(
                    event="tool",
                    session_id=meta.get("sessionId") if isinstance(meta, dict) else None,
                    thread_id=meta.get("threadId") if isinstance(meta, dict) else None,
                    name=params["name"],
                    arguments=params.get("arguments", {}),
                )
            )
            if text is None:
                result = {
                    "isError": True,
                    "content": [{"type": "text", "text": "Tool call outside the active Codex session."}],
                }
            else:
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
    try:
        other, out = await asyncio.open_unix_connection("/provider.sock")
    except OSError:
        writer.close()
        emit(event="relay_error")
        return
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
        self.paste_enabled = False
        self.tail = b""
        self.ready = False

    def input_ready(self, data):
        """Signal raw PTY input support even when terminal escapes span reads."""
        import termios

        if self.ready:
            return False
        frame = self.tail + data
        self.tail = frame[-7:]
        # The TUI enables bracketed paste, switches the PTY to raw mode and
        # shows its editing cursor. These are transport signals, never identity.
        for match in re.finditer(rb"\x1b\[\?2004([hl])", frame):
            self.paste_enabled = match[1] == b"h"
        if not self.paste_enabled or b"\x1b[?25h" not in frame:
            return False
        flags = termios.tcgetattr(self.fd)[3]
        self.ready = not flags & (termios.ICANON | termios.ECHO)
        return self.ready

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


def valid_session(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


class Submission:
    """Authorize exactly the prepared record at the pre-submit hook."""

    def __init__(self, resume=None):
        self.resume = resume
        self.session = None
        self.expected = None
        self.turn = None
        self.seen = set()
        self.reason = None

    def prepare(self, text):
        if self.expected or self.turn:
            raise ValueError("Terminal not ready for input")
        self.expected = hashlib.sha256(text.encode()).hexdigest()

    def reject(self, reason):
        self.expected = None
        self.reason = reason
        return False

    def dispatch_tool(self, req, turn):
        # A queued tool must still belong to the turn active when it arrived.
        if not turn or self.turn != turn or not self.session or req.get("session_id") != self.session:
            return None
        ident = os.urandom(16).hex()
        emit(event="tool", id=ident, name=req["name"], arguments=req["arguments"])
        return ident

    def accept(self, req):
        self.reason = None
        event = req["event"]
        session = req.get("session_id")
        if event == "SessionStart":
            if self.session:
                if session != self.session:
                    return self.reject("wrong_session")
                # Compaction is a notification within the current session. It
                # cannot authorize another prompt or complete an active turn.
                if req.get("source") == "compact":
                    return True
                return self.reject("duplicate_session")
            if req.get("source") == "compact":
                return self.reject("missing_session")
            if not valid_session(session):
                return self.reject("invalid_session")
            if self.resume and session != self.resume:
                return self.reject("wrong_session")
            self.session = session
            return True
        if not self.session:
            return self.reject("missing_session")
        if session != self.session:
            return self.reject("wrong_session")
        turn = req.get("turn_id")
        if not isinstance(turn, str) or not turn:
            return self.reject("missing_turn")
        if event == "UserPromptSubmit":
            if self.turn:
                return self.reject("duplicate_submit")
            if turn in self.seen:
                return self.reject("replayed_turn")
            if not self.expected:
                return self.reject("unprepared_submit")
            if req.get("digest") != self.expected:
                return self.reject("wrong_digest")
            self.expected = None
            self.turn = turn
            self.seen.add(turn)
            return True
        if event not in ("Stop", "Interrupt") or not self.turn:
            return self.reject("no_active_turn")
        if self.turn != turn:
            return self.reject("wrong_turn")
        self.turn = None
        return True

    def handle_hook(self, req):
        event = req["event"]
        # Codex can start another session while the submitted turn is running.
        # Stop that startup locally without changing the primary gate or
        # reporting a rejection of the primary turn to the driver.
        if (
            event == "SessionStart"
            and self.session
            and self.turn
            and req.get("source") == "startup"
            and req.get("turn_id") is None
            and req.get("session_id") != self.session
            and valid_session(req.get("session_id"))
        ):
            emit(event="secondary_start_blocked")
            return {"continue": False, "stopReason": "Unexpected Codex session."}
        if self.accept(req):
            emit(**req)
            return {}
        # Never pass rejected prompts, digests, identifiers or output upstream.
        expected = self.session or self.resume
        emit(
            event="rejected",
            hook=event,
            source=req.get("source") if req.get("source") in START_SOURCES else None,
            reason=self.reason,
            session_match=expected == req.get("session_id") if expected else None,
            turn_match=self.turn == req.get("turn_id") if self.turn else None,
        )
        if event == "SessionStart":
            return {"continue": False, "stopReason": "Unexpected Codex session."}
        if event == "UserPromptSubmit":
            return {"decision": "block", "reason": "Unexpected terminal submission."}
        return {}


def mcp_config(names, image):
    """Authorize exactly the broker names supplied by the trusted supervisor."""
    if (
        not isinstance(names, list)
        or any(not isinstance(name, str) or not name.isidentifier() or len(name) > 64 for name in names)
        or names != sorted(set(names))
        or (image and names)
    ):
        raise ValueError("Invalid MCP tool policy")
    if not names:
        return ""
    settings = f'''
[mcp_servers.harness]
command = "/usr/bin/python3"
args = ["-I", "{BRIDGE}", "mcp"]
required = true
tool_timeout_sec = 3600
enabled_tools = {json.dumps(names, ensure_ascii=False)}
'''
    # Approval lets the call reach the broker. It grants no host privileges.
    for name in names:
        key = json.dumps(name, ensure_ascii=False)
        settings += f'\n[mcp_servers.harness.tools.{key}]\napproval_mode = "approve"\n'
    return settings


def check_tools(config, settings):
    """The immutable Codex config and the later stdio handshake must agree."""
    if config.get("op") != "configure" or not isinstance(config.get("tools"), list):
        raise ValueError("Missing tool configuration")
    names = [tool["name"] for tool in config["tools"]]
    server = settings.get("mcp_servers", {}).get("harness", {})
    if sorted(names) != server.get("enabled_tools", []) or server.get("tools", {}) != {
        name: {"approval_mode": "approve"} for name in names
    }:
        raise ValueError("MCP tool configuration mismatch")
    return frozenset(names)


def public_item(method, params, summary):
    """Project only documented public fields. Never forward an item or its content wholesale."""
    if summary is None or not isinstance(params, dict):
        return None
    item = params.get("item", {})
    if not isinstance(item, dict):
        return None
    delta = method in ("item/reasoning/summaryPartAdded", "item/reasoning/summaryTextDelta")
    iid = params.get("itemId") if delta else item.get("id")
    if not all(
        isinstance(x, str) and 0 < len(x) <= 256
        for x in (iid, params.get("turnId"), params.get("threadId"))
    ):
        return None
    out = {key: params[key] for key in ("threadId", "turnId")}
    if delta and summary != "none":
        index = params.get("summaryIndex")
        if type(index) is not int or not 0 <= index < 1024:
            return None
        out.update(itemId=iid, summaryIndex=index)
        if method == "item/reasoning/summaryTextDelta":
            text = params.get("delta")
            if not isinstance(text, str) or len(text) > 1048576:
                return None
            out["delta"] = text
    elif (
        method in ("item/started", "item/completed")
        and item.get("type") == "reasoning"
        and summary != "none"
    ):
        out["item"] = dict(type="reasoning", id=iid)
        if method == "item/completed":
            parts = item.get("summary")
            if (
                not isinstance(parts, list)
                or len(parts) > 1024
                or not all(isinstance(p, str) for p in parts)
                or sum(map(len, parts)) > 1048576
            ):
                return None
            out["item"]["summary"] = parts
    elif (
        method == "item/completed"
        and item.get("type") == "agentMessage"
        and item.get("phase") == "commentary"
    ):
        moderation = item.get("moderation")
        if moderation is not None and (
            not isinstance(moderation, dict) or moderation.get("moderated") is not False
        ):
            return None
        display = (moderation or {}).get("display")
        if (
            item.get("questions") not in (None, [])
            or not isinstance(item.get("text"), str)
            or len(item["text"]) > 1048576
            or item.get("display") is not None
            or display is not None
            and (not isinstance(display, dict) or display.get("mode") != "show")
        ):
            return None
        out["item"] = dict(type="agentMessage", id=iid, phase="commentary", text=item["text"])
    else:
        return None
    return dict(method=method, params=out)


class AppSubmission(Submission):
    """Authorize each steer at UserPromptSubmit, never as a new prompt."""

    def __init__(self):
        super().__init__()
        self.thread = None
        self.steers = {}
        self.thread_request = None
        self.config_reads = {}
        self.summary = None
        self.requests = {}

    def prepare_rpc(self, packet):
        method = packet["method"]
        params = packet.get("params", {})
        if method in ("config/read", "configRequirements/read"):
            expected = {"cwd": "/workspace", "includeLayers": False} if method == "config/read" else None
            if self.thread_request or self.thread or params != expected:
                raise ValueError("Invalid search configuration read")
            self.config_reads[packet["id"]] = method
        elif method in ("thread/start", "thread/resume"):
            if (
                self.thread_request
                or self.thread
                or set(params) - {"model", "cwd", "sandbox", "approvalPolicy", "threadId", "excludeTurns"}
                or params.get("cwd") != "/workspace"
                or params.get("sandbox") != "read-only"
                or params.get("approvalPolicy") != "never"
            ):
                raise ValueError("Invalid thread configuration")
            self.thread_request = packet["id"]
        elif method in ("turn/start", "turn/steer"):
            items = params["input"]
            if (
                not self.thread
                or params["threadId"] != self.thread
                or len(items) != 1
                or items[0]["type"] != "text"
            ):
                raise ValueError("Unexpected turn input")
            text = items[0]["text"]
            if method == "turn/start":
                if set(params) - {"threadId", "input", "effort", "summary"} or (
                    "summary" in params and params["summary"] not in ("none", "auto", "concise", "detailed")
                ):
                    raise ValueError("Unexpected turn overrides")
                self.prepare(text)
                self.summary = params.get("summary")
            else:
                if set(params) - {"threadId", "input", "expectedTurnId", "clientUserMessageId"}:
                    raise ValueError("Unexpected steering overrides")
                if not self.turn or params.get("expectedTurnId") != self.turn:
                    return False
                self.steers[packet["id"]] = (
                    params["clientUserMessageId"],
                    hashlib.sha256(text.encode()).hexdigest(),
                )
        elif method not in ("initialize", "initialized", "account/read"):
            raise ValueError("Unsupported operation")
        if "id" in packet:
            self.requests[packet["id"]] = method
        return True

    def observe(self, packet):
        if "method" not in packet:
            method = self.requests.pop(packet["id"], None)
            read = self.config_reads.pop(packet["id"], None)
            if read:
                result = packet.get("result") or {}
                projection = (
                    {"mode": result.get("config", {}).get("web_search")}
                    if read == "config/read"
                    else {"allowed": (result.get("requirements") or {}).get("allowedWebSearchModes")}
                )
                ident = packet["id"]
                packet.clear()
                packet.update(id=ident, result=projection)
                return
            if "error" in packet:
                self.steers.pop(packet["id"], None)
                if packet["id"] == self.thread_request and not self.session:
                    self.thread_request = None
            elif packet["id"] == self.thread_request:
                thread = packet["result"]["thread"]
                self.thread = thread["id"]
                self.resume = thread["sessionId"]
                if self.session and self.session != self.resume:
                    raise ValueError("Thread mismatch")
                result = packet["result"]
                packet["result"] = dict(
                    thread=dict(id=self.thread, sessionId=self.resume),
                    model=result["model"],
                    cwd=result["cwd"],
                    approvalPolicy=result["approvalPolicy"],
                    sandbox={
                        key: result["sandbox"][key]
                        for key in ("type", "networkAccess")
                        if key in result["sandbox"]
                    },
                )
            elif method == "turn/start":
                packet["result"] = {"turn": {"id": packet["result"]["turn"]["id"]}}
            elif method == "account/read":
                account = packet["result"].get("account") or {}
                packet["result"] = {"account": {"type": account.get("type")}}
            elif method == "initialize":
                packet["result"] = {}
            elif method == "turn/steer":
                packet["result"] = {"turnId": packet["result"].get("turnId")}
        elif packet["method"] == "turn/completed":
            p = packet["params"]
            if p["threadId"] == self.thread and p["turn"]["id"] == self.turn:
                self.turn = None
                self.summary = None
                self.steers.clear()

    def handle_hook(self, req):
        if req["event"] == "UserPromptSubmit" and self.turn and self.steers:
            key = next(iter(self.steers))
            sid, digest = self.steers[key]
            if (
                req.get("turn_id") == self.turn
                and req.get("session_id") == self.session
                and req.get("digest") == digest
            ):
                self.steers.pop(key)
                emit(event="steer_hook", id=sid, turn_id=self.turn, session_id=self.session, digest=digest)
                return {}
        if (
            req["event"] == "Stop"
            and self.turn
            and req.get("session_id") == self.session
            and req.get("turn_id") == self.turn
        ):
            # A late steer may reopen sampling. Only turn/completed closes this gate.
            emit(**req)
            return {}
        return super().handle_hook(req)

    def dispatch_tool(self, req, turn):
        if not self.thread or req.get("thread_id") != self.thread:
            return None
        return super().dispatch_tool(req, turn)


UNSAFE_RESULT = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]|(?:hapi_|sk-|ghp_|gho_)[\w.-]{12,}|"
    r"bearer\s+[\w.~-]+|private key-----|https?://[^\s/]*@|(?:token|secret|password|passwd|signature|credential|"
    r"api[_-]?key|authorization|session[_-]?id|x-amz-[\w-]+|x-goog-[\w-]+|[?&;#](?:key|auth|sig|jwt))\s*=",
    re.I,
)


def result_text(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > 16384:
        return None
    probe = value
    for _ in range(4):
        if UNSAFE_RESULT.search(probe):
            return None
        decoded = unquote_plus(probe)
        if decoded == probe:
            return value[:limit]
        probe = decoded
    return None


def result_url(value):
    if not isinstance(value, str) or len(value) > 4096 or result_text(value, 4096) != value:
        return None
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").rstrip(".")
        if (
            parsed.scheme not in ("https", "http")
            or parsed.username is not None
            or parsed.port not in (None, 80, 443)
            or re.search(r"[\s\\]", value)
            or "%" in host
            or host.endswith((".local", ".internal", ".localhost"))
        ):
            return None
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_global and not ip.is_multicast:
                return value
        except ValueError:
            if "." in host and not re.fullmatch(
                r"(?i:(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+))*)", host
            ):
                return value
    except ValueError:
        pass
    return None


def search_results(items):
    """The App Server schema allows arbitrary JSON. Never forward an opaque item."""
    results = []
    clipped = len(items) > 100
    for position, item in enumerate(items[:100], 1):
        if not isinstance(item, dict) or item.get("type") != "text_result":
            continue
        url = result_url(item.get("url"))
        if not url:
            continue
        result = dict(type="text_result", url=url, position=position)
        for key, limit in (("title", 512), ("snippet", 1024), ("ref_id", 128)):
            value = item.get(key)
            clean = result_text(value, limit)
            if clean and (key != "ref_id" or re.fullmatch(r"[\w.:-]{1,128}", value)):
                result[key] = clean
            if isinstance(value, str) and len(value) > limit:
                clipped = True
        rank = item.get("rank")
        if type(rank) is int and 0 < rank <= 2**31 - 1:
            result["rank"] = rank
        results.append(result)
    return dict(results=results, result_count=len(items), results_truncated=clipped)


def search_item(item):
    """Forward only bounded action fields. The display query can be a page URL."""
    action = item["action"] if isinstance(item.get("action"), dict) else {}
    kind = action.get("type")
    if kind not in ("search", "openPage", "findInPage"):
        kind = "other"
    safe = {"type": "webSearch", "id": item["id"], "action": {"type": kind}}
    if kind in ("openPage", "findInPage"):
        if url := result_url(action.get("url")):
            safe["action"]["url"] = url
    elif kind == "search":
        queries = action.get("queries") or [action.get("query") or item.get("query")]
        if isinstance(queries, list):
            safe["queries"] = [q for q in queries[:16] if isinstance(q, str) and 0 < len(q) <= 1024]
    if isinstance(item.get("results"), list):
        safe.update(search_results(item["results"]))
    return safe


async def app_stdio(argv, reader, submission, pending):
    child = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=LIMIT,
    )

    async def send(packet):
        child.stdin.write(json.dumps(packet).encode() + b"\n")
        await child.stdin.drain()

    async def inbound():
        while line := await child.stdout.readline():
            packet = json.loads(line)
            if "method" in packet and "id" in packet:
                # Only managed MCP requests can reach a broker or an approval path.
                await send({"id": packet["id"], "error": {"code": -32601, "message": "Denied"}})
                continue
            if "method" in packet:
                method = packet["method"]
                # Signal buffered answer generation without forwarding unvalidated output.
                if method == "item/agentMessage/delta":
                    params = packet.get("params")
                    if (
                        isinstance(params, dict)
                        and isinstance(params.get("delta"), str)
                        and params["delta"].strip()
                        and all(
                            isinstance(params.get(k), str) and 0 < len(params[k]) <= 256
                            for k in ("threadId", "turnId", "itemId")
                        )
                    ):
                        emit(
                            event="rpc",
                            packet=dict(
                                method="harness/generation",
                                params={k: params[k] for k in ("threadId", "turnId")},
                            ),
                        )
                    continue
                projected = public_item(method, packet.get("params"), submission.summary)
                if projected:
                    packet = projected
                elif method in ("item/started", "item/completed"):
                    params = packet.get("params")
                    item = params.get("item") if isinstance(params, dict) else None
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "webSearch":
                        packet = {"method": method}
                        packet["params"] = {
                            k: params[k]
                            for k in ("threadId", "turnId", "startedAtMs", "completedAtMs")
                            if k in params
                        }
                        packet["params"]["item"] = search_item(item)
                    elif item.get("type") == "userMessage" and item.get("clientId"):
                        content = item.get("content")
                        if (
                            not isinstance(content, list)
                            or len(content) != 1
                            or not isinstance(content[0], dict)
                        ):
                            continue
                        packet = dict(
                            method=method,
                            params=dict(
                                threadId=params["threadId"],
                                turnId=params["turnId"],
                                item=dict(
                                    type="userMessage",
                                    clientId=item["clientId"],
                                    content=[
                                        dict(type=content[0].get("type"), text=content[0].get("text"))
                                    ],
                                ),
                            ),
                        )
                    else:
                        continue
                elif method in ("turn/started", "turn/completed"):
                    # Full turn snapshots can repeat all the unfiltered items.
                    params = packet["params"]
                    turn = params["turn"]
                    packet = dict(
                        method=method,
                        params=dict(
                            threadId=params["threadId"],
                            turn={k: turn[k] for k in ("id", "status", "error") if k in turn},
                        ),
                    )
                else:
                    continue
            submission.observe(packet)
            emit(event="rpc", packet=packet)

    async def outbound():
        while line := await reader.readline():
            cmd = json.loads(line)
            if cmd["op"] == "close":
                return
            if cmd["op"] == "result":
                pending[cmd["id"]].set_result(cmd.get("content", cmd.get("text")))
            elif cmd["op"] == "rpc":
                packet = cmd["packet"]
                if submission.prepare_rpc(packet):
                    await send(packet)
                else:
                    emit(
                        event="rpc",
                        packet={
                            "id": packet["id"],
                            "error": {"code": -32600, "message": "no active turn to steer"},
                        },
                    )
            else:
                raise ValueError("Unexpected controller command")

    tasks = [asyncio.create_task(inbound()), asyncio.create_task(outbound())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            t.result()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        child.stdin.close()
        if child.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                child.terminate()
        await child.wait()


def verify_search_host(binary, expected):
    path = Path(binary).with_name("codex-code-mode-host")
    if not (
        isinstance(expected, str)
        and re.fullmatch("[a-f0-9]{64}", expected)
        and path.is_absolute()
        and path.is_file()
        and not path.is_symlink()
        and os.access(path, os.X_OK)
        and path.stat().st_uid in (0, os.getuid())
        and not path.stat().st_mode & 0o022
    ):
        raise ValueError("Invalid search helper")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("Changed search helper")
    return str(path)


async def supervise(profile, access, argv, settings):
    host_hash = os.environ.pop("HARNESS_CODE_MODE_HOST_SHA256", None)
    if settings["web_search"] != "disabled":
        verify_search_host(argv[0], host_hash)
    emit(
        sandbox_ready=True,
        profile=profile,
        access=access,
        web_search=settings["web_search"],
        code_mode_host_sha256=host_hash,
    )
    config = json.loads(sys.stdin.buffer.readline(LIMIT))
    allowed = check_tools(config, settings)
    loop = asyncio.get_running_loop()
    pending = {}
    app = argv[1:] == ["app-server", "--listen", "stdio://"]
    submission = (
        AppSubmission()
        if app
        else Submission(argv[-1] if len(argv) >= 2 and argv[-2] == "resume" else None)
    )
    lock = asyncio.Lock()

    async def handle(reader, writer):
        try:
            req = json.loads(await reader.readline())
            event = req["event"]
            result = {}
            if event == "list":
                result = config["tools"]
            elif event in HOOKS:
                result = submission.handle_hook(req)
            elif event == "tool":
                turn = submission.turn
                async with lock:
                    authorized = isinstance(req.get("name"), str) and req["name"] in allowed
                    ident = submission.dispatch_tool(req, turn) if authorized else None
                    if ident is None:
                        emit(
                            event="tool_rejected",
                            reason="tool_session_rejected" if authorized else "tool_not_authorized",
                        )
                        result = None
                    else:
                        pending[ident] = loop.create_future()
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
        if app:
            emit(event="configured")
            return await app_stdio(argv, reader, submission, pending)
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
            if not submission.session and term.input_ready(data):
                emit(event="PtyReady")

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
                    if not term.ready and not submission.session:
                        raise ValueError("Terminal not ready for input")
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


def requirements(mode="disabled"):
    allowed = [] if mode == "disabled" else [mode]
    config = (
        "allowed_web_search_modes = "
        + json.dumps(allowed)
        + "\n"
        + (
            'allow_managed_hooks_only = true\n[features]\nhooks = true\n[hooks]\nmanaged_dir = "/opt/harness"\n'
        )
    )
    for event in HOOKS:
        timeout = 3 if event == "Interrupt" else 10
        config += f'[[hooks.{event}]]\n[[hooks.{event}.hooks]]\ntype = "command"\ncommand = "/usr/bin/python3 -I {BRIDGE} hook"\ntimeout = {timeout}\n'
    return config


def launch(policy, binary, args):
    app = args == ["app-server", "--listen", "stdio://"] and policy["mode"] in ("normal", "plan", "goal")
    mode = policy.get("web_search", "disabled")
    if mode not in ("live", "cached", "disabled") or (mode != "disabled" and not app):
        raise SystemExit(3)
    if not app:
        # Only the driver-generated overrides are legitimate, including on resume.
        tail = list(args[6:])
        if tail[:1] == ["--model"] and len(tail) >= 2 and not tail[1].startswith("-"):
            del tail[:2]
        while tail[:1] == ["-c"] and len(tail) >= 2:
            option = tomllib.loads(tail[1])
            if not (
                set(option) == {"model_reasoning_effort"}
                and isinstance(option["model_reasoning_effort"], str)
                or tail[1]
                in (
                    'features.code_mode.direct_only_tool_namespaces=["image_gen"]',
                    'features.code_mode.direct_only_tool_namespaces=["mcp__harness"]',
                )
            ):
                raise SystemExit(3)
            del tail[:2]
        if tail and not (len(tail) == 2 and tail[0] == "resume" and str(UUID(tail[1])) == tail[1]):
            raise SystemExit(3)
    profile = Path(policy["credential_ref"])
    login = profile / "auth.json"
    proxy_path = profile / "provider.sock"
    if (
        policy["profile"] != "wsl2"
        or policy["provider"] != "codex"
        or (
            not app
            and args[:6]
            != ["--no-daemon", "--no-alt-screen", "--sandbox", "read-only", "--ask-for-approval", "never"]
        )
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
    cfg = "web_search = " + json.dumps(mode) + "\n"
    cfg += """cli_auth_credentials_store = "file"
check_for_update_on_startup = false
[tui]
status_line = ["model-with-reasoning", "current-dir"]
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
    image = policy["mode"] == "image"
    cfg += "image_generation = true\n" if image else "image_generation = false\n"
    if app and policy["mcp_tools"]:
        # Keep broker tools direct. Responses Lite reserves the web namespace.
        cfg += '\n[features.code_mode]\ndirect_only_tool_namespaces = ["mcp__harness"]\n'
    cfg += mcp_config(policy["mcp_tools"], image)
    cmd = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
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
    if mode != "disabled":
        # Codex owns this local stdio child. Bind just its executable and verify
        # again inside the namespace before accepting the supervisor handshake.
        pin = policy.get("code_mode_host_sha256")
        helper = verify_search_host(binary, pin)
        cmd += [
            "--ro-bind",
            helper,
            "/bin/codex-code-mode-host",
            "--setenv",
            "HARNESS_CODE_MODE_HOST_SHA256",
            pin,
        ]
    if Path("/usr/lib64").exists():
        cmd += ["--ro-bind", "/usr/lib64", "/usr/lib64", "--symlink", "usr/lib64", "/lib64"]
    cmd += readonly(requirements(mode), "/etc/codex/requirements.toml")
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
        with open("/private/codex/config.toml", "rb") as stream:
            settings = tomllib.load(stream)
        asyncio.run(supervise(sys.argv[2], sys.argv[3], sys.argv[4:], settings))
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
