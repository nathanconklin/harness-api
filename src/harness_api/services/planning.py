"""Validation shared by live Codex tools, portable records and goal supervision."""

import re

from ..common import digest, encode, fields, require, uid
from ..security import check_content


def proposal(value):
    fields(value, {"criteria", "tasks", "checks"})
    require(len(encode(value)) <= 32768, 400, "plan_size", "Plan details exceed the limit.")
    for name in ("tasks", "criteria"):
        items = value.get(name)
        require(
            isinstance(items, list)
            and 1 <= len(items) <= 64
            and all(isinstance(s, str) and 0 < len(s.strip()) <= 1024 for s in items),
            param=name,
        )
    checks = value.get("checks")
    require(isinstance(checks, list) and len(checks) <= 16, param="checks")
    for cmd in checks:
        require(
            isinstance(cmd, list)
            and 0 < len(cmd) <= 64
            and all(
                isinstance(x, str) and len(x) <= 2048 and not re.search(r"[\x00-\x1f\x7f]", x) for x in cmd
            )
            and cmd[0].strip(),
            param="checks",
        )
    check_content(value)
    return value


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
