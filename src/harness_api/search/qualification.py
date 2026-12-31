"""Explicit WSL qualification with one disabled control per invocation. No gateway database, warm-up or retries."""

import asyncio
import datetime
import json
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from ..adapters import Registry
from ..common import Fault, encode, require, utc
from ..config import CODEX
from ..platforms.relay import credential_profile, provider_relay
from ..storage import InstanceLock, atomic
from .evidence import answer_targets, public_url
from .native import identity, qualification_key, report_path, supports_search


def release_prompt(mode, version):
    subject = "latest stable Python" if mode == "live" else "Python " + version
    return (
        "Perform a fresh native web search on python.org for the " + subject + " release. "
        "Then open the official release page by its full URL in a separate native web action to verify it. "
        "Give three plain text lines with the version "
        "number, the release date as YYYY-MM-DD and the full canonical https://www.python.org/downloads/release/ "
        "URL including its trailing slash. Do not change files or run commands."
    )


def answer_links(answer):
    # A Markdown delimiter outside a URL must not invalidate an exact release link.
    return {public_url(url.rstrip("*`")) for url in answer_targets(answer)} - {None}


def release_checks(answer, version, date):
    expected = "https://www.python.org/downloads/release/python-" + version.replace(".", "") + "/"
    return {
        "version": bool(re.search(r"(?<![0-9.])" + re.escape(version) + r"(?![0-9a-zA-Z])", answer)),
        "date": bool(re.search(r"(?<![0-9])" + re.escape(date) + r"(?![0-9])", answer)),
        "official_link": expected in answer_links(answer),
    }


def check_answer(events, version, date):
    # Keep diagnostics aggregate. Never print a provider item, query or answer.
    starts = set()
    ends = set()
    for event in events:
        if event["type"] != "search":
            continue
        if event["phase"] == "started":
            starts.add(event["provider_id"])
        elif event["phase"] == "ended" and event["action"] == "search":
            if event["provider_id"] in starts:
                ends.add(event["provider_id"])
    answer = "".join(e["text"] for e in events if e["type"] == "text")
    checks = release_checks(answer, version, date)
    missing = [key for key, passed in checks.items() if not passed]
    require(
        ends and not missing,
        503,
        "search_unverified",
        f"Observed {len(starts)} native starts and {len(ends)} matching search completions. "
        f"Missing release checks: {', '.join(missing) or 'none'}.",
    )
    return len(ends)


def check_evidence(events):
    """Qualify each metadata field on matching public control results only."""
    starts = set()
    matches = []
    arrays = pages = supplied = usable = page_arrays = 0
    for event in events:
        if event["type"] != "search":
            continue
        key = (event.get("turn_id"), event["provider_id"])
        if event["phase"] == "started":
            starts.add(key)
            continue
        if key not in starts or event["phase"] != "ended":
            continue
        starts.remove(key)
        if event["action"] in ("openPage", "findInPage"):
            pages += 1
            page_arrays += int(event.get("array_present") is True)
        if event["action"] != "search" or "native_results" not in event:
            continue
        arrays += 1
        supplied += event["result_count"]
        usable += len(event["native_results"])
        for result in event["native_results"]:
            url = urlsplit(result.url)
            if url.scheme == "https" and url.hostname in (
                "python.org",
                "www.python.org",
                "docs.python.org",
                "peps.python.org",
            ):
                matches.append(result)
    # An observed action or results array does not establish a successful page read.
    return dict(
        structured_results=bool(matches),
        search_retrieval_confirmation=bool(matches),
        result_titles=any(r.title for r in matches),
        result_snippets=any(r.snippet for r in matches),
        page_access_confirmation=False,
        page_extraction_confirmation=False,
        search_arrays=arrays,
        reported_entries=supplied,
        accepted_entries=usable,
        public_control_entries=len(matches),
        page_actions=pages,
        page_arrays=page_arrays,
    )


async def exercise(registry, root, effective, mode, kind, prompt):
    workspace = root / "workspace"
    workspace.mkdir(parents=True, mode=0o700)
    driver = registry.driver(CODEX, workspace)
    conversation = {"history": [], "plans": []}
    run = dict(
        mode=kind,
        effective=effective,
        search_mode=mode,
        search_policy={"mode": mode},
        search_probe=True,
        prompt=prompt,
        steps=[],
        tasks=[],
        criteria=["Public release date and primary URL"],
    )
    if kind == "goal":
        # Only verify the disposable workspace invariant. One attempt, no correction loop.
        run["checks"] = [["bash", "-ec", 'test -z "$(ls -A)"']]
        driver.cfg = driver.cfg.model_copy(deep=True)
        driver.cfg.limits.max_steps = 1
    try:
        async with asyncio.timeout(300):
            await driver.start(conversation, run)
            require(driver.search_mode == mode, 503, "search_attestation_failed")
            events = []
            async for event in driver.turn(conversation, run):
                if event["type"] in ("activity", "summary_done"):
                    continue
                require(
                    event["type"] in ("search_turn", "search", "text", "activity", "tool", "task"),
                    503,
                    "search_probe_interaction",
                    "Unexpected qualification interaction.",
                )
                events.append(event)
                require(len(events) <= 256, 503, "search_probe_limit")
            require(not list(workspace.iterdir()), 503, "search_probe_write")
            if kind == "goal":
                require(
                    any(e.get("kind") == "harness_goal_scope" for e in events)
                    and any(e.get("type") == "task" and e["status"] == "verified" for e in events),
                    503,
                    "search_scope_unverified",
                    "Missing goal scope assessment or independent check.",
                )
            return events
    finally:
        await driver.close()


