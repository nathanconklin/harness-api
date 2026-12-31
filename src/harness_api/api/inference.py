import asyncio
import base64
import json
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..common import Fault, encode, fields, parse, require
from ..routing import one, requested_summary
from ..search.evidence import PUBLIC_EVENTS, project
from ..search.normalize import CLIENT_SCHEMAS, normalize_search, validate_chatbot_function
from ..search.policy import resolve_search
from ..services.activity import responses_summaries
from ..services.contracts import response_contract, schema_contract
from ..services.runs import public_run
from ..services.text_stream import TextStream

router = APIRouter()


async def body(request, empty=False):
    raw = await request.body()
    value = {} if empty and not raw else parse(raw)
    require(isinstance(value, dict))
    return value


def version(request, default=None):
    header = request.headers.get("if-match")
    if header:
        value = header.strip('"')
        require(value.isdigit() and len(value) <= 15)
        require(default in (None, int(value)), 409, "revision_conflict", "Conflicting revisions.")
        return int(value)
    return default


def key(request):
    return request.headers.get("idempotency-key")


def msg(value, refs, images=None):
    if isinstance(value, str):
        return value
    require(isinstance(value, list))
    out = []
    for x in value:
        require(isinstance(x, dict))
        if x.get("type") in ("input_text", "output_text", "text"):
            require(isinstance(x.get("text"), str))
            out.append(x["text"])
        elif x.get("type") in ("input_image", "image_url"):
            require(
                images is not None, 400, "unsupported_content", "Only the new user turn may contain images."
            )
            images.append(x)
            out.append(f"[Attached image {len(images)}]")
        elif x.get("type") in ("input_file", "file"):
            file = x.get("file", x)
            require(isinstance(file, dict) and isinstance(file.get("file_id"), str), param="file_id")
            refs.setdefault(file["file_id"], {"file_id": file["file_id"]})
        else:
            raise Fault(400, "unsupported_content", "Unsupported content type.", "content")
    return "\n".join(out)


def validate_tools(data, endpoint, *, chatbot):
    tools = data.get("tools", [])
    require(isinstance(tools, list) and len(tools) <= 32, param="tools")
    if endpoint == "responses" and tools:
        normalized = []
        for spec in tools:
            fields(spec, {"type", "name", "description", "parameters", "strict"}, "tools.")
            require(spec.get("type") == "function", param="tools")
            normalized.append(
                {"type": "function", "function": {k: v for k, v in spec.items() if k != "type"}}
            )
        tools = data["tools"] = normalized
    require(data.get("tool_choice", "auto") in ("auto", "none"), param="tool_choice")
    require(not tools or data.get("tool_choice") != "none", param="tool_choice")
    names = set()
    for tool in tools:
        require(
            isinstance(tool, dict)
            and tool.get("type") == "function"
            and isinstance(tool.get("function"), dict),
            param="tools",
        )
        f = tool["function"]
        fields(f, {"name", "description", "parameters", "strict"}, "tools.")
        require(
            f.get("strict", False) is False and isinstance(f.get("description", ""), str), param="tools"
        )
        name = f.get("name")
        require(
            isinstance(name, str)
            and not name.startswith("harness_")
            and name.isidentifier()
            and len(name) <= 64
            and name not in names,
            param="tools",
        )
        names.add(name)
        schema = f.get("parameters")
        require(
            isinstance(schema, dict) and schema.get("type") == "object" and len(encode(schema)) <= 16384,
            param="tools",
        )
        schema_contract(schema)
        if chatbot:
            fields(tool, {"type", "function"}, "tools.")
            validate_chatbot_function(f, CLIENT_SCHEMAS)


