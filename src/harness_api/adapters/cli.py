"""Persistent, supervised interactive Codex. Never forward raw terminal output."""

import asyncio
import base64
import hashlib
import re
from uuid import UUID

import pyte

from ..common import Fault, encode, require
from ..config import IMAGE
from ..platforms.process import Process
from ..security import check_content
from ..services.files import read_file
from ..services.goals import verified_turns
from ..services.planning import proposal, questions
from ..services.references import describe, read_approved
from ..services.vision import image_content
from .context import text_input
from .tools import declarations, perform, spec


class Display(pyte.Screen):
    """Render PTY frames, including split escapes. Reply only to cursor-position queries."""

    def __init__(self):
        self.replies = []
        super().__init__(120, 36)
        self.stream = pyte.ByteStream(self)

    def write_process_input(self, data):
        if re.fullmatch(r"\x1b\[\d{1,3};\d{1,3}R", data):
            self.replies.append(data)


def tools_for(cfg, r, features):
    if r["mode"] == "image" or r.get("startup_check"):
        return []
    tools = declarations(cfg, r, features)
    tools.append(
        spec(
            "harness_progress",
            "Post a short user-visible work update. Never include secrets or internal reasoning.",
            {"message": {"type": "string", "maxLength": 2048}},
        )
    )
    if r["mode"] == "plan" and "isolated_commands" in features:
        strings = {"type": "array", "items": {"type": "string"}}
        tools.append(
            spec(
                "harness_propose_checks",
                "Record success criteria, ordered tasks and read-only verification argv arrays for human approval. Use an empty checks list if no checks apply.",
                {"tasks": strings, "criteria": strings, "checks": {"type": "array", "items": strings}},
            )
        )
    if r["mode"] == "goal" and r.get("tasks"):
        tools.append(
            spec(
                "harness_task",
                "Report progress for an approved task by 1-based index. Only the supervisor can mark work verified.",
                {
                    "index": {"type": "integer", "minimum": 1},
                    "status": {"type": "string", "enum": ["working", "done", "blocked"]},
                },
            )
        )
    if "questions" in features:
        tools.append(
            spec(
                "harness_questions",
                "Ask a group of related questions. Recommended is an option ID.",
                {
                    "questions": {
                        "type": "array",
                        "maxItems": 10,
                        "items": {
                            "type": "object",
                            "required": ["id", "text", "type"],
                            "properties": {
                                "id": {"type": "string"},
                                "text": {"type": "string"},
                                "context": {"type": "string"},
                                "type": {"enum": ["text", "yes_no", "single_select", "multiple_select"]},
                                "allow_free_text": {"type": "boolean"},
                                "recommended": {"type": "string"},
                                "options": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "required": ["id", "label"],
                                        "properties": {
                                            "id": {"type": "string"},
                                            "label": {"type": "string"},
                                        },
                                    },
                                },
                            },
                        },
                    }
                },
            )
        )
        tools.append(
            spec(
                "harness_question",
                "Pause to ask the user a question.",
                {"question": {"type": "string", "maxLength": 2048}},
            )
        )
    if r.get("input_images") and "image_input" in features:
        tools.append(
            spec(
                "harness_view_image",
                "Inspect an image explicitly supplied with this turn.",
                {"index": {"type": "integer", "minimum": 1, "maximum": len(r["input_images"])}},
            )
        )
    if "client_tools" in features:
        for entry in r.get("tools", []):
            f = entry["function"]
            tools.append(
                dict(name=f["name"], description=f.get("description", ""), inputSchema=f["parameters"])
            )
    return [{k: v for k, v in t.items() if k != "type"} for t in tools]


def image_files(home, thread):
    require(str(UUID(thread)) == thread, 502, "invalid_session", "Expected a CLI session UUID.")
    folder = home / "generated_images" / thread
    require(
        not any(p.is_symlink() for p in (home, folder.parent, folder)),
        502,
        "invalid_image",
        "Invalid image directory.",
    )
    return {p.name: p for p in folder.glob("*.png")}


def new_image(home, thread, before, maximum):
    paths = image_files(home, thread)
    names = paths.keys() - before
    require(len(names) == 1, 502, "image_count", "Expected one new image in this session.")
    path = paths[names.pop()]
    require(
        path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1,
        502,
        "invalid_image",
        "Unsafe generated image.",
    )
    return base64.b64encode(read_file(path, maximum)).decode()


def visible(value):
    require(
        isinstance(value, str) and not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", value),
        502,
        "invalid_output",
        "Invalid CLI message.",
    )
    check_content(value)
    return value


