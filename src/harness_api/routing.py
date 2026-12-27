from dataclasses import asdict

from .adapters.steering import SCOPES
from .adapters.tools import managed_tools
from .common import Fault, fields, require
from .config import CODEX, CODEX_DEFAULT_IMAGE, IMAGE, ROUTES
from .search.policy import describe
from .search.registry import SearchRegistry


def one(values, param):
    present = [x for x in values if x is not None]
    require(
        all(isinstance(x, str) and 0 < len(x) < 256 for x in present) and len(set(present)) <= 1,
        400,
        "conflicting_settings",
        "Invalid or conflicting values.",
        param,
    )
    return present[0] if present else None


class Router:
    def __init__(self, settings, registry):
        self.cfg = settings
        self.registry = registry
        self.search = SearchRegistry(registry)

    def resolve_alias(self, model):
        if model == CODEX_DEFAULT_IMAGE:
            # Do not advertise a generator solely because it was requested during setup.
            report = self.registry.reports.get(IMAGE, {})
            if report.get("image_generator") == model and self.registry.available(IMAGE):
                return IMAGE
            return model
        return self.cfg.aliases.get(model, model)

    def canonical(self, model):
        require(isinstance(model, str), param="model")
        model = self.resolve_alias(model)
        require(model in ROUTES, 400, "unknown_model", "Unknown model.", "model")
        return model

    def allowed(self, who, route):
        return route in who.policy.allowed_routes and self.registry.available(route)

    def routes(self, who):
        return [k for k in ROUTES if self.allowed(who, k)]

    def choices(self, who, route):
        adapter = ROUTES[route]
        h = self.cfg.harnesses[adapter]
        result = {}
        for name, m in h.models.items():
            if name not in who.policy.model_allowlist.get(adapter, h.models):
                continue
            if route == IMAGE and name != h.image_orchestrator:
                continue
            allowed = who.policy.effort_allowlist.get(adapter, m.efforts)
            efforts = [e for e in m.efforts if e in allowed]
            if efforts:
                result[name] = efforts
        return result

    def capabilities(self, who):
        models = []
        executable = {"runs:execute", "conversations:write"} <= who.policy.scopes
        for route in self.routes(who):
            h = self.cfg.harnesses[ROUTES[route]]
            image = route == IMAGE
            features = self.registry.features(route)
            caps = self.registry.steering(route)
            allowed = SCOPES <= who.policy.scopes
            steering = dict(supported=bool(caps), authorized=bool(caps and allowed), native=False, modes=[])
            if caps:
                steering.update(asdict(caps))
                steering.update(
                    modes=[m for m in caps.modes if m != "goal" or who.policy.max_goal_seconds],
                    requires_turn_id=True,
                    requires_idempotency_key=True,
                    max_message_bytes=self.cfg.limits.steering_bytes,
                )
            tools_by_mode = {}
            if route == CODEX and not self.registry.simulation and "runs:execute" in who.policy.scopes:
                for mode in ("normal", "plan", "goal"):
                    if mode == "goal" and not who.policy.max_goal_seconds:
                        continue
                    # Publish eligibility. Actual runs still need supplied images and approved tasks.
                    run = dict(
                        mode=mode,
                        tasks=True,
                        input_images={"files:read", "files:write"} <= who.policy.scopes,
                    )
                    tools_by_mode[mode] = sorted(managed_tools(self.cfg, run, features))
            models.append(
                dict(
                    id=route,
                    adapter=ROUTES[route],
                    transport=self.registry.reports[route].get("transport", "fixture"),
                    available=True,
                    visual_once=executable and route in (CODEX, IMAGE),
                    automatic_cleanup_by_default=image,
                    endpoints=["images.generations"] if image else ["chat.completions", "responses"],
                    default_model=h.image_orchestrator if image else h.default_model,
                    default_effort="provider_default" if image else h.default_reasoning_effort,
                    modes=["image"] if image else ["normal", "plan", "goal"],
                    override_permissions={
                        "model": not image
                        and h.allow_model_override
                        and "settings:override_model" in who.policy.scopes,
                        "reasoning_effort": not image
                        and h.allow_effort_override
                        and "settings:override_effort" in who.policy.scopes,
                    },
                    underlying_models=[
                        dict(
                            id=k,
                            tokenizer=self.registry.reports[route].get("tokenizers", {}).get(k),
                            efforts=v,
                            web_search=describe(self, who, route, k, v),
                            default_effort=h.models[k].default_effort or h.default_reasoning_effort,
                        )
                        for k, v in self.choices(who, route).items()
                    ],
                    features=features,
                    steering=steering,
                    web_search=describe(
                        self, who, route, h.default_model, self.choices(who, route).get(h.default_model, [])
                    ),
                    managed_tools=tools_by_mode,
                    input_modalities=["text", "image"]
                    if "image_input" in features and {"files:read", "files:write"} <= who.policy.scopes
                    else ["text"],
                    output_formats=["png"] if image else ["text", "json_object", "json_schema"],
                    goal_verification=None
                    if image or not who.policy.max_goal_seconds
                    else "configured"
                    if self.cfg.goal_checks
                    else "reviewed_plan",
                )
            )
        return dict(
            execution_profile=self.cfg.execution_profile,
            session_idle_timeout_seconds=self.cfg.session_idle_timeout_seconds,
            session_management=dict(
                visual_once=any(m["visual_once"] for m in models),
                request_header="X-Harness-Session-Mode",
                request_value="visual-once",
                automatic_cleanup=True,
                fresh_conversation_required=True,
                max_sessions=self.cfg.limits.sessions,
                reserved_visual_sessions=self.cfg.limits.reserved_visual_sessions,
                max_concurrent_runs=self.cfg.limits.concurrent,
            ),
            models=models,
            simulation=self.registry.simulation,
        )

    def settings(self, who, body, endpoint, bound=None, header=None):
        ext = body.get("harness", {})
        fields(
            ext,
            {"adapter", "reasoning_effort", "underlying_model", "mode", "conversation_id", "attachments"},
            "harness.",
        )
        route = self.canonical(body.get("model", bound or self.cfg.defaults[endpoint]))
        image = endpoint == "images"
        if image and route == CODEX:
            route = IMAGE
        require(
            image == (route == IMAGE),
            400,
            "incompatible_endpoint",
            "Model is incompatible with this endpoint.",
            "model",
        )
        require(
            not bound or route == bound, 409, "migration_required", "Migrate the conversation explicitly."
        )
        require(route in who.policy.allowed_routes, 403, "forbidden", "Route is not permitted.")
        require(
            self.registry.available(route),
            503,
            "adapter_unavailable",
            "Run harness-admin doctor to check this adapter.",
            "model",
        )
        adapter = ROUTES[route]
        require(ext.get("adapter", adapter) == adapter, param="harness.adapter")
        h = self.cfg.harnesses[adapter]
        reasoning = body.get("reasoning", {})
        fields(reasoning, {"effort"}, "reasoning.")
        model = one([ext.get("underlying_model"), header], "harness.underlying_model")
        effort = one(
            [body.get("reasoning_effort"), reasoning.get("effort"), ext.get("reasoning_effort")],
            "reasoning_effort",
        )
        if image:
            require(
                not model and not effort, 400, "unsupported_override", "Image overrides are unavailable."
            )
        if model:
            who.need("settings:override_model")
            require(h.allow_model_override, 403, "override_denied", "Model override disabled.")
        if effort:
            who.need("settings:override_effort")
            require(h.allow_effort_override, 403, "override_denied", "Effort override disabled.")
        effective = model or (h.image_orchestrator if image else h.default_model)
        require(
            effective in h.models,
            400,
            "invalid_model",
            "Unsupported underlying model.",
            "harness.underlying_model",
        )
        m = h.models[effective]
        chosen = "provider_default" if image else effort or m.default_effort or h.default_reasoning_effort
        require(
            chosen in m.efforts,
            400,
            "unsupported_reasoning_effort",
            "Effort is unsupported for this model.",
            "reasoning_effort",
        )
        require(
            chosen in self.choices(who, route).get(effective, []),
            403,
            "forbidden",
            "Key cannot use this model and effort.",
        )
        return dict(
            model=route,
            adapter=adapter,
            requested=dict(underlying_model=model, reasoning_effort=effort),
            effective=dict(underlying_model=effective, reasoning_effort=chosen),
            sources=dict(
                underlying_model="request" if model else "configuration",
                reasoning_effort="request"
                if effort
                else "model"
                if m.default_effort and not image
                else "configuration",
            ),
            provider_confirmed=False,
        )

    def revalidate(self, who, r):
        who.need("runs:execute")
        check = self.settings(who, {"model": r["model"], "harness": r["requested"]}, r["endpoint"])
        if check["effective"] != r["effective"]:
            # Pinned defaults may outlive a config update only while still authorized.
            e = r["effective"]
            if e["reasoning_effort"] not in self.choices(who, r["model"]).get(e["underlying_model"], []):
                raise Fault(409, "settings_changed", "Pinned settings require review.")