async def submit(request, data, endpoint, path_id=None):
    from ..common import digest
    from ..services.parsing import prepare

    svc = request.app.state.runs
    who = request.state.who
    who.need("runs:execute", "conversations:write")
    option = request.headers.get("x-harness-search-evidence", "false").lower()
    require(option in ("true", "false"), param="X-Harness-Search-Evidence")
    inline = option == "true"
    if inline:
        require(endpoint == "chat" and data.get("stream") is True, param="X-Harness-Search-Evidence")
        who.need("conversations:read", "search:sources:read")
    # Bind the unmodified HTTP invocation before parsing state-dependent continuations.
    # Replays must still work after a question resolves or the previous response advances.
    identity = [
        "invoke",
        endpoint,
        path_id,
        data,
        request.headers.get("x-harness-conversation-id"),
        request.headers.get("x-harness-underlying-model"),
        version(request),
    ]
    idle = request.headers.get("x-harness-text-idle-seconds")
    streaming = endpoint in ("chat", "responses") and path_id is None and data.get("stream") is True
    if idle is not None:
        require(
            streaming and idle.isascii() and idle.isdecimal() and len(idle) <= 4 and 1 <= int(idle) <= 7200,
            param="X-Harness-Text-Idle-Seconds",
        )
        identity.append({"text_idle_seconds": int(idle)})
    if inline:
        identity.append("search-evidence")
    if session_mode := request.headers.get("x-harness-session-mode"):
        identity.append(session_mode)
    if interaction_mode := request.headers.get("x-harness-interaction-mode"):
        identity.append({"interaction_mode": interaction_mode})
    ext = data.get("harness", {})
    if (
        isinstance(ext, dict)
        and ext.get("attachments")
        and not (
            key(request)
            and svc.db.sql(
                "SELECT 1 FROM ledger WHERE owner=? AND key=?", who.ledger_owner, digest(key(request))
            ).fetchone()
        )
    ):
        request.state.prepared = await prepare(svc, who, ext["attachments"])
    normalized = data.copy()
    if "harness" in data and isinstance(ext, dict):
        normalized["harness"] = ext.copy()

    def create():
        ticket = dispatch(request, normalized, endpoint, path_id)
        if streaming:
            run = svc.db.run(ticket["rid"], who.owner)
            if run["mode"] == "normal":
                seconds = int(idle) if idle else svc.cfg.limits.text_idle
                run["text_idle_seconds"] = ticket["text_idle_seconds"] = seconds
                svc.db.put_run(run)
        return ticket

    with svc.db.tx():
        ticket, duplicate = svc.db.dedup(
            who.ledger_owner,
            key(request),
            identity,
            create,
        )
        if duplicate:
            if ticket.get("include_sources"):
                who.need("search:sources:read")
            svc.db.conversation_for(who, ticket["cid"])
            run = svc.db.run(ticket["rid"], who.owner)
            svc.router.revalidate(who, run)
            if ticket["oid"] == run["output_id"]:
                svc.check_tool_deadline(run)
        if inline:
            svc.steering.readable(who, ticket["rid"], ticket["cid"])
            ticket = dict(ticket, inline_evidence=True)
    return ticket


