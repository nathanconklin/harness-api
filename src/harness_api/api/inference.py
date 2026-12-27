import asyncio
import base64
import json
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..common import Fault, encode, fields, parse, require
from ..routing import one
from ..search.evidence import PUBLIC_EVENTS, project
from ..search.normalize import CLIENT_SCHEMAS, normalize_search, validate_chatbot_function
from ..search.policy import resolve_search
from ..services.contracts import response_contract, schema_contract
from ..services.runs import public_run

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
    if inline:
        identity.append("search-evidence")
    if session_mode := request.headers.get("x-harness-session-mode"):
        identity.append(session_mode)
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
    with svc.db.tx():
        ticket, duplicate = svc.db.dedup(
            who.ledger_owner,
            key(request),
            identity,
            lambda: dispatch(request, normalized, endpoint, path_id),
        )
        if duplicate:
            if ticket.get("include_sources"):
                who.need("search:sources:read")
            svc.db.conversation_for(who, ticket["cid"])
            run = svc.db.run(ticket["rid"], who.owner)
            svc.router.revalidate(who, run)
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
        search = normalize_search(data, who, endpoint)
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
            normal.update({"mode", "plan_id", "plan_revision", "expected_conversation_version"})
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
        if cid and not history and not prompt.startswith("/") and not ext and not path_id:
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
    fields(ext, {"adapter", "conversation_id", "underlying_model", "reasoning_effort"}, "harness.")
    fields(data.get("reasoning", {}), {"effort"}, "reasoning.")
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
        selected in (None, run["effective"]["underlying_model"])
        and effort in (None, run["effective"]["reasoning_effort"])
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


async def wait_for_exchange(request, ticket, endpoint):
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
        for event in events:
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
            if event["data"].get("output_id") == ticket["oid"] and event["type"] in (
                "text.delta",
                "activity.delta",
            ):
                yield event["type"].split(".")[0], event["data"]["text"]
        if len(events) == 100:
            continue
        row = db.sql("SELECT data FROM outputs WHERE id=?", ticket["oid"]).fetchone()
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
        run = db.run(ticket["rid"], who.owner)
        if run["status"] in ("failed", "cancelled"):
            await svc.sessions.finish_visual(ticket["cid"], ticket["rid"])
        if "error" in run:
            raise Fault(**run["error"])
        if run["status"] in ("interrupted", "cancelled", "paused"):
            raise Fault(409, run["status"], "Inspect run status before continuing.")
        if time.monotonic() >= deadline:
            raise Fault(504, "wait_timeout", "Check the existing run before retrying.")
        await asyncio.sleep(0.025)


async def stream(request, ticket, endpoint):
    r = request.app.state.runs.db.run(ticket["rid"])
    seq = 0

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
        message_index = 0
    try:
        async for kind, value in wait_for_exchange(request, ticket, endpoint):
            if kind == "evidence":
                yield chunk({}, evidence=value)
                continue
            if kind.startswith("web_search.") and endpoint == "responses":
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
            if kind == "activity":
                if endpoint == "chat":
                    yield chunk({"reasoning_content": value})
                elif request.headers.get("x-harness-activity") == "true":
                    yield packet("harness.activity.delta", delta=value)
                continue
            if kind == "text":
                delta = value
            else:
                result = value
                if endpoint == "responses":
                    # Expired events cannot be replayed as fresh search telemetry.
                    require(
                        message_index < len(result["output"])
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
        if endpoint == "chat":
            yield "data: " + encode(e.body()) + "\n\n"
        else:
            yield packet("response.failed", response=dict(base, status="failed", error=e.body()["error"]))


async def invoke(request, endpoint):
    data = await body(request)
    ticket = await submit(request, data, endpoint)
    headers = ticket_headers(ticket)
    if data.get("stream"):
        return StreamingResponse(
            stream(request, ticket, endpoint), media_type="text/event-stream", headers=headers
        )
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
