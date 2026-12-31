"""Consume server declarations before validating the remaining client functions."""

from ..common import Fault, encode, fields, require
from .models import SearchRequest

SCHEMAS = {
    "web_search": ({"query": {"type": "string"}}, "query"),
    "read_url": (
        {
            "url": {"type": "string"},
            "find": {"type": "string", "maxLength": 200},
            "offset": {"type": "integer", "minimum": 0},
        },
        "url",
    ),
}
CLIENT_SCHEMAS = {
    "document_search": ({"query": {"type": "string"}}, "query"),
    "document_read": ({"file_id": {"type": "string"}, "location": {"type": "string"}}, "file_id"),
    "python_analysis": (
        {
            "code": {"type": "string"},
            "file_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
        },
        "code",
    ),
}
WEB_NAMES = set(SCHEMAS)
BUNDLE = WEB_NAMES | CLIENT_SCHEMAS.keys()


def validate_chatbot_function(function, schemas):
    name = function["name"]
    require(name in schemas, 400, "invalid_tool", "Tool is outside chatbot policy.", "tools")
    props, key = schemas[name]
    require(
        isinstance(function.get("description", ""), str)
        and encode(function.get("parameters"))
        == encode(dict(type="object", properties=props, required=[key], additionalProperties=False)),
        400,
        "invalid_tool",
        "Invalid chatbot function schema.",
        "tools",
    )


def _bundle(tools, chatbot, native, stateless):
    functions = {}
    for tool in tools:
        require(isinstance(tool, dict), param="tools")
        f = tool.get("function", tool)
        require(isinstance(f, dict) and isinstance(f.get("name"), str), param="tools")
        name = f["name"]
        require(name not in functions, param="tools")
        functions[name] = f
    if not WEB_NAMES.intersection(functions):
        return False
    if set(functions) == {"read_url"}:
        raise Fault(501, "url_read_unsupported", "Independent URL reading is unavailable.", "tools")
    require(
        chatbot
        and native
        and (set(functions) == BUNDLE or (stateless and set(functions) == WEB_NAMES | {"python_analysis"})),
        400,
        "search_conflict",
        "Use server search or the supported chatbot research declarations.",
        "tools",
    )
    for tool in tools:
        require(set(tool) == {"type", "function"} and tool["type"] == "function", param="tools")
    for name in SCHEMAS:
        f = functions[name]
        fields(f, {"name", "description", "parameters"})
        validate_chatbot_function(f, SCHEMAS)
    return True


def normalize_search(data, who, endpoint, *, stateless=False):
    extension = data.get("harness", {})
    explicit = "web_search" in extension
    opt = extension.pop("web_search", {})
    fields(opt, {"mode", "execution", "usage"}, "harness.web_search.")
    mode = opt.get("mode")
    usage = opt.get("usage", "auto")
    execution = opt.get("execution")
    require(
        ("mode" not in opt or mode in ("disabled", "cached", "live"))
        and usage in ("auto", "required")
        and ("execution" not in opt or execution in ("native", "managed", "client")),
        400,
        "invalid_search_settings",
        "Invalid search settings.",
        "harness.web_search",
    )
    require(execution != "client", 400, "client_search_unsupported", "Search runs on the server.")
    signals = []
    # A plain application request keeps its installation default. Only the
    # chatbot wire format opts into the document-only default and tool checks.
    chatbot_fields = bool(data.keys() & {"params", "features", "tool_ids"})
    chatbot = endpoint == "chat" and (who.policy.chatbot or (who.application and chatbot_fields))
    native = data.get("params") == {"function_calling": "native"}
    disabled = mode == "disabled"
    if chatbot:
        require(
            data.pop("params", {"function_calling": "native"}) == {"function_calling": "native"},
            400,
            "unsupported_parameter",
            "Only native function calling is supported.",
            "params",
        )
        ids = data.pop("tool_ids", [])
        require(ids in ([], ["server:websearch"]), param="tool_ids")
        if ids:
            signals.append("server:websearch")
        if "features" in data:
            features = data.pop("features")
            fields(features, {"web_search"}, "features.")
            require(type(features.get("web_search")) is bool, param="features.web_search")
            if features["web_search"]:
                signals.append("features")
            else:
                disabled = True
    raw = data.get("tools", [])
    require(
        isinstance(raw, list) and len(raw) <= 32 and all(isinstance(t, dict) for t in raw), param="tools"
    )
    builtin = False
    include = False
    tools = []
    if endpoint == "responses" and "include" in data:
        inc = data.pop("include")
        require(
            inc in ([], ["web_search_call.action.sources"]),
            400,
            "unsupported_parameter",
            "Unsupported source inclusion.",
            "include",
        )
        include = bool(inc)
    for spec in raw:
        if endpoint == "responses" and spec.get("type") == "web_search":
            require(not builtin, param="tools")
            fields(spec, {"type", "external_web_access"}, "tools.")
            live = spec.get("external_web_access", True)
            require(type(live) is bool, param="external_web_access")
            requested = "live" if live else "cached"
            require(mode in (None, requested), 400, "search_conflict", "Conflicting source modes.")
            mode = requested
            builtin = True
            signals.append("responses")
        else:
            tools.append(spec)
    require(not include or builtin, param="include")
    if endpoint == "chat" and "web_search_options" in data:
        fields(data.pop("web_search_options"), set(), "web_search_options.")
        require("usage" not in opt or usage == "required", 400, "search_conflict", "Conflicting usage.")
        usage = "required"
        signals.append("web_search_options")
    if _bundle(tools, chatbot, native, stateless):
        signals.append("research")
        tools = [t for t in tools if t["function"]["name"] not in WEB_NAMES]
    if chatbot and (who.application or stateless) and tools:
        names = {tool.get("function", tool)["name"] for tool in tools}
        require(
            native and (names == CLIENT_SCHEMAS.keys() or (stateless and names == {"python_analysis"})),
            400,
            "invalid_tool",
            "Use the supported chatbot research tools.",
            "tools",
        )
    if "tools" in data:
        data["tools"] = tools
    choice = data.get("tool_choice", "auto")
    if choice == "none":
        require(not raw, 400, "search_conflict", "tool_choice=none conflicts with declared tools.")
        disabled = True
    elif builtin and (choice == "required" or choice == {"type": "web_search"}):
        require(choice != "required" or not tools, 400, "search_conflict", "Ambiguous required tool.")
        require("usage" not in opt or usage == "required", 400, "search_conflict", "Conflicting usage.")
        usage = "required"
        data["tool_choice"] = "auto"
    require(
        not (disabled and (signals or mode in ("live", "cached"))),
        400,
        "search_conflict",
        "Conflicting search declarations.",
    )
    require(
        not (disabled and usage == "required"),
        400,
        "invalid_search_usage",
        "Required search cannot be disabled.",
    )
    if disabled or (chatbot and not signals and not explicit):
        mode = "disabled"
    return SearchRequest(
        endpoint,
        mode,
        execution,
        usage,
        # A document-only tool result may not silently inherit a live worker.
        explicit or bool(signals) or disabled or (chatbot and chatbot_fields),
        builtin,
        include,
        tuple(signals),
        chatbot=chatbot,
    )