def dispatch(request, data, endpoint, path_id=None):
    svc = request.app.state.runs
    who = request.state.who
    ext = data.get("harness", {})
    require(isinstance(ext, dict), param="harness")
    headers = request.headers
    previous = data.get("previous_response_id")
    conversation = data.get("conversation")
    session_mode = headers.get("x-harness-session-mode")
    interaction_mode = headers.get("x-harness-interaction-mode")
    if interaction_mode:
        require(
            "conversation" not in data
            and "previous_response_id" not in data
            and "conversation_id" not in ext
            and "x-harness-conversation-id" not in headers,
            400,
            "invalid_interaction_mode",
            "Send history or the original tool call without a conversation binding.",
            "X-Harness-Interaction-Mode",
        )
    if session_mode:
        require(
            not path_id
            and "conversation" not in data
            and "previous_response_id" not in data
            and "conversation_id" not in ext
            and "x-harness-conversation-id" not in headers,
            400,
            "invalid_session_mode",
            "Start a fresh conversation for each visual request.",
            "X-Harness-Session-Mode",
        )
    if isinstance(conversation, dict):
        conversation = conversation.get("id")
    require(not (previous and conversation), param="conversation")
    parent = None
    if previous:
        require(isinstance(previous, str))
        parent, _ = svc.db.output(previous, who.owner)
        svc.db.conversation_for(who, parent)
        latest = svc.db.sql(
            "SELECT id FROM outputs WHERE cid=? ORDER BY rowid DESC LIMIT 1", parent
        ).fetchone()
        require(
            latest and latest[0] == previous,
            409,
            "stale_response",
            "Previous response is no longer current.",
        )
    cid = one(
        [
            path_id,
            conversation,
            parent,
            ext.get("conversation_id"),
            headers.get("x-harness-conversation-id"),
        ],
        "conversation",
    )
    if cid:
        svc.db.conversation_for(who, cid)
    require(type(data.get("stream", False)) is bool, param="stream")
    common = {"model", "stream", "harness"}
    search = None
    history = []
    refs = {}
    images = []
    if endpoint == "images":
        fields(data, common | {"prompt", "quality", "background", "size", "output_format", "n"})
        for field, allowed in {
            "n": [1],
            "quality": ["auto"],
            "background": ["opaque"],
            "size": ["1024x1024", "auto"],
            "output_format": ["png"],
            "stream": [False],
        }.items():
            require(
                data.get(field, allowed[0]) in allowed
                and type(data.get(field, allowed[0])) is type(allowed[0]),
                400,
                "unsupported_parameter",
                "Unsupported image option.",
                field,
            )
        fields(ext, {"underlying_model", "reasoning_effort", "conversation_id", "adapter"})
        prompt = data.get("prompt")
    else:
        if endpoint == "responses" and "reasoning_summary" in ext:
            require(
                isinstance(data.get("reasoning"), dict) and "summary" in data["reasoning"],
                400,
                "unsupported_parameter",
                "Use reasoning.summary for Responses.",
                "harness.reasoning_summary",
            )
        search = normalize_search(data, who, endpoint, stateless=interaction_mode == "stateless")
        validate_tools(data, endpoint, chatbot=who.policy.chatbot or search.chatbot)
        normal = (
            {
                "messages",
                "reasoning_effort",
                "max_tokens",
                "max_completion_tokens",
                "response_format",
                "n",
                "stream_options",
            }
            if endpoint == "chat"
            else {
                "input",
                "instructions",
                "reasoning",
                "previous_response_id",
                "conversation",
                "store",
                "text",
                "max_output_tokens",
            }
        )
        if path_id:
            normal.update(
                {
                    "mode",
                    "plan_id",
                    "plan_revision",
                    "expected_conversation_version",
                    "goal_confirmation",
                    "client_turn",
                }
            )
        fields(data, common | normal | {"tools", "tool_choice"})
        require(data.get("store", True) is True and data.get("n", 1) == 1, param="store")
        require(isinstance(data.get("instructions", ""), str), param="instructions")
        if "stream_options" in data:
            fields(data["stream_options"], {"include_usage"})
            require(
                type(data["stream_options"].get("include_usage", False)) is bool, param="stream_options"
            )
        limit_key = "max_completion_tokens" if endpoint == "chat" else "max_output_tokens"
        if limit_key in data:
            require("max_tokens" not in data, param=limit_key)
            data["max_tokens"] = data.pop(limit_key)
        data["_schema"] = response_contract(data, endpoint)
        if "max_tokens" in data:
            require(type(data["max_tokens"]) is int and 0 < data["max_tokens"] <= 65536, param="max_tokens")
        vals = data.get("messages" if endpoint == "chat" else "input")
        if isinstance(vals, str) and endpoint != "chat":
            vals = [{"role": "user", "content": vals}]
        require(isinstance(vals, list) and 0 < len(vals) <= 1000, param="messages")
        require(all(isinstance(v, dict) for v in vals))
        last = next((x for x in reversed(vals) if x.get("role") not in ("system", "developer")), None)
        if last and (last.get("role") == "tool" or last.get("type") == "function_call_output"):
            require(
                not session_mode, 400, "invalid_session_mode", "Omit the session header on continuations."
            )
            iid = last.get("tool_call_id", last.get("call_id"))
            require(isinstance(iid, str))
            i = svc.db.interaction(iid, who.owner)
            svc.db.conversation_for(who, i["conversation_id"])
            require(
                i["kind"] == "client_tool" and cid in (None, i["conversation_id"]),
                409,
                "unexpected_call",
                "Unexpected tool response.",
            )
            r = svc.db.run(i["run_id"], who.owner)
            require(r["endpoint"] == endpoint, 409, "unexpected_call", "Use the original endpoint.")
            if endpoint == "chat":
                declarations = [
                    call
                    for item in vals
                    if item.get("role") == "assistant" and isinstance(item.get("tool_calls"), list)
                    for call in item["tool_calls"]
                    if isinstance(call, dict) and call.get("id") == iid
                ]
                require(
                    len(declarations) == 1,
                    409,
                    "unexpected_call",
                    "Include the original assistant tool call.",
                )
                declared = declarations[0].get("function")
                require(
                    isinstance(declared, dict)
                    and declared.get("name") == i["name"]
                    and isinstance(declared.get("arguments"), str)
                    and parse(declared["arguments"]) == i["arguments"],
                    409,
                    "unexpected_call",
                    "Tool call changed.",
                )
            disable_search = check_search_continuation(svc, who, r, search, data.get("tools") == [])
            validate_continuation(request, data, r)
            require(
                svc.router.canonical(data.get("model", r["model"])) == r["model"],
                409,
                "route_changed",
                "Tool result must use the original model.",
            )
            return svc.reply(
                who,
                iid,
                {
                    "result": last.get("content", last.get("output")),
                    "finish_tools": data.get("tools") == [],
                },
                None,
                None,
                disable_search=disable_search,
            )
        require(last and last.get("role") == "user", param="messages")
        instructions = []
        for item in vals:
            role = item.get("role")
            if role in ("system", "developer"):
                instructions.append(msg(item.get("content"), refs))
            elif role in ("user", "assistant"):
                history.append(
                    dict(
                        role=role, content=msg(item.get("content"), refs, images if item is last else None)
                    )
                )
            elif role == "tool" and search.chatbot:
                raise Fault(409, "stale_tool_call", "Unbound tool history.")
            else:
                raise Fault(400, "invalid_role", "Unsupported message role.", "role")
        prompt = history.pop()["content"]
        data["_images"] = images
        if instructions:
            data["instructions"] = "\n".join(instructions + [data.get("instructions", "")])
        if (
            cid
            and not history
            and not prompt.startswith("/")
            and not (ext.keys() - {"reasoning_summary"})
            and not path_id
        ):
            waiting = svc.db.pending(cid)
            if waiting and waiting[0]["status"] == "awaiting_input":
                i = svc.db.interaction(waiting[0]["interaction_id"], who.owner)
                if i["kind"] == "question" and len(i["questions"]) == 1:
                    require(
                        waiting[0]["endpoint"] == endpoint,
                        409,
                        "wrong_endpoint",
                        "Use the original endpoint or the interaction API.",
                    )
                    check_search_continuation(svc, who, waiting[0], search, False)
                    validate_continuation(request, data, waiting[0])
                    require(
                        svc.router.canonical(data.get("model", waiting[0]["model"])) == waiting[0]["model"],
                        409,
                        "route_changed",
                        "Use the original model.",
                    )
                    return svc.reply(
                        who, i["id"], {"answers": {i["questions"][0]["id"]: prompt}}, None, None
                    )
    require(isinstance(prompt, str) and prompt.strip(), param="prompt" if endpoint == "images" else "input")
    attachments = ext.get("attachments", [])
    require(isinstance(attachments, list) and len(attachments) <= 64, param="attachments")
    for ref in attachments:
        require(isinstance(ref, dict) and isinstance(ref.get("file_id"), str))
        refs[ref["file_id"]] = ref
    if data.get("tools"):
        c = svc.db.conv(cid, who.owner) if cid else {}
        setting = svc.router.settings(
            who, data, endpoint, c.get("model"), headers.get("x-harness-underlying-model")
        )
        require(
            svc.cfg.harnesses[setting["adapter"]].allow_client_tools,
            403,
            "tool_not_authorized",
            "Client functions are disabled by policy.",
            "tools",
        )
        require(
            "client_tools" in svc.router.registry.features(setting["model"]),
            400,
            "unsupported_tools",
            "Client tool bridge is unavailable.",
            "tools",
        )
    return svc.admit(
        who,
        data,
        endpoint,
        cid,
        None,
        headers.get("x-harness-underlying-model"),
        history,
        prompt,
        list(refs.values()),
        version(request, data.get("expected_conversation_version")),
        getattr(request.state, "prepared", None),
        search=search,
        session_mode=session_mode,
        interaction_mode=interaction_mode,
    )


