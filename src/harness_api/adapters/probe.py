"""Opt-in, out-of-band CLI qualification. No listener or production database."""

import asyncio
import contextlib
import secrets
import tempfile
from pathlib import Path

from ..common import Fault, require
from ..config import CODEX, IMAGE
from ..services.files import validate_image
from . import Registry, driver_type
from .cli import CodexCLI, codex_deadline
from .diagnostics import TOOL_REJECTIONS, verification
from .steering import SteeringInstruction, SteeringObserver

# A provider can report a blocker, but only actual correlated tool events
# and the withheld marker can qualify a route. Never persist arbitrary output.
PROBE_HINTS = {
    "NO_TOOL_CATALOG": "catalog_unavailable",
    "TOOL_NOT_FOUND": "tool_not_discovered",
    "TOOL_DENIED": "provider_tool_denied",
    "TOOL_ERROR": "provider_tool_error",
}


async def startup_check(registry, effective, *, trace=None):
    """One confirmed text turn. No qualification bypass, tools, retries or saved conversation."""
    require(
        not registry.simulation and registry.available(CODEX),
        503,
        "live_required",
        "Qualify the live Codex text route before starting.",
    )
    marker = "HARNESS_OK_" + secrets.token_hex(8)
    run = dict(
        mode="normal",
        effective=effective,
        startup_check=True,
        prompt="Reply with exactly this text and nothing else: " + marker,
    )
    conversation = {"history": [], "plans": []}
    with tempfile.TemporaryDirectory(dir=registry.cfg.runtime_root) as folder:
        workspace = Path(folder) / "workspace"
        workspace.mkdir(mode=0o700)
        driver = registry.driver(CODEX, workspace)
        driver.progress = True
        driver.trace = trace
        try:
            async with codex_deadline(driver, registry.cfg.limits.startup):
                await driver.start(conversation, run)
            answer = []
            async with codex_deadline(driver, 60):
                async for event in driver.turn(conversation, run):
                    if event["type"] == "text":
                        answer.append(event["text"])
                    else:
                        require(
                            event["type"] in ("activity", "summary_done"),
                            502,
                            "unexpected_event",
                            "Codex requested interaction during startup.",
                        )
            require(
                "".join(answer).strip() == marker,
                502,
                "wrong_reply",
                "Codex did not confirm the startup request. Check login, model and quota.",
            )
        finally:
            await driver.close()


