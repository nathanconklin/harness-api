"""One authorization decision for inference, native runs and worker restoration."""

from dataclasses import asdict

from ..common import Fault, digest, require
from ..config import CODEX, SEARCH_SCOPES
from .models import EffectiveSearchPolicy


def permitted(cfg, who, run_mode, mode):
    ceiling = cfg.web_search
    return (
        ceiling.mode != "disabled"
        and mode in ceiling.allowed_modes
        and mode in ceiling.owner_modes.get(who.owner, ceiling.allowed_modes)
        and run_mode in ceiling.allowed_run_modes
        and (run_mode != "goal" or who.policy.max_goal_seconds > 0)
        and {"search:" + mode, "runs:execute", "conversations:write"} <= who.policy.scopes
    )


def describe(router, who, route, model, efforts):
    cfg = router.cfg
    sources = "search:sources:read" in who.policy.scopes
    backend = router.search.get(cfg.web_search.execution)
    variants = []
    if backend and route == CODEX:
        for mode in ("cached", "live"):
            for run_mode in ("normal", "plan", "goal"):
                if not permitted(cfg, who, run_mode, mode):
                    continue
                for effort in efforts:
                    caps = backend.capabilities(route, model, effort, run_mode, mode)
                    if caps:
                        variants.append(
                            dict(
                                mode=mode,
                                run_mode=run_mode,
                                effort=effort,
                                observability=caps.observability,
                                standard_calls=caps.standard_calls,
                                complete_sources=caps.complete_sources,
                                citations=caps.citations,
                                evidence={
                                    **asdict(caps.evidence),
                                    "search_actions": True,
                                    "complete_result_sets": caps.complete_sources,
                                    "answer_attribution": caps.citations,
                                },
                            )
                        )
    modes = sorted({v["mode"] for v in variants})
    default = cfg.harnesses["codex"].models.get(model) if route == CODEX else None
    effort = default and (default.default_effort or cfg.harnesses["codex"].default_reasoning_effort)
    automatic = not who.policy.chatbot and any(
        v["mode"] == cfg.web_search.mode and v["run_mode"] == "normal" and v["effort"] == effort
        for v in variants
    )
    query_details = bool(
        variants and cfg.web_search.retain_queries and "search:queries:read" in who.policy.scopes
    )
    evidence = next(
        (
            v["evidence"]
            for v in variants
            if v["mode"] == cfg.web_search.mode and v["run_mode"] == "normal" and v["effort"] == effort
        ),
        {},
    )
    return dict(
        available=bool(variants),
        execution=[backend.name] if variants else [],
        modes=["disabled", *modes],
        default_mode=cfg.web_search.mode if automatic else "disabled",
        usage=["auto"],
        run_modes=sorted({v["run_mode"] for v in variants}),
        variants=variants,
        configuration_scope="worker",
        required_search=False,
        url_open=False,
        url_extract=False,
        domain_filters=False,
        enforceable_limits=[],
        query_details=query_details,
        query_retention_days=cfg.search_detail_days if query_details else None,
        evidence={
            **evidence,
            "inline_chat_events": route == CODEX and sources and bool(variants),
            "source_details": sources and bool(variants) and bool(cfg.web_search.detail_retention_days),
            "detail_retention_days": cfg.search_detail_days
            if sources and cfg.web_search.detail_retention_days
            else None,
        },
    )


def resolve_search(router, who, request, settings, run_mode, plan=None):
    cfg = router.cfg
    policy = cfg.web_search
    route = settings["model"]
    mode = request.mode or policy.mode

    def disabled(reason):
        return EffectiveSearchPolicy("disabled", reason, requested_mode=request.mode)

    if request.mode == "disabled" or run_mode == "image":
        return disabled("opt_out")
    if request.execution and not router.search.get(request.execution):
        raise Fault(501, "search_execution_unsupported", "Search mechanism unavailable.")
    if (
        mode == "disabled"
        or not permitted(cfg, who, run_mode, mode)
        or plan is not None
        and mode != plan.get("search_mode", "disabled")
    ):
        if request.explicit:
            raise Fault(
                403, "search_forbidden", "Search exceeds the authorized policy.", "harness.web_search.mode"
            )
        return disabled("restricted")
    execution = request.execution or policy.execution
    require(execution == policy.execution, 403, "search_forbidden", "Execution mechanism exceeds policy.")
    backend = router.search.get(execution)
    actual = settings["effective"].copy()
    actual.pop("reasoning_summary", None)
    caps = backend and backend.capabilities(
        route, actual["underlying_model"], actual["reasoning_effort"], run_mode, mode
    )
    if not caps:
        if request.explicit:
            if route != CODEX or router.registry.reports.get(route, {}).get("transport") == "codex-cli":
                raise Fault(501, "search_mode_unsupported", "Adapter cannot provide this source mode.")
            raise Fault(503, "search_unavailable", "Qualify this search mode, model, effort and run mode.")
        return disabled("unqualified")
    require(request.usage != "required", 501, "search_required_unsupported", "Search cannot be forced.")
    require(
        not request.builtin or caps.standard_calls,
        501,
        "search_calls_unsupported",
        "Standard search call evidence unavailable. Use harness.web_search for automatic research.",
    )
    require(
        not request.include_sources or caps.complete_sources,
        501,
        "search_citations_unsupported",
        "Complete source evidence unavailable.",
    )
    require(
        not request.include_sources or "search:sources:read" in who.policy.scopes,
        403,
        "search_evidence_forbidden",
        "Source access denied.",
    )
    fingerprint = digest(
        [
            who.owner,
            who.kid,
            sorted(who.policy.scopes & SEARCH_SCOPES),
            route,
            actual,
            run_mode,
            execution,
            mode,
            asdict(caps),
            policy.mode,
            sorted(policy.allowed_modes),
            sorted(policy.allowed_run_modes),
            sorted(policy.owner_modes.get(who.owner, policy.allowed_modes)),
            policy.retain_queries,
        ]
    )
    return EffectiveSearchPolicy(
        mode,
        "explicit" if request.explicit else "default",
        execution,
        request.usage,
        caps.observability,
        fingerprint,
        caps.qualification_id,
        caps.transport,
        request.builtin,
        request.include_sources,
        request.mode,
        policy.retain_queries,
        asdict(caps.evidence),
    )


def revalidate(router, who, run):
    policy = run.get("search_policy")
    if not policy or policy["mode"] == "disabled":
        return
    from .models import SearchRequest

    require(
        run["model"] in who.policy.allowed_routes
        and run["effective"]["reasoning_effort"]
        in router.choices(who, run["model"]).get(run["effective"]["underlying_model"], []),
        403,
        "search_forbidden",
        "Model access revoked.",
    )
    request = SearchRequest(
        run["endpoint"],
        policy["mode"],
        policy["execution"],
        explicit=True,
        builtin=policy["builtin"],
        include_sources=policy["include_sources"],
    )
    current = resolve_search(router, who, request, run, run["mode"])
    require(
        current.worker_fingerprint == policy["worker_fingerprint"],
        409,
        "search_policy_locked",
        "Search authorization changed. Review before continuing.",
    )