def check_search_continuation(svc, who, run, search, finish):
    if not search.explicit:
        return False
    policy = run.get("search_policy", {})
    if search.mode == "disabled" and finish:
        return True
    require(
        search.mode == "disabled" or policy.get("execution"),
        409,
        "search_policy_locked",
        "A continuation cannot grant search access.",
    )
    current = resolve_search(svc.router, who, search, run, run["mode"])
    require(
        current.mode == policy.get("mode", "disabled")
        and current.builtin == policy.get("builtin", False)
        and current.include_sources == policy.get("include_sources", False),
        409,
        "search_policy_locked",
        "Continue with the original search settings.",
    )
    return False


def validate_continuation(request, data, run):
    ext = data.get("harness", {})
    fields(
        ext,
        {"adapter", "conversation_id", "underlying_model", "reasoning_effort", "reasoning_summary"},
        "harness.",
    )
    reasoning = data.get("reasoning", {})
    fields(reasoning, {"effort", "summary"}, "reasoning.")
    summary = requested_summary(ext, reasoning)
    if summary is not None:
        request.state.who.need("settings:override_summary")
        require(request.app.state.runs.cfg.codex_reasoning.allow_summary_override, 403, "override_denied")
    selected = one(
        [ext.get("underlying_model"), request.headers.get("x-harness-underlying-model")], "underlying_model"
    )
    effort = one(
        [
            ext.get("reasoning_effort"),
            data.get("reasoning_effort"),
            data.get("reasoning", {}).get("effort"),
        ],
        "reasoning_effort",
    )
    require(
        request.headers.get("x-harness-interaction-mode") == run.get("interaction_mode")
        and selected in (None, run["effective"]["underlying_model"])
        and effort in (None, run["effective"]["reasoning_effort"])
        and summary in (None, run["effective"].get("reasoning_summary"))
        and ext.get("adapter", run["adapter"]) == run["adapter"]
        and not data.get("_images")
        and (data.get("_schema") is None or data["_schema"] == run.get("response_schema"))
        and data.get("max_tokens", run.get("max_tokens")) == run.get("max_tokens")
        and data.get("tools", run["tools"]) in (run["tools"], []),
        409,
        "settings_changed",
        "Continuation must use the pinned run settings.",
    )


