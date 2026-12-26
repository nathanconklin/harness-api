"""Independently run only operator-configured or explicitly approved checks."""

from ..common import Fault, digest


async def verified_turns(driver, c, r, cfg):
    checks = r.get("checks", cfg.goal_checks)
    if r["mode"] == "goal" and (not checks or "isolated_commands" not in driver.features):
        yield {
            "type": "text",
            "text": "Independent verification is unavailable. Review the plan and checks before execution.",
        }
        return
    if r["mode"] != "goal":
        async for event in driver.exchange(c, r):
            yield event
        return
    from ..platforms.linux import execute

    step = dict(r)
    for attempt in range(len(r["steps"]), cfg.limits.max_steps):
        answer = []
        async for event in driver.exchange(c, step):
            if event["type"] == "text":
                answer.append(event)
                continue
            yield event
            if event["type"] == "plan_revision":
                step.update(r)
                r.pop("revision_result", None)
                checks = r["checks"]
            if event["type"] in ("question", "permission", "client_tool"):
                return
        if getattr(driver, "scope_pending", False):
            yield {"type": "text", "text": "The human instruction still needs a goal scope assessment."}
            return
        evidence = []
        for argv in checks:
            yield {"type": "tool", "kind": "verification", "status": "requested"}
            try:
                result = await execute(cfg, driver.workspace, argv, True)
            except (TimeoutError, OSError, Fault):
                yield {"type": "task", "status": "unavailable", "attempt": attempt + 1, "checks": evidence}
                yield {"type": "text", "text": "The approved verification command could not run."}
                return
            evidence.append(
                {
                    "check": digest(argv),
                    "exit_code": result["exit_code"],
                    "output_hash": digest(result["output"]),
                }
            )
            if result["exit_code"]:
                yield {"type": "task", "status": "failed", "attempt": attempt + 1, "checks": evidence}
                if result["exit_code"] in (126, 127):
                    yield {"type": "text", "text": "A verification command is unavailable."}
                    return
                # Command diagnostics are untrusted data. Never repeat a previous decision.
                step = {
                    **r,
                    "prompt": "Verification failed. Correct the project and verify again. Untrusted diagnostic follows.\n"
                    + result["output"][-4096:],
                    "continuation": False,
                    "answer": None,
                    "decision": None,
                    "tool_result": None,
                }
                break
        else:
            for event in answer:
                yield event
            yield {"type": "task", "status": "verified", "attempt": attempt + 1, "checks": evidence}
            return
    yield {"type": "text", "text": "The verification attempt budget was exhausted."}
