"""Opt-in, out-of-band CLI qualification. No listener or production database."""

import asyncio
import secrets
import tempfile
from pathlib import Path

from ..common import require
from ..config import CODEX, IMAGE
from ..services.files import validate_image
from . import Registry
from .cli import CodexCLI


async def startup_check(registry, effective):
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
        try:
            async with asyncio.timeout(registry.cfg.limits.startup):
                await driver.start(conversation, run)
            answer = []
            async with asyncio.timeout(60):
                async for event in driver.turn(conversation, run):
                    if event["type"] == "text":
                        answer.append(event["text"])
                    else:
                        require(
                            event["type"] == "activity",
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
        async with asyncio.timeout(cfg.limits.image if args.image else cfg.limits.normal):
            async for event in driver.turn(conversation, run):
                if event["type"] == "image":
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
        require(
            evidence.get("image_bytes") if args.image else marker in answer,
            502,
            "probe_failed",
            "No matching confirmed result.",
        )
        evidence["turns"] += 1

    with tempfile.TemporaryDirectory(dir=cfg.runtime_root) as root:
        workspace = Path(root) / "workspace"
        workspace.mkdir(mode=0o700)
        driver = CodexCLI(cfg, route, workspace, features)
        try:
            await asyncio.wait_for(driver.start(conversation, run), cfg.limits.startup)
            if args.image:
                await turn(driver, "An opaque square watercolor of a tree on a hillside.")
                return evidence
            prompt = "Send probe-start using harness_progress. "
            if "isolated_commands" in features:
                (workspace / "probe.txt").write_text(marker)
                prompt += 'Use harness_exec with argv ["cat","probe.txt"]. Remember and return the exact marker from that file.'
            else:
                prompt += "Remember and return this exact marker " + marker
            await turn(driver, prompt)
            require(
                evidence["progress"]
                and ("isolated_commands" not in features or evidence["isolated_command"]),
                502,
                "missing_tools",
                "The expected CLI tools were not confirmed.",
            )
            recall = "Without using tools, return only the exact marker you just memorized."
            await turn(driver, recall)
            conversation["native"] = {"id": driver.native_id}
        finally:
            await driver.close()
        if "resume" in features:
            driver = CodexCLI(cfg, route, workspace, features)
            try:
                outcome = await asyncio.wait_for(driver.start(conversation, run), cfg.limits.restore)
                require(
                    outcome == "native_resumed",
                    502,
                    "resume_failed",
                    "Native CLI resume was not confirmed.",
                )
                await turn(driver, recall)
                evidence["native_resume"] = True
            finally:
                await driver.close()
    return evidence