def ticket_headers(ticket):
    headers = {}
    if ticket.get("session_mode"):
        headers["X-Harness-Session-Mode"] = ticket["session_mode"]
    if policy := ticket.get("web_search"):
        for key in ("mode", "execution", "usage", "observability", "reason"):
            headers["X-Harness-Web-Search-" + key.title()] = policy.get(key) or "none"
    return {
        **headers,
        "X-Harness-Conversation-Id": ticket["cid"],
        "X-Harness-Run-Id": ticket["rid"],
        "X-Harness-Conversation-Version": str(ticket.get("revision", 0)),
    }


async def wait_for_exchange(request, ticket, endpoint, *, follow_run=False):
    svc = request.app.state.runs
    who = request.state.who
    db = svc.db
    seconds = svc.cfg.limits.image if endpoint == "images" else svc.cfg.limits.wait
    deadline = time.monotonic() + seconds
    offset = ticket["cursor"]
    while True:
        current = svc.auth.current(who.kid)
        if ticket.get("include_sources"):
            current.need("search:sources:read")
        events = db.events(ticket["cid"], offset)
        # Read terminal state before yielding. A slow SSE consumer can suspend this
        # loop while the worker commits another page and its final output together.
        if len(events) < 100:
            row = db.sql("SELECT data FROM outputs WHERE id=?", ticket["oid"]).fetchone()
            if not row:
                run = db.run(ticket["rid"], who.owner)
        for event in events:
            if follow_run:
                require(
                    event["id"] == offset + 1,
                    410,
                    "replay_gap",
                    "Reload the conversation to recover its output.",
                )
            offset = event["id"]
            if (
                ticket.get("inline_evidence")
                and event["run_id"] == ticket["rid"]
                and event["data"].get("output_id") == ticket["oid"]
                and event["type"].startswith(PUBLIC_EVENTS)
            ):
                viewer = svc.auth.current(who.kid)
                viewer.need("conversations:read", "search:sources:read")
                svc.steering.readable(viewer, ticket["rid"], ticket["cid"])
                project(db, viewer, event)
                yield "evidence", event
            if (
                ticket.get("builtin")
                and event["data"].get("output_id") == ticket["oid"]
                and event["type"] in ("web_search.started", "web_search.searching", "web_search.completed")
            ):
                yield event["type"], event["data"]
            if event["data"].get("output_id") == ticket["oid"]:
                if event["type"] == "activity.delta":
                    yield "activity", event["data"]
                elif event["type"] == "activity.summary_done":
                    yield "summary_done", event["data"]["item_id"]
                elif event["type"] == "text.delta":
                    yield "text", event["data"]["text"]
        if len(events) == 100:
            continue
        if row:
            # Join cleanup for the matching worker even on an unmarked image
            # request. A replay cannot close a later run in this conversation.
            await svc.sessions.finish_visual(ticket["cid"], ticket["rid"])
            result = json.loads(row[0])
            if endpoint == "images":
                data = svc.files.read(svc.files.row(who.owner, result["file_id"], ticket["cid"]))
                result = {
                    "created": result["created"],
                    "data": [{"b64_json": base64.b64encode(data).decode()}],
                }
            yield "result", result
            return
        if run["status"] in ("failed", "cancelled"):
            await svc.sessions.finish_visual(ticket["cid"], ticket["rid"])
        if "error" in run:
            raise Fault(**run["error"])
        if run["status"] in ("interrupted", "cancelled", "paused"):
            raise Fault(409, run["status"], "Inspect run status before continuing.")
        # The active worker enforces the remaining mode and owner execution budget.
        if time.monotonic() >= deadline and not (follow_run and run["status"] == "running"):
            raise Fault(504, "wait_timeout", "Check the existing run before retrying.")
        if follow_run:
            yield "idle", time.monotonic()
        await asyncio.sleep(0.025)


