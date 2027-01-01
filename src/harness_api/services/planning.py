"""Validation shared by live Codex tools, portable records and goal supervision."""

import re

from ..common import Fault, digest, encode, fields, require, uid
from ..security import check_content

ITEMS = dict(
    type="array", minItems=1, maxItems=64, items=dict(type="string", maxLength=1024, pattern=r"\S")
)
CHECKS = dict(
    type="array",
    maxItems=16,
    items=dict(
        type="array",
        minItems=1,
        maxItems=64,
        items=dict(type="string", maxLength=2048, pattern=r"^[^\u0000-\u001f\u007f]*$"),
        description="One read-only argv array. Start with a nonblank executable. Keep every argument on one line.",
    ),
)
CHECK_DESCRIPTIONS = dict(
    type="array",
    maxItems=16,
    items=dict(type="string", maxLength=240),
    description="One short, plain-language sentence per check, in the same order. Describe what it will verify, never claim it passed.",
)
HINTS = {
    "tasks": "Provide 1–64 nonblank tasks of at most 1024 characters each.",
    "criteria": "Provide 1–64 nonblank success criteria of at most 1024 characters each.",
    "checks": "Provide an array of up to 16 read-only verification commands.",
    "size": "Keep the entire JSON proposal within 32768 encoded bytes.",
    "fields": "Include only tasks, criteria, checks and optionally check_descriptions.",
}


def valid_items(items):
    return (
        isinstance(items, list)
        and 1 <= len(items) <= 64
        and all(isinstance(s, str) and 0 < len(s.strip()) <= 1024 for s in items)
    )


def proposal(value):
    fields(value, {"criteria", "tasks", "checks", "check_descriptions"})
    check_content(value)
    # Optional display text must never invalidate a usable set of checks.
    value = value.copy()
    descriptions = value.pop("check_descriptions", None)
    require(len(encode(value)) <= 32768, 400, "plan_size", "Plan details exceed the limit.")
    for name in ("tasks", "criteria"):
        require(valid_items(value.get(name)), param=name)
    checks = value.get("checks")
    require(isinstance(checks, list) and len(checks) <= 16, param="checks", message=HINTS["checks"])
    for index, cmd in enumerate(checks, 1):
        require(
            isinstance(cmd, list) and 0 < len(cmd) <= 64,
            param="checks",
            message=f"Check {index} must be an array of 1–64 arguments, beginning with the executable.",
        )
        for position, arg in enumerate(cmd, 1):
            location = f"Check {index}, argument {position}"
            require(
                isinstance(arg, str) and len(arg) <= 2048,
                param="checks",
                message=f"{location} must be a string of at most 2048 characters.",
            )
            require(
                not re.search(r"[\x00-\x1f\x7f]", arg),
                param="checks",
                message=f"{location} contains a line break or control character. Use a single-line expression or a script path.",
            )
        require(cmd[0].strip(), param="checks", message=f"Check {index} needs a nonblank executable name.")
    if (
        checks
        and isinstance(descriptions, list)
        and len(descriptions) == len(checks)
        and all(
            isinstance(s, str) and s.strip() and len(s) <= 240 and not re.search(r"[\x00-\x1f\x7f]", s)
            for s in descriptions
        )
    ):
        described = dict(value, check_descriptions=[s.strip() for s in descriptions])
        if len(encode(described)) <= 32768:
            return described
    return value


def review_proposal(run, args):
    """Only field errors are recoverable. Never send rejected arguments back to Codex."""
    check_content(args)
    prior = run.get("plan_validation", {})
    if prior.get("status") == "draft":
        return "No more proposals. Finish the read-only draft.", None
    try:
        value = proposal(args)
    except Fault as exc:
        if exc.code not in {"invalid_parameter", "unsupported_parameter", "plan_size"}:
            raise
        field = (
            "size"
            if exc.code == "plan_size"
            else exc.param
            if exc.code == "invalid_parameter" and exc.param in HINTS
            else "fields"
        )
        retry = not prior
        reason = exc.message if field == "checks" else HINTS[field]
        guidance = (
            "Correct the proposal once with harness_propose_checks."
            if retry
            else "Do not retry. Give the user a final read-only draft and explain what needs revision."
        )
        partial = (
            {k: args[k] for k in ("tasks", "criteria") if valid_items(args.get(k))}
            if field != "size"
            else {}
        )
        return f"Proposal rejected ({field}). {reason} {guidance}", dict(
            type="proposal_error",
            value=partial,
            validation=dict(status="correcting" if retry else "draft", field=field, reason=reason),
        )
    return "Recorded for review. No commands executed.", dict(type="proposal", value=value)


