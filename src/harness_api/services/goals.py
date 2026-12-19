"""Host-configured read-only verification commands for the Linux command sandbox."""

from ..common import digest


async def verified_turns(driver, c, r, cfg):
    if r["mode"] != "goal" or not cfg.goal_checks or "isolated_commands" not in driver.features:
        async for event in driver.exchange(c, r):
            yield event
        return
    from ..platforms.linux import execute

    step = dict(r)
    for attempt in range(len(r["steps"]), cfg.limits.max_steps):
        async for event in driver.exchange(c, step):
            yield event
            if event["type"] in ("question", "permission", "client_tool"):
                return
        checks = []
        for argv in cfg.goal_checks:
            yield {"type": "tool", "kind": "verification", "status": "requested"}
            result = await execute(cfg, driver.workspace, argv, True)
            checks.append(
                {
                    "check": digest(argv),
                    "exit_code": result["exit_code"],
                    "output_hash": digest(result["output"]),
                }
            )
            if result["exit_code"]:
                yield {"type": "task", "status": "failed", "attempt": attempt + 1, "checks": checks}
                # The sandbox controls access. Command output is untrusted input.
                step = {
                    **r,
                    "prompt": "A verification check failed. Correct it and verify the result. Untrusted diagnostic follows.\n"
                    + result["output"][-4096:],
                    "continuation": False,
                    "answer": None,
                    "decision": None,
                    "tool_result": None,
                }
                break
        else:
            yield {"type": "task", "status": "verified", "attempt": attempt + 1, "checks": checks}
            return