class SummaryStream:
    """Reconstruct standard items from persisted deltas in the shared output index space."""

    def __init__(self, packet, indexes):
        self.packet = packet
        self.indexes = indexes
        self.items = {}
        self.closed = set()

    def finish_part(self, iid):
        item = self.items[iid]
        index = len(item["summary"]) - 1
        part = item["summary"][index]
        part["text"] = "".join(part["text"])
        position = dict(item_id=iid, output_index=self.indexes[iid], summary_index=index)
        yield self.packet("response.reasoning_summary_text.done", text=part["text"], **position)
        yield self.packet("response.reasoning_summary_part.done", part=part, **position)

    def delta(self, activity):
        iid = activity["item_id"]
        index = activity["response_summary_index"]
        if iid not in self.items:
            self.indexes[iid] = len(self.indexes)
            self.items[iid] = dict(id=iid, type="reasoning", summary=[])
            yield self.packet(
                "response.output_item.added", output_index=self.indexes[iid], item=self.items[iid]
            )
        parts = self.items[iid]["summary"]
        position = dict(item_id=iid, output_index=self.indexes[iid], summary_index=index)
        if index == len(parts):
            if parts:
                yield from self.finish_part(iid)
            yield self.packet(
                "response.reasoning_summary_part.added", part=dict(type="summary_text", text=""), **position
            )
            parts.append(dict(type="summary_text", text=[]))
        require(
            iid not in self.closed and index == len(parts) - 1,
            410,
            "replay_gap",
            "Fetch the stored response.",
        )
        text = activity["text"][activity["prefix_length"] :]
        parts[index]["text"].append(text)
        yield self.packet("response.reasoning_summary_text.delta", delta=text, **position)

    def finish(self, only=None):
        for iid in [only] if only else self.items:
            if iid in self.items and iid not in self.closed:
                item = self.items[iid]
                yield from self.finish_part(iid)
                yield self.packet("response.output_item.done", output_index=self.indexes[iid], item=item)
                self.closed.add(iid)


