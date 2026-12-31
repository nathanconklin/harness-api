from dataclasses import asdict

from .adapters.steering import SCOPES
from .adapters.tools import managed_tools
from .common import Fault, fields, require
from .config import CODEX, CODEX_DEFAULT_IMAGE, IMAGE, ROUTES, SUMMARY_LEVELS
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


def summary_levels(cfg, report, model, effort):
    if not cfg.codex_reasoning.enabled or report.get("transport") != "codex-app-server":
        return {}
    rows = report
    for key in ("reasoning", model, effort):
        rows = rows.get(key)
        if not isinstance(rows, dict):
            return {}
    levels = {
        key: rows[key]
        for key in SUMMARY_LEVELS
        if isinstance(rows.get(key), dict) and rows[key].get("accepted") is True
    }
    return levels if "none" in levels else {}


def default_summary(cfg, levels):
    return next(
        (key for key in (cfg.codex_reasoning.default_summary, "auto", "concise", "none") if key in levels),
        None,
    )


def requested_summary(ext, reasoning):
    values = []
    for obj, key in ((ext, "reasoning_summary"), (reasoning, "summary")):
        if key in obj:
            require(
                obj[key] in SUMMARY_LEVELS,
                400,
                "unsupported_reasoning_summary",
                "Invalid summary level.",
                key,
            )
            values.append(obj[key])
    return one(values, "reasoning_summary")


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

    def summary_access(self, who):
        return (
            self.cfg.codex_reasoning.allow_summary_override
            and "settings:override_summary" in who.policy.scopes
        )

    def summary_info(self, who, model, effort):
        levels = summary_levels(self.cfg, self.registry.reports[CODEX], model, effort)
        return dict(
            enabled=bool(levels),
            default=default_summary(self.cfg, levels),
            qualified_levels=list(levels),
            override_authorized=bool(levels) and self.summary_access(who),
            observations={
                level: {
                    key: row.get(key) is True
                    for key in (
                        "native_summary_observed",
                        "incremental_delivery_observed",
                        "section_boundaries_observed",
                        "public_commentary_observed",
                    )
                }
                for level, row in levels.items()
            },
            public_commentary=bool(levels and self.cfg.codex_reasoning.public_commentary),
            chat_field="reasoning_content",
            responses_opt_in=True,
            final_answer_echo=not levels,
        )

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
            if route == CODEX:
                entry = models[-1]
                for variant in entry["underlying_models"]:
                    variant["reasoning_summary"] = {
                        effort: self.summary_info(who, variant["id"], effort)
                        for effort in variant["efforts"]
                    }
                default = h.models[h.default_model].default_effort or h.default_reasoning_effort
                entry["reasoning_summary"] = next(
                    (
                        v["reasoning_summary"][default]
                        for v in entry["underlying_models"]
                        if v["id"] == h.default_model and default in v["efforts"]
                    ),
                    {"enabled": False},
                )
                entry["override_permissions"]["reasoning_summary"] = any(
                    cap["override_authorized"]
                    for v in entry["underlying_models"]
                    for cap in v["reasoning_summary"].values()
                )
        return dict(
            managed_actions={}
            if who.application
            else dict(
                execute=executable and "conversations:read" in who.policy.scopes,
                controls="runs:control" in who.policy.scopes,
                questions="interactions:answer" in who.policy.scopes,
                permissions="permissions:decide" in who.policy.scopes,
                approve="plans:approve" in who.policy.scopes,
                files={"files:read", "files:write"} <= who.policy.scopes,
                goals=bool(who.policy.max_goal_seconds and executable),
                commands="commands:read" in who.policy.scopes,
                snapshot=True,
                context_sync=True,
                replace_context=bool({"conversations:sync", "conversations:delete"} & who.policy.scopes),
                goal_preview=True,
            ),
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
            {
                "adapter",
                "reasoning_effort",
                "reasoning_summary",
                "underlying_model",
                "mode",
                "conversation_id",
                "attachments",
            },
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
        fields(reasoning, {"effort", "summary"}, "reasoning.")
        summary = requested_summary(ext, reasoning)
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
        settings = dict(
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

        levels = (
            summary_levels(self.cfg, self.registry.reports[route], effective, chosen)
            if route == CODEX
            else {}
        )
        if summary is not None:
            require(
                summary in levels,
                400,
                "unsupported_reasoning_summary",
                "Unqualified summary level.",
                "reasoning_summary",
            )
            who.need("settings:override_summary")
            require(
                self.cfg.codex_reasoning.allow_summary_override,
                403,
                "override_denied",
                "Summary override disabled.",
            )
            settings["requested"]["reasoning_summary"] = summary
        if levels:
            level = summary or default_summary(self.cfg, levels)
            settings["effective"]["reasoning_summary"] = level
            settings["sources"]["reasoning_summary"] = (
                "request"
                if summary
                else ("configuration" if level == self.cfg.codex_reasoning.default_summary else "fallback")
            )
        return settings

    def revalidate(self, who, r):
        who.need("runs:execute")
        check = self.settings(who, {"model": r["model"], "harness": r["requested"]}, r["endpoint"])
        if check["effective"] != r["effective"]:
            # Pinned defaults may outlive a config update only while still authorized.
            e = r["effective"]
            if "reasoning_summary" in e:
                require(
                    e["reasoning_summary"]
                    in summary_levels(
                        self.cfg,
                        self.registry.reports[r["model"]],
                        e["underlying_model"],
                        e["reasoning_effort"],
                    ),
                    409,
                    "settings_changed",
                    "Summary settings changed.",
                )
            if e["reasoning_effort"] not in self.choices(who, r["model"]).get(e["underlying_model"], []):
                raise Fault(409, "settings_changed", "Pinned settings require review.")