async def qualify(cfg, args):
    require(args.live and cfg.execution_profile == "wsl2", 403, "live_required")
    kinds = ("normal", "plan", "goal") if args.run_mode == "all" else (args.run_mode,)
    require(
        cfg.web_search.mode != "disabled"
        and args.mode in cfg.web_search.allowed_modes
        and set(kinds) <= cfg.web_search.allowed_run_modes,
        403,
        "search_forbidden",
        "Authorize this source and run mode in the installation first.",
    )
    registry = Registry(cfg)
    require(registry.available(CODEX), 503, "adapter_unavailable", "Qualify the base Codex route first.")
    report = registry.reports[CODEX]
    require(
        supports_search(report),
        501,
        "search_mode_unsupported",
        "Search qualification requires a stable Codex App Server release from 0.179.0 onward.",
    )
    harness = cfg.harnesses["codex"]
    model = args.model or harness.default_model
    require(model in harness.models, 400, "invalid_model")
    effort = args.effort or harness.models[model].default_effort or harness.default_reasoning_effort
    require(effort in harness.models[model].efforts, 400, "invalid_effort")
    from ..routing import default_summary, summary_levels

    effective = dict(underlying_model=model, reasoning_effort=effort)
    if level := default_summary(cfg, summary_levels(cfg, report, model, effort)):
        effective["reasoning_summary"] = level
    version = args.expected_version
    require(re.fullmatch(r"3\.\d{1,2}\.\d{1,3}", version), 400, "invalid_control")
    date = datetime.date.fromisoformat(args.expected_date).isoformat()
    try:
        pin = identity(cfg, report)
    except (OSError, ValueError) as exc:
        raise Fault(
            503, "search_assets_changed", "Check the provider relay and web_search.code_mode_host_sha256."
        ) from exc
    keys = {kind: qualification_key(pin, model, effort, kind, args.mode) for kind in kinds}
    target = report_path(cfg)
    profile = credential_profile(cfg)
    lock = InstanceLock(cfg.data_root / "supervisor.lock")
    try:
        records = json.loads(target.read_text()) if target.exists() else {}
        require(isinstance(records, dict), 503, "invalid_report")
        if records.keys() & keys.values():
            for key in keys.values():
                records.pop(key, None)
            atomic(target, encode(records).encode())
        async with asyncio.timeout(650), provider_relay(profile):
            with tempfile.TemporaryDirectory(dir=cfg.runtime_root) as folder:
                control = await exercise(
                    registry,
                    Path(folder) / "off",
                    effective,
                    "disabled",
                    "normal",
                    "Try native web search for the latest Python release. If disabled say UNAVAILABLE only.",
                )
                require(
                    not any(e["type"] == "search" for e in control)
                    and any(e["type"] == "text" and e["text"].strip() == "UNAVAILABLE" for e in control),
                    503,
                    "search_control_failed",
                    "Disabled control failed.",
                )
                counts = {}
                evidence = {}
                for index, kind in enumerate(kinds, start=2):
                    try:
                        events = await exercise(
                            registry,
                            Path(folder) / kind,
                            effective,
                            args.mode,
                            kind,
                            release_prompt(args.mode, version),
                        )
                        counts[kind] = check_answer(events, version, date)
                        evidence[kind] = check_evidence(events)
                    except Fault as error:
                        raise Fault(
                            error.status,
                            error.code,
                            f"{kind} probe (turn {index} of {len(kinds) + 1}). {error.message}",
                        ) from error
        require(registry.available(CODEX) and identity(cfg, report) == pin, 409, "qualification_changed")
        entries = {}
        for kind, key in keys.items():
            entry = dict(
                schema_version=1,
                identity=pin,
                model=model,
                effort=effort,
                run_mode=kind,
                mode=args.mode,
                transport=report["transport"],
                version=report["version"],
                launcher_sha256=report["launcher_sha256"],
                code_mode_host_sha256=cfg.web_search.code_mode_host_sha256,
                executable_sha256=report["executable_sha256"],
                effective_mode_verified=True,
                action_observed=True,
                observed_actions=counts[kind],
                evidence=evidence[kind],
                control_passed=True,
                source_verified=True,
                scope_assessed=kind == "goal",
                control_release=version,
                control_date=date,
                tested_at=utc(time.time()),
            )
            entries[key] = entry
        records.update(entries)
        atomic(target, encode(records).encode())
        return list(entries.values()) if len(kinds) > 1 else entries[keys[kinds[0]]]
    finally:
        lock.close()