async def stream(request, ticket, endpoint):
    r = request.app.state.runs.db.run(ticket["rid"])
    seq = 0
    enhanced = "reasoning_summary" in r["effective"]
    standard = responses_summaries(r)
    svc = request.app.state.runs
    heartbeat = svc.cfg.heartbeat_seconds
    follow = enhanced or "text_idle_seconds" in ticket
    observed = 0
    last_notice = time.monotonic()
    flush_pending = False
    buffered = enhanced and (ticket.get("web_search") or {}).get("mode") != "live"

    def packet(name, /, **kwargs):
        nonlocal seq
        seq += 1
        return (
            "event: " + name + "\ndata: " + encode(dict(type=name, sequence_number=seq, **kwargs)) + "\n\n"
        )

    def chunk(delta, finish=None, *, evidence=None):
        return (
            "data: "
            + encode(
                dict(
                    id=ticket["oid"],
                    object="chat.completion.chunk",
                    model=r["model"],
                    created=int(r["created_at"]),
                    choices=[dict(index=0, delta=delta, finish_reason=finish)],
                    **({"harness": {"event": evidence}} if evidence is not None else {}),
                )
            )
            + "\n\n"
        )

    sent = ""
    if endpoint == "chat":
        yield chunk({"role": "assistant"})
    else:
        mid = "msg_" + ticket["oid"].split("_", 1)[1]
        item = dict(type="message", role="assistant", id=mid, content=[], status="in_progress")
        base = dict(
            id=ticket["oid"],
            object="response",
            model=r["model"],
            created_at=int(r["created_at"]),
            status="in_progress",
            output=[],
        )
        yield packet("response.created", response=base)
        yield packet("response.in_progress", response=base)
        text_started = False
        indexes = {}
        summaries = SummaryStream(packet, indexes)
        message_index = 0
    last_frame = time.monotonic()
    try:
        async for kind, value in wait_for_exchange(request, ticket, endpoint, follow_run=follow):
            if kind == "idle":
                progress = svc.streams.get(ticket["oid"])
                # Coalesce native tokens, keeping short replies byte-identical on replay.
                if progress and progress.sequence > observed and value - last_notice >= 0.2:
                    last_notice = value
                    observed = progress.sequence
                    yield f": harness-progress {observed}\n\n"
                if flush_pending and value - last_frame >= 0.125:
                    yield chunk({})
                    flush_pending = False
                    last_frame = value
                elif value - last_frame >= heartbeat:
                    yield ": keepalive\n\n"
                    last_frame = value
                continue
            if kind == "evidence":
                if flush_pending:
                    yield chunk({})
                    flush_pending = False
                last_frame = time.monotonic()
                yield chunk({}, evidence=value)
                continue
            if kind.startswith("web_search.") and endpoint == "responses":
                last_frame = time.monotonic()
                sid = value["search_id"]
                if sid not in indexes:
                    indexes[sid] = len(indexes)
                    yield packet(
                        "response.output_item.added",
                        output_index=indexes[sid],
                        item=dict(id=sid, type="web_search_call", status="in_progress"),
                    )
                position = dict(item_id=sid, output_index=indexes[sid])
                message_index = len(indexes)
                if kind == "web_search.started":
                    yield packet("response.web_search_call.in_progress", **position)
                elif kind == "web_search.searching":
                    yield packet("response.web_search_call.searching", **position)
                elif value["status"] == "verified":
                    yield packet("response.web_search_call.completed", **position)
                    action = {"type": "search"}
                    if ticket.get("include_sources"):
                        action["sources"] = [
                            dict(type="url", url=row[0])
                            for row in request.app.state.runs.db.sql(
                                """SELECT s.url FROM search_action_sources e JOIN search_sources s ON s.id=e.source_id
                               WHERE e.action_id=? AND e.relation='discovered' ORDER BY e.seq""",
                                sid,
                            )
                        ]
                    yield packet(
                        "response.output_item.done",
                        output_index=indexes[sid],
                        item=dict(id=sid, type="web_search_call", status="completed", action=action),
                    )
                continue
            if kind == "summary_done":
                if standard:
                    for frame in summaries.finish(value):
                        yield frame
                continue
            if kind == "activity":
                if endpoint == "chat":
                    yield chunk({"reasoning_content": value["text"]})
                    flush_pending = buffered
                elif standard and value.get("source") == "reasoning_summary":
                    for frame in summaries.delta(value):
                        yield frame
                    message_index = len(indexes)
                elif request.headers.get("x-harness-activity") == "true":
                    yield packet(
                        "harness.activity.delta",
                        delta=value["text"],
                        **({"source": value["source"]} if "source" in value else {}),
                    )
                else:
                    continue
                last_frame = time.monotonic()
                continue
            if standard:
                for frame in summaries.finish():
                    yield frame
            flush_pending = False
            last_frame = time.monotonic()
            if kind == "text":
                delta = value
            else:
                result = value
                if endpoint == "responses":
                    # Expired events cannot be replayed as fresh search telemetry.
                    require(
                        message_index < len(result["output"])
                        and all(
                            result["output"][indexes[iid]] == item for iid, item in summaries.items.items()
                        )
                        and result["output"][message_index]["type"] in ("message", "function_call"),
                        410,
                        "replay_gap",
                        "Fetch the stored response to recover its output.",
                    )
                    if result["output"][message_index]["type"] == "function_call":
                        break
                final = (
                    (result["choices"][0]["message"]["content"] or "")
                    if endpoint == "chat"
                    else result["output"][message_index]["content"][0]["text"]
                )
                delta = final[len(sent) :]
            if endpoint == "responses" and not text_started:
                text_started = True
                yield packet("response.output_item.added", output_index=message_index, item=item)
                yield packet(
                    "response.content_part.added",
                    item_id=mid,
                    content_index=0,
                    output_index=message_index,
                    part={"type": "output_text", "text": "", "annotations": []},
                )
            if delta:
                sent += delta
                if endpoint == "chat":
                    yield chunk({"content": delta})
                else:
                    yield packet(
                        "response.output_text.delta",
                        item_id=mid,
                        content_index=0,
                        output_index=message_index,
                        delta=delta,
                        logprobs=[],
                    )
        if endpoint == "chat":
            choice = result["choices"][0]
            for index, call in enumerate(choice["message"].get("tool_calls", [])):
                yield chunk({"tool_calls": [dict(call, index=index)]})
            if choice["message"].get("annotations"):
                yield chunk({"annotations": choice["message"]["annotations"]})
            yield chunk({}, choice["finish_reason"])
            if r.get("include_usage") and result.get("usage"):
                yield (
                    "data: "
                    + encode(
                        dict(
                            id=ticket["oid"],
                            object="chat.completion.chunk",
                            model=r["model"],
                            created=result["created"],
                            choices=[],
                            usage=result["usage"],
                        )
                    )
                    + "\n\n"
                )
            yield "data: [DONE]\n\n"
        else:
            for index, call in enumerate(result["output"]):
                if call["type"] != "function_call":
                    continue
                yield packet(
                    "response.output_item.added",
                    output_index=index,
                    item=dict(call, arguments="", status="in_progress"),
                )
                yield packet(
                    "response.function_call_arguments.delta",
                    item_id=call["id"],
                    output_index=index,
                    delta=call["arguments"],
                )
                yield packet(
                    "response.function_call_arguments.done",
                    item_id=call["id"],
                    output_index=index,
                    arguments=call["arguments"],
                    name=call["name"],
                )
                yield packet("response.output_item.done", output_index=index, item=call)
            item = result["output"][message_index]
            if item["type"] == "function_call":
                yield packet("response.completed", response=result)
                return
            for i, annotation in enumerate(item["content"][0]["annotations"]):
                yield packet(
                    "response.output_text.annotation.added",
                    output_index=message_index,
                    item_id=mid,
                    content_index=0,
                    annotation_index=i,
                    annotation=annotation,
                )
            yield packet(
                "response.output_text.done",
                item_id=mid,
                output_index=message_index,
                content_index=0,
                text=final,
                logprobs=[],
            )
            yield packet(
                "response.content_part.done",
                item_id=mid,
                output_index=message_index,
                content_index=0,
                part=item["content"][0],
            )
            yield packet("response.output_item.done", output_index=message_index, item=item)
            yield packet("response." + result["status"], response=result)
    except Fault as e:
        error = e.body()
        if e.code == "text_idle_timeout" and "text_idle_seconds" in ticket:
            error["error"]["timeout_seconds"] = ticket["text_idle_seconds"]
        if endpoint == "chat":
            yield "data: " + encode(error) + "\n\n"
        else:
            yield packet("response.failed", response=dict(base, status="failed", error=error["error"]))