def make_plan(c, r, text, checks):
    proposed = r.get("proposal", {})
    plan = dict(
        id=c["plans"][-1]["id"] if c["plans"] else uid("plan"),
        revision=len(c["plans"]) + 1,
        text=text,
        approved=False,
        workspace_version=c["workspace_version"],
        created_by_run=r["id"],
        search_mode=r.get("search_policy", {}).get("mode", "disabled"),
        search_sources=r.get("search_sources", []),
        criteria=proposed.get("criteria", [text[:1024]]),
        tasks=proposed.get("tasks", [text[:1024]]),
        checks=checks or proposed.get("checks", []),
    )
    if r.get("plan_validation", {}).get("status") in {"correcting", "draft"}:
        plan.update(checks=[], draft=True)
    elif proposed.get("check_descriptions") and plan["checks"] == proposed["checks"]:
        # Operator-defined checks can replace the entire proposed array.
        plan["check_descriptions"] = proposed["check_descriptions"]
    plan["digest"] = plan_digest(plan)
    return plan


def plan_digest(plan):
    return digest(
        {
            k: v
            for k, v in plan.items()
            if k not in {"approved", "approved_by", "approved_at", "reviewed_at", "digest"}
        }
    )


def approve_plan(plan, kid, clock):
    require(not plan.get("draft"), 409, "plan_revision_required", "Request a corrected plan first.")
    plan["digest"] = plan_digest(plan)
    plan.update(approved=True, approved_by=kid, approved_at=clock.now(), reviewed_at=clock.now())


def questions(items):
    require(
        isinstance(items, list) and 1 <= len(items) <= 10 and len(encode(items)) <= 16384, param="questions"
    )
    seen = set()
    for q in items:
        fields(q, {"id", "text", "type", "options", "recommended", "allow_free_text", "context"})
        ident = q.get("id")
        require(isinstance(ident, str) and re.fullmatch("[A-Za-z0-9_-]{1,64}", ident) and ident not in seen)
        seen.add(ident)
        require(isinstance(q.get("text"), str) and q["text"].strip() and len(q["text"]) <= 2048)
        require(q.get("type") in ("text", "yes_no", "single_select", "multiple_select"))
        require(isinstance(q.get("context", ""), str) and type(q.get("allow_free_text", False)) is bool)
        if q["type"] == "yes_no":
            q["options"] = [{"id": "yes", "label": "Yes"}, {"id": "no", "label": "No"}]
            q["allow_free_text"] = False
        options = q.get("options", [])
        require(isinstance(options, list) and len(options) <= 20 and (options or q["type"] == "text"))
        ids = set()
        for opt in options:
            fields(opt, {"id", "label", "description"})
            require(
                all(isinstance(opt.get(k), str) and opt[k].strip() for k in ("id", "label"))
                and opt["id"] not in ids
                and isinstance(opt.get("description", ""), str)
            )
            ids.add(opt["id"])
        require(not q.get("recommended") or (isinstance(q["recommended"], str) and q["recommended"] in ids))
    check_content(items)
    return items


def policy_digest(who, cfg):
    codex = cfg.harnesses.get("codex")
    return digest(
        [
            who.policy.model_dump(mode="json", exclude={"scopes", "allowed_routes"}),
            sorted(who.policy.scopes),
            sorted(who.policy.allowed_routes),
            cfg.isolation.model_dump(mode="json", exclude={"development_sources"}),
            sorted(cfg.isolation.development_sources),
            [codex.disabled_managed_tools, codex.allow_client_tools] if codex else None,
        ]
    )