async def probe(cfg, args):
    require(args.live, 403, "live_required", "Explicit live test required.")
    route = IMAGE if args.image else CODEX
    # Same pins and isolation/entitlement attestations as discovery. This test
    # can gather live evidence before the administrator signs off on the route.
    report = Registry(cfg).validate(route, "codex", probe=True)
    h = cfg.harnesses["codex"]
    features = report["features"]
    factory = driver_type(cfg, route) if report["transport"] == "codex-app-server" else CodexCLI
    model = args.model or (h.image_orchestrator if args.image else h.default_model)
    require(
        model in h.models and (not args.image or (model == h.image_orchestrator and not args.effort)),
        400,
        "invalid_model",
        "Choose a configured text model or the image default.",
    )
    effort = (
        "provider_default"
        if args.image
        else args.effort or h.models[model].default_effort or h.default_reasoning_effort
    )
    require(effort in h.models[model].efforts, 400, "invalid_effort", "Choose a configured effort.")
    run = dict(
        mode="image" if args.image else "normal",
        effective=dict(underlying_model=model, reasoning_effort=effort),
    )
    conversation = {"history": [], "plans": []}
    marker = secrets.token_hex(8)
    evidence = dict(
        route=route,
        transport=report["transport"],
        requested=run["effective"],
        turns=0,
        native_resume=False,
        isolated_command=False,
        progress=False,
    )

    async def turn(driver, prompt):
        run["prompt"] = prompt
        answer = ""
        async with codex_deadline(driver, cfg.limits.image if args.image else cfg.limits.normal):
            async for event in driver.turn(conversation, run):
                if event["type"] == "image":
                    require(
                        args.image and "image_bytes" not in evidence,
                        502,
                        "image_ambiguous",
                        "Unexpected extra image.",
                    )
                    raw, _ = validate_image(event["data"], "1024x1024", cfg.limits)
                    evidence["image_bytes"] = len(raw)
                elif event["type"] == "text":
                    answer += event["text"]
                elif event["type"] == "tool" and event["kind"] == "harness_exec":
                    evidence["isolated_command"] = True
                elif event["type"] == "activity" and "probe-start" in event["text"]:
                    evidence["progress"] = True
                else:
                    require(
                        event["type"] in {"tool", "activity"},
                        502,
                        "unexpected_event",
                        "CLI requested interaction during probe.",
                    )
        if not args.image and not evidence["turns"]:
            hint = getattr(driver.trace, "hint", None)
            if driver.trace and not hint and answer.strip() in PROBE_HINTS:
                driver.trace.hint = PROBE_HINTS[answer.strip()]
            require(
                evidence["progress"]
                and ("isolated_commands" not in features or evidence["isolated_command"]),
                502,
                hint if hint in TOOL_REJECTIONS else "missing_tools",
                "Required Codex tools were not confirmed. Check the managed MCP policy and session.",
            )
        require(
            evidence.get("image_bytes") if args.image else marker in answer,
            502,
            "probe_failed",
            "No matching confirmed result.",
        )
        evidence["turns"] += 1

    with tempfile.TemporaryDirectory(dir=cfg.runtime_root) as root, contextlib.ExitStack() as stack:
        workspace = Path(root) / "workspace"
        workspace.mkdir(mode=0o700)
        driver = factory(cfg, route, workspace, features)
        driver.progress = getattr(args, "progress", False)
        driver.trace = getattr(args, "trace", None)
        if args.image and getattr(args, "private", None):
            driver.trace = stack.enter_context(verification(cfg, args.private, "image"))
        try:
            async with codex_deadline(driver, cfg.limits.startup):
                await driver.start(conversation, run)
            if args.image:
                await turn(driver, "An opaque square watercolor of a tree on a hillside.")
                return evidence
            prompt = 'Invoke harness_progress with {"message":"probe-start"}. '
            if "isolated_commands" in features:
                (workspace / "probe.txt").write_text(marker)
                prompt += (
                    'Then invoke harness_exec with {"argv":["cat","probe.txt"]}. '
                    "Remember and return only the exact marker from its output. "
                )
            else:
                prompt += "Remember and return this exact marker " + marker + ". "
            prompt += (
                "If blocked, return only NO_TOOL_CATALOG if the namespace is unavailable, "
                "TOOL_NOT_FOUND if a tool is missing, TOOL_DENIED if refused, or TOOL_ERROR if the call failed."
            )
            await turn(driver, prompt)
            recall = "Without using tools, return only the exact marker you just memorized."
            await turn(driver, recall)
            if "steering" in features:
                await steering_probe(driver, conversation, run, cfg)
                evidence["steering"] = "passed"
                evidence["turns"] += 1
                recall = (
                    "Without tools, return the first marker memorized during probe-start, before steering."
                )
            conversation["native"] = {"id": driver.native_id}
        finally:
            await driver.close()
            if args.image and driver.trace:
                driver.trace.observe_image_rollout(driver.home, driver.native_id, cfg.limits.max_image * 2)
                evidence["collection"] = driver.trace.image
        if "resume" in features:
            driver = factory(cfg, route, workspace, features)
            driver.progress = getattr(args, "progress", False)
            driver.trace = getattr(args, "trace", None)
            try:
                async with codex_deadline(driver, cfg.limits.restore):
                    outcome = await driver.start(conversation, run)
                require(
                    outcome in ("native_resumed", "resume_pending"),
                    502,
                    "resume_failed",
                    "Native CLI resume was not confirmed.",
                )
                await turn(driver, recall)
                require(
                    driver.native_id == conversation["native"]["id"],
                    502,
                    "resume_failed",
                    "Codex resumed a different session.",
                )
                evidence["native_resume"] = True
            except (Fault, OSError, ValueError, TimeoutError):
                # Only the final restart is optional in guided qualification.
                # The initial exchange, recall and steering checks must all pass.
                if not getattr(args, "optional_resume", False):
                    raise
                evidence["native_resume"] = False
            finally:
                await driver.close()
    return evidence


async def steering_probe(driver, conversation, run, cfg):
    """Withhold the random value until the native turn is running a managed call."""
    opened, closed, observations = [], [], []
    driver.observer = SteeringObserver(
        opened.append, closed.append, lambda target, sid, state: observations.append((target, sid, state))
    )
    run["prompt"] = (
        "Use harness_progress with message 'steering-ready'. Then return exactly ORIGINAL "
        "unless I give a different instruction during this turn."
    )
    marker = None
    answer = []
    async with asyncio.timeout(cfg.limits.normal):
        async for event in driver.turn(conversation, run):
            if event["type"] == "activity" and "steering-ready" in event["text"] and not marker:
                require(len(opened) == 1 and not closed, 502, "steering_unavailable")
                marker = "STEER_" + secrets.token_hex(12)
                message = SteeringInstruction(
                    "steer_" + secrets.token_hex(16), "Instead return exactly " + marker
                )
                async with asyncio.timeout(cfg.limits.steering_ack):
                    result = await driver.steer(message, opened[0])
                require(result.status == "acknowledged", 502, "steering_unconfirmed")
            elif event["type"] == "text":
                answer.append(event["text"])
            else:
                require(event["type"] in ("activity", "tool"), 502, "unexpected_event")
    require(
        marker
        and "".join(answer).strip() == marker
        and len(opened) == 1
        and closed == ["turn_ended"]
        and all((opened[0], message.id, state) in observations for state in ("acknowledged", "delivered")),
        502,
        "steering_unconfirmed",
        "Same-turn steering could not be verified.",
    )
    driver.observer = None