class TextResponse(StreamingResponse):
    """Count the listener for the ASGI send lifetime, including a blocked body write."""

    def __init__(self, service, oid, *args, **kwargs):
        self.service, self.oid = service, oid
        super().__init__(*args, **kwargs)

    async def __call__(self, scope, receive, send):
        streams = self.service.streams
        stream = streams.setdefault(self.oid, TextStream())
        try:
            with stream.listen():
                await super().__call__(scope, receive, send)
        finally:
            if not stream.listeners and not stream.timer:
                streams.pop(self.oid, None)


async def invoke(request, endpoint):
    data = await body(request)
    ticket = await submit(request, data, endpoint)
    headers = ticket_headers(ticket)
    if data.get("stream"):
        body_stream = stream(request, ticket, endpoint)
        if "text_idle_seconds" in ticket:
            return TextResponse(
                request.app.state.runs,
                ticket["oid"],
                body_stream,
                media_type="text/event-stream",
                headers=headers,
            )
        return StreamingResponse(body_stream, media_type="text/event-stream", headers=headers)
    try:
        async for kind, result in wait_for_exchange(request, ticket, endpoint):
            if kind == "result":
                return JSONResponse(result, headers=headers)
    except Fault as e:
        return JSONResponse(e.body(), status_code=e.status, headers=headers)


@router.post("/chat/completions")
async def chat(request: Request):
    return await invoke(request, "chat")


@router.post("/responses")
async def responses(request: Request):
    return await invoke(request, "responses")


@router.post("/images/generations")
async def images(request: Request):
    return await invoke(request, "images")


@router.post("/images/edits")
async def edits():
    raise Fault(400, "unsupported_endpoint", "Image editing unavailable.")


@router.get("/responses/{oid}")
async def response(oid: str, request: Request):
    who = request.state.who
    who.need("conversations:read")
    require(oid.startswith("resp_"), 404, "not_found", "Response not found.")
    db = request.app.state.runs.db
    cid, result = db.output(oid, who.owner)
    db.conversation_for(who, cid)
    if any("sources" in item.get("action", {}) for item in result.get("output", [])):
        who.need("search:sources:read")
    return result


@router.post("/harness/conversations/{cid}/runs", status_code=202)
async def new_run(cid: str, request: Request):
    data = await body(request)
    ticket = await submit(request, data, "responses", cid)
    return JSONResponse(
        public_run(request.app.state.runs.db.run(ticket["rid"])),
        status_code=202,
        headers=ticket_headers(ticket),
    )