class CodexCLI:
    transport = "codex-cli"
    profiles = {"wsl2"}

    @staticmethod
    def capabilities(route):
        if route == IMAGE:
            return {"image", "resume"}
        return {
            "resume",
            "questions",
            "permissions",
            "isolated_commands",
            "client_tools",
            "read_reference",
            "image_input",
        }

    def __init__(self, cfg, route, workspace, features):
        self.cfg, self.route, self.workspace, self.features = cfg, route, workspace, features
        self.channel = Process()
        self.screen = Display()
        self.alive = True
        self.native_id = None
        self.pending = None
        self.turn_id = None
        self.home = workspace.parent / "sessions" / "codex"
        self.seen = set()
        self.pump = None
        self.events = asyncio.Queue(maxsize=64)

    @property
    def healthy(self):
        return self.alive and self.channel.process is not None and self.channel.process.returncode is None

    @healthy.setter
    def healthy(self, value):
        self.alive = value

    async def receive(self):
        event = await self.events.get()
        if isinstance(event, Exception):
            raise event
        return event

    async def drain(self):
        try:
            await self.render()
        except Exception as exc:
            self.alive = False
            await self.events.put(exc)

    async def render(self):
        while True:
            event = await self.channel.receive()
            if event.get("event") != "screen":
                await self.events.put(event)
                continue
            self.screen.stream.feed(base64.b64decode(event["data"], validate=True))
            while self.screen.replies:
                await self.channel.send(dict(op="cursor", reply=self.screen.replies.pop()))

    async def start(self, c, r):
        prev = c.get("native", {}).get("id") if "resume" in self.features else None
        if prev:
            try:
                async with asyncio.timeout(self.cfg.limits.restore / 2):
                    return await self.open_terminal(c, r, prev)
            except (Fault, TimeoutError) as exc:
                # Nothing has been submitted yet. A protocol mismatch or failed
                # isolation check must never be retried as a fresh session.
                if isinstance(exc, Fault) and exc.code != "worker_exited":
                    raise
                await self.close()
                self.channel = Process()
                self.events = asyncio.Queue(maxsize=64)
                self.screen = Display()
                self.pump = None
                self.alive = True
        return await self.open_terminal(c, r, None)

    async def open_terminal(self, c, r, prev):
        binary = self.cfg.harnesses["codex"].executable[self.cfg.execution_profile]
        settings = r["effective"]
        self.tools = tools_for(self.cfg, r, self.features)
        self.allowed = {t["name"] for t in self.tools}
        # The launcher only accepts the interactive CLI shape, never a shell command.
        args = [
            binary,
            "--no-daemon",
            "--no-alt-screen",
            "--sandbox",
            "read-only",
            "--ask-for-approval",
            "never",
            "--model",
            settings["underlying_model"],
        ]
        if settings["reasoning_effort"] != "provider_default":
            args += ["-c", "model_reasoning_effort=" + encode(settings["reasoning_effort"])]
        if prev:
            args += ["resume", str(UUID(prev))]
        await self.channel.launch(self.cfg, self.workspace, "codex", r["mode"], args)
        await self.channel.send(dict(op="configure", tools=self.tools))
        self.pump = asyncio.create_task(self.drain())
        event = await self.receive()
        require(
            event.get("event") == "SessionStart", 502, "not_ready", "Expected a trusted CLI startup hook."
        )
        self.native_id = str(UUID(event["session_id"]))
        require(not prev or prev == self.native_id, 409, "session_mismatch", "Wrong resumed CLI session.")
        self.fresh = not prev
        return "native_resumed" if prev else "reconstructed" if c["history"] else "started"

    async def close(self):
        self.alive = False
        try:
            if self.channel.process and self.channel.process.returncode is None:
                try:
                    await self.channel.send(dict(op="close", interrupt=bool(self.turn_id)))
                except (OSError, RuntimeError):
                    pass
        finally:
            if self.pump:
                self.pump.cancel()
                await asyncio.gather(self.pump, return_exceptions=True)
            await self.channel.shutdown(self.cfg.limits.shutdown)

    async def turn(self, c, r):
        async for event in verified_turns(self, c, r, self.cfg):
            yield event

    async def result(self, ident, value):
        await self.channel.send(dict(op="result", id=ident, text=encode(value)))

    async def exchange(self, c, r):
        image = r["mode"] == "image"
        if self.pending:
            ident, kind = self.pending
            self.pending = None
            if kind == "permission":
                value = (
                    read_approved(self.cfg, r["authorized_operation"])
                    if r["decision"].startswith("allow")
                    else "Access denied."
                )
            else:
                value = r["answer" if kind == "question" else "tool_result"]
            await self.result(ident, value)
        else:
            before = set(image_files(self.home, self.native_id)) if image else set()
            prompt = text_input(c, r, self.fresh)
            if image:
                prompt = (
                    "Generate one image using the built-in image generation tool. Use only the following image description: "
                    + encode(r["prompt"])
                )
            elif "harness_progress" in self.allowed:
                prompt = (
                    "Use harness_progress for brief public updates during work. Use only the supplied harness tools for project access.\n"
                    + prompt
                )
            # A single escaped record prevents control keys, slash commands and pasted newlines.
            line = "Harness request (JSON string): " + encode(prompt)
            check_content(line)
            await self.channel.send(dict(op="submit", text=line))
            ev = await self.receive()
            require(
                ev.get("event") == "UserPromptSubmit"
                and ev.get("session_id") == self.native_id
                and ev.get("digest") == hashlib.sha256(line.encode()).hexdigest()
                and ev.get("turn_id")
                and ev["turn_id"] not in self.seen,
                502,
                "dispatch_mismatch",
                "Missing or mismatched CLI submission.",
            )
            self.turn_id = ev["turn_id"]
            self.seen.add(self.turn_id)
            self.fresh = False
            if not image:
                yield {"type": "activity", "text": "Codex started working."}
        while True:
            ev = await self.receive()
            if ev.get("event") == "tool":
                name, args, ident = ev["name"], ev["arguments"], ev["id"]
                require(
                    name in self.allowed and isinstance(args, dict),
                    502,
                    "unknown_tool",
                    "Invalid CLI tool.",
                )
                check_content(args)
                yield {"type": "tool", "kind": name, "status": "requested"}
                if name == "harness_progress":
                    text = visible(args["message"])
                    require(0 < len(text) <= 2048)
                    yield {"type": "activity", "text": text}
                    value = "Delivered."
                elif name == "harness_view_image":
                    content = image_content(self.workspace, r, args.get("index"), self.cfg.limits)
                    await self.channel.send(dict(op="result", id=ident, content=content))
                    if args["index"] not in r.setdefault("viewed_images", []):
                        r["viewed_images"].append(args["index"])
                    continue
                elif name == "harness_propose_checks":
                    yield {"type": "proposal", "value": proposal(args)}
                    value = "Recorded for review. No commands executed."
                elif name == "harness_task":
                    yield {"type": "progress", "index": args.get("index"), "status": args.get("status")}
                    value = "Progress recorded."
                elif name == "harness_questions":
                    self.pending = (ident, "question")
                    yield dict(type="question", questions=questions(args.get("questions")))
                    return
                elif name == "harness_question":
                    text = visible(args["question"])
                    require(0 < len(text) <= 2048)
                    self.pending = (ident, "question")
                    yield dict(
                        type="question",
                        questions=[dict(id="reply", type="text", text=text, allow_free_text=True)],
                    )
                    return
                elif name == "harness_read_reference":
                    op = describe(self.cfg, args["name"])
                    if op not in r.get("granted_operations", []):
                        self.pending = (ident, "permission")
                        yield dict(
                            type="permission",
                            operation=op,
                            justification="Read this registered reference into the current Codex session.",
                        )
                        return
                    value = read_approved(self.cfg, op)
                elif name in ("harness_exec", "harness_fetch"):
                    yield {
                        "type": "activity",
                        "text": "Running an isolated command."
                        if name == "harness_exec"
                        else "Fetching a pinned dependency.",
                    }
                    value = await perform(self.cfg, r, self.workspace, name, args)
                else:
                    self.pending = (ident, "client_tool")
                    yield dict(type="client_tool", name=name, arguments=args)
                    return
                await self.result(ident, value)
                continue
            require(
                ev.get("event") == "Stop"
                and ev.get("session_id") == self.native_id
                and ev.get("turn_id") == self.turn_id,
                502,
                "turn_mismatch",
                "CLI turn was interrupted or out of sync.",
            )
            self.turn_id = None
            if image:
                yield {
                    "type": "image",
                    "data": new_image(self.home, self.native_id, before, self.cfg.limits.max_image),
                }
            else:
                require(
                    len(r.get("viewed_images", [])) == len(r.get("input_images", [])),
                    502,
                    "missing_image_input",
                    "Codex did not inspect every supplied image.",
                )
                text = visible(ev.get("message"))
                require(text.strip(), 502, "empty_output", "No confirmed final CLI message.")
                yield {"type": "text", "text": text}
            return
