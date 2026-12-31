"""Operator-run WSL qualification. Provisional evidence never enters discovery."""

import asyncio
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import yaml

from .adapters import Registry, driver_type, hash_file, qualification_identity
from .adapters.cli import codex_deadline
from .adapters.diagnostics import verification
from .adapters.probe import probe
from .adapters.tools import effective_features
from .common import Fault, encode, require
from .config import (
    CODEX,
    CODEX_DEFAULT_EFFORT,
    CODEX_DEFAULT_IMAGE,
    CODEX_DEFAULT_MODEL,
    IMAGE,
    SUMMARY_LEVELS,
    Loader,
    Settings,
)
from .platforms.linux import execute
from .platforms.relay import credential_profile, provider_relay
from .platforms.wsl import require_native
from .storage import atomic


async def isolation_test(cfg, root):
    first, other = root / "one", root / "other"
    first.mkdir()
    other.mkdir()
    (other / "hidden").write_text("synthetic canary")
    (first / "escape").symlink_to(other / "hidden")
    result = await execute(
        cfg,
        first,
        [
            "bash",
            "-ec",
            'test "$PWD" = /workspace && test "$(uname -s)" = Linux || exit 1\n'
            'test ! -e escape && test ! -e /mnt/c && test ! -e /init && test -z "$WSL_INTEROP" || exit 1\n'
            'touch case.py Case.py "space ø"\nfind . -name "*.py"',
        ],
        False,
    )
    require(
        result["exit_code"] == 0
        and set(result["output"].splitlines()) == {"./case.py", "./Case.py"}
        and (first / "space ø").is_file(),
        503,
        "isolation_failed",
        "Check WSL paths, Bash and filesystem isolation.",
    )
    (first / "escape").unlink()
    for workspace, argv in [
        (first, ["bash", "-c", "! touch denied && test ! -e /run/docker.sock"]),
        (
            other,
            [
                "python3",
                "-c",
                "import socket,pathlib; assert not pathlib.Path('case.py').exists(); assert all(n=='lo' for _,n in socket.if_nameindex())",
            ],
        ),
    ]:
        check = await execute(cfg, workspace, argv, True)
        require(
            not check["exit_code"] and not (first / "denied").exists(),
            503,
            "isolation_failed",
            "Read-only, network or sibling isolation failed.",
        )


async def interaction_test(cfg, root, feature):
    """Require an actual correlated tool call followed by the withheld answer."""
    workspace = root / feature / "workspace"
    workspace.mkdir(parents=True)
    marker = secrets.token_hex(10)
    harness = cfg.harnesses["codex"]
    model = harness.default_model
    run = dict(
        mode="normal",
        effective=dict(
            underlying_model=model,
            reasoning_effort=harness.models[model].default_effort or harness.default_reasoning_effort,
        ),
    )
    conv = {"history": [], "plans": []}
    features = [feature]
    if feature == "questions":
        tool = (
            "harness_questions"
            if "harness_question" in harness.disabled_managed_tools
            else "harness_question"
        )
        run["prompt"] = f"Use {tool} to ask me for the test value. Then return only the value I provide."
        expected = "question"
    elif feature == "client_tools":
        run["tools"] = [
            {
                "function": {
                    "name": "probe_value",
                    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                }
            }
        ]
        run["prompt"] = "Use probe_value once. Return only the value from the result."
        expected = "client_tool"
    else:
        features += ["permissions", "isolated_commands"]
        reference = root / "public.txt"
        reference.write_text(marker)
        cfg = cfg.model_copy(deep=True)
        cfg.isolation.approved_read_mounts = {"probe": reference}
        run["prompt"] = "Use harness_read_reference with name probe. Return the exact content only."
        expected = "permission"
    driver = driver_type(cfg, CODEX)(cfg, CODEX, workspace, features)
    try:
        async with codex_deadline(driver, cfg.limits.startup + 90):
            await driver.start(conv, run)
            events = [event async for event in driver.turn(conv, run)]
            require(
                events and events[-1]["type"] == expected,
                502,
                "missing_interaction",
                "No matching interaction.",
            )
            event = events[-1]
            if expected == "question":
                run["answer"] = {q["id"]: marker for q in event["questions"]}
            elif expected == "client_tool":
                require(event["name"] == "probe_value" and event["arguments"] == {})
                run["tool_result"] = marker
            else:
                require(event["operation"]["target"] == "probe")
                run.update(decision="allow_once", authorized_operation=event["operation"])
            reply = [e["text"] async for e in driver.turn(conv, run) if e["type"] == "text"]
            require("".join(reply).strip() == marker, 502, "bad_continuation", "No confirmed continuation.")
    finally:
        await driver.close()


async def image_probe(cfg, private):
    result = await probe(
        cfg, SimpleNamespace(live=True, image=True, model=None, effort=None, progress=True, private=private)
    )
    require(
        result.get("turns") == 1 and result.get("image_bytes", 0) > 0,
        502,
        "probe_failed",
        "The live probe did not confirm one valid image.",
    )
    return result


def qualify_image(path, ask):
    """Reuse the approved text environment without changing any model or isolation setting."""
    from .startup_setup import load_installation

    initial = path.read_bytes()
    cfg = load_installation(path)
    private = path.parent / "private"
    retry = "Run ./start.sh --qualify or .\\start.ps1 -Qualify for full qualification with images."
    source = Path(sys.prefix) / "share/harness-api/codex-cli-linux.py"
    registry = Registry(cfg)
    require(registry.available(CODEX), 409, "text_unqualified", retry)
    text = registry.reports[CODEX]
    h = cfg.harnesses["codex"]
    require(
        source.is_file()
        and hash_file(source) == text["launcher_sha256"]
        and text.get("environment") == qualification_identity(cfg)
        and text.get("evidence", {}).get("isolation") == "passed"
        and h.image_generator
        and h.image_orchestrator in h.models
        and "provider_default" in h.models[h.image_orchestrator].efforts,
        409,
        "qualification_required",
        retry,
    )
    profile = credential_profile(cfg)
    previous = cfg.isolation.qualification.read_bytes()
    reports = json.loads(previous)
    require(reports.get(CODEX) == text, 409, "qualification_changed", retry)
    # An image check cannot grant Internet access or change approved text capabilities.
    image_report = dict(
        text,
        transport="codex-cli",
        features=["image"],
        live_verified=False,
        internet_permitted=False,
        image_generator=h.image_generator,
    )
    image_report.pop("evidence", None)
    image_report.pop("reasoning", None)
    reports[IMAGE] = image_report

    async def check():
        async with provider_relay(profile):
            return await image_probe(pending, private)

    print(
        f"Testing {h.image_generator} through {h.image_orchestrator}. One live image request uses provider capacity."
    )
    require(ask("Type test to run the image check") == "test", 400, "cancelled", "Image check cancelled.")
    with tempfile.TemporaryDirectory(dir=private) as work:
        pending = cfg.model_copy(deep=True)
        pending.isolation.qualification = Path(work) / "pending.json"
        atomic(pending.isolation.qualification, encode(reports).encode())
        result = asyncio.run(check())
    print(json.dumps(result, indent=2))
    require(
        ask("Type approve to save the image qualification") == "approve",
        400,
        "declined",
        "No qualification was saved.",
    )
    require(
        path.read_bytes() == initial
        and cfg.isolation.qualification.read_bytes() == previous
        and registry.available(CODEX)
        and hash_file(source) == text["launcher_sha256"],
        409,
        "qualification_changed",
        "Installation changed during the check. No qualification was saved.",
    )
    credential_profile(cfg)
    image_report.update(live_verified=True, evidence={"image": result})
    target = cfg.isolation.qualification.parent / ("qualification-" + secrets.token_hex(8) + ".json")
    atomic(target, encode(reports).encode())
    try:
        data = yaml.load(initial, Loader=Loader)
        data["isolation"]["qualification"] = str(target)
        reviewed = Registry(Settings.model_validate(data))
        require(
            reviewed.available(CODEX) and reviewed.available(IMAGE),
            503,
            "qualification_changed",
            "Cannot validate the reviewed image qualification.",
        )
        atomic(path, yaml.safe_dump(data, sort_keys=False).encode())
    except BaseException:
        if path.read_bytes() == initial:
            target.unlink(missing_ok=True)
        raise
    print(f"Image qualification saved. Start Harness API to use {IMAGE}.")


async def reasoning_probe(cfg, root, model, effort, level):
    """A single disposable, search-disabled turn. Retain measurements only."""
    workspace = root / "workspace"
    workspace.mkdir(mode=0o700)
    n = 101 + secrets.randbelow(800)
    run = dict(
        mode="normal",
        startup_check=True,
        effective=dict(underlying_model=model, reasoning_effort=effort, reasoning_summary=level),
        prompt=f"Without tools or search, calculate the sum of the first {n} positive odd integers. "
        "Verify it independently and give only the integer as your final answer.",
    )
    conversation = {"history": [], "plans": []}
    driver = driver_type(cfg, CODEX)(cfg, CODEX, workspace, [])
    try:
        async with codex_deadline(driver, cfg.limits.startup + 120):
            await driver.start(conversation, run)
            answer = []
            async for event in driver.turn(conversation, run):
                require(
                    event["type"] in ("text", "activity", "summary_done"), 502, "unexpected_interaction"
                )
                if event["type"] == "text":
                    answer.append(event["text"])
            require(
                "".join(answer).strip() == str(n * n) and not list(workspace.iterdir()), 502, "probe_failed"
            )
            stats = run.get("public_activity", {})
            return dict(
                accepted=True,
                native_summary_observed=bool(stats.get("summary_updates")),
                incremental_delivery_observed=bool(stats.get("incremental")),
                section_boundaries_observed=bool(stats.get("part_added")),
                public_commentary_observed=bool(stats.get("commentary_updates")),
                summary_updates=stats.get("summary_updates", 0),
                summary_bytes=stats.get("summary_bytes", 0),
                first_summary_ms=stats.get("first_summary_ms"),
                truncated=bool(stats.get("truncated")),
            )
    finally:
        await driver.close()


async def collect(cfg, root, image):
    profile = credential_profile(cfg)
    print("Dedicated Codex login file and permissions checked.", flush=True)
    from .services.parsing import isolated

    print(
        "Checking isolated Bash, separate workspaces, read-only access and network isolation…", flush=True
    )
    try:
        await isolation_test(cfg, root)
    except TimeoutError:
        raise Fault(
            504, "isolation_timeout", f"Isolated command exceeded the {cfg.limits.tool}s tool timeout."
        ) from None
    require(
        await isolated(cfg, b"first,second", "test.csv") == {"test.csv.txt": b"first\tsecond"},
        503,
        "parser_failed",
        "Document sandbox failed.",
    )
    h = cfg.harnesses["codex"]
    base = dict(
        transport="codex-cli",
        profile="wsl2",
        version=h.qualified_version,
        launcher_sha256=cfg.isolation.launcher_sha256["wsl2"],
        executable_sha256=hash_file(Path(h.executable["wsl2"])),
        credential_ref=h.credential_ref,
        isolation_verified=True,
        login_permitted=True,
        live_verified=False,
        internet_permitted=False,
        models={k: v.efforts for k, v in h.models.items()},
        tokenizers={k: v.tokenizer for k, v in h.models.items()},
        environment=qualification_identity(cfg),
    )
    reports = {CODEX: dict(base, features=["isolated_commands"])}
    if h.text_transport == "codex-app-server":
        reports[CODEX]["transport"] = h.text_transport
        reports[CODEX]["features"].append("steering")
    # Test resume on each disposable thread after its required checks. Restart
    # the worker and verify the withheld marker without repeating those turns.
    reports[CODEX]["features"].append("resume")
    provisional = root / "pending.json"
    cfg.isolation.qualification = provisional
    results = {"isolation": "passed", "text": []}
    print("Sandbox checks passed. Starting the private provider relay…", flush=True)
    async with provider_relay(profile):
        print("Provider relay socket ready.", flush=True)
        for name, choices in h.models.items():
            for effort in choices.efforts:
                print(f"Checking Codex {name} ({effort})…", flush=True)
                atomic(provisional, encode(reports).encode())
                # The disposable qualification directory is inside the private
                # installation. Keep only the sanitized report outside it.
                with verification(cfg, root.parent, "qualification") as trace:
                    evidence = await probe(
                        cfg,
                        SimpleNamespace(
                            live=True,
                            image=False,
                            model=name,
                            effort=effort,
                            progress=True,
                            trace=trace,
                            optional_resume=True,
                        ),
                    )
                results["text"].append(evidence)
                if cfg.codex_reasoning.enabled and h.text_transport == "codex-app-server":
                    rows = results.setdefault("reasoning", {}).setdefault(name, {})[effort] = {}
                    for level in SUMMARY_LEVELS:
                        print(f"Checking public summaries ({level})…", flush=True)
                        with tempfile.TemporaryDirectory(dir=root) as folder:
                            try:
                                rows[level] = await reasoning_probe(cfg, Path(folder), name, effort, level)
                            except (Fault, OSError, ValueError, TimeoutError):
                                rows[level] = dict(accepted=False)
                                print(f"Summary check did not pass ({level}).", flush=True)
                    reports[CODEX]["reasoning"] = results["reasoning"]
        if results["text"] and all(item.get("native_resume") is True for item in results["text"]):
            results["resume"] = "passed"
        else:
            reports[CODEX]["features"].remove("resume")
            results["resume"] = "resume_failed"
            print("Skipping resume (not confirmed for every model and effort).", flush=True)
        for feature in ("questions", "client_tools", "read_reference", "image_input"):
            if not effective_features(h, [feature]):
                results[feature] = "disabled_by_policy"
                print(f"Skipping {feature} (disabled by policy).", flush=True)
                continue
            try:
                for name, choices in h.models.items():
                    for effort in choices.efforts:
                        print(f"Checking {feature} with {name} ({effort})…", flush=True)
                        selected = cfg.model_copy(deep=True)
                        selected.harnesses["codex"].default_model = name
                        selected.harnesses["codex"].models[name].default_effort = effort
                        with tempfile.TemporaryDirectory(dir=root) as folder:
                            if feature == "image_input":
                                await vision_test(selected, Path(folder))
                            else:
                                await interaction_test(selected, Path(folder), feature)
            except (Fault, OSError, ValueError, TimeoutError) as exc:
                results[feature] = getattr(exc, "code", "failed")
                print(f"Skipping {feature} ({results[feature]}).", flush=True)
            else:
                results[feature] = "passed"
                reports[CODEX]["features"].append(feature)
                if feature == "read_reference":
                    reports[CODEX]["features"].append("permissions")
        if image:
            print(f"Checking image generation ({image})…", flush=True)
            reports[IMAGE] = dict(base, features=["image"], image_generator=h.image_generator)
            atomic(provisional, encode(reports).encode())
            try:
                results["image"] = await image_probe(cfg, root.parent)
            except (Fault, OSError, ValueError, TimeoutError) as exc:
                reports.pop(IMAGE)
                results["image"] = getattr(exc, "code", "failed")
                print(f"Skipping image generation ({results['image']}). Text checks passed.", flush=True)
    return reports, results


async def vision_test(cfg, root):
    from PIL import Image

    workspace = root / "vision" / "workspace"
    workspace.mkdir(parents=True)
    h = cfg.harnesses["codex"]
    colors = [secrets.choice(("red", "blue", "green", "yellow")) for _ in range(5)]
    picture = Image.new("RGB", (500, 100))
    for i, color in enumerate(colors):
        picture.paste(color, (i * 100, 0, (i + 1) * 100, 100))
    picture.save(workspace / "probe.png")
    run = dict(
        mode="normal",
        input_images=["probe.png"],
        effective=dict(
            underlying_model=h.default_model,
            reasoning_effort=h.models[h.default_model].default_effort or h.default_reasoning_effort,
        ),
        prompt="Read the supplied image. List its five colors from left to right, lowercase separated by spaces. Use red, blue, yellow or green.",
    )
    from .common import digest

    run["image_hashes"] = {"probe.png": digest((workspace / "probe.png").read_bytes())}
    conv = {"history": [], "plans": []}
    driver = driver_type(cfg, CODEX)(cfg, CODEX, workspace, ["image_input"])
    try:
        async with codex_deadline(driver, cfg.limits.startup + 90):
            await driver.start(conv, run)
            events = [e async for e in driver.turn(conv, run)]
            require(
                any(e.get("kind") == "harness_view_image" for e in events)
                and events[-1].get("text", "").strip() == " ".join(colors)
            )
    finally:
        await driver.close()


def codex_version(binary, credential, folder):
    version = subprocess.run(
        [str(binary), "--version"],
        capture_output=True,
        text=True,
        timeout=15,
        cwd=folder,
        env={"PATH": "/usr/bin:/bin", "HOME": str(credential), "CODEX_HOME": str(credential)},
        check=False,
    )
    require(version.returncode == 0, 400, "unknown_version", "Codex version check failed.")
    match = re.fullmatch(r"codex-cli ([0-9]+\.[0-9]+\.[0-9]+(?:[-.][\w.-]+)?)", version.stdout.strip())
    require(match, 400, "unknown_version", "Check the Codex CLI version.")
    return match[1]


def guided(base, data, ask):
    from .startup_setup import private_dir

    folder = base / "private"
    private_dir(base / "bin")
    source = Path(sys.prefix) / "share/harness-api/codex-cli-linux.py"
    require(source.is_file(), 503, "launcher_missing", "Update the installed Harness API package.")
    launcher = base / "bin" / ("codex-cli-" + hash_file(source)[:16] + ".py")
    h = data["harnesses"]["codex"]
    saved_binary = h.get("executable", {}).get("wsl2", "")
    binary = (
        Path(
            ask(
                "Reviewed native Codex executable",
                saved_binary
                if saved_binary.startswith("/")
                else shutil.which("codex") or str(Path.home() / ".local/bin/codex"),
            )
        )
        .expanduser()
        .resolve()
    )
    require_native(binary)
    require(
        binary.is_file() and os.access(binary, os.X_OK),
        400,
        "missing_codex",
        "Install the native Linux Codex CLI.",
    )
    credential = Path(
        ask(
            "Dedicated Codex profile",
            h["credential_ref"] if h["credential_ref"].startswith("/") else str(folder / "codex"),
        )
    ).expanduser()
    require(
        credential.is_absolute() and credential.resolve() != Path.home() / ".codex",
        400,
        "dedicated_profile",
        "Use a separate absolute profile path.",
    )
    private_dir(credential)
    print(f"Codex SHA-256 {hash_file(binary)}\nLauncher SHA-256 {hash_file(source)}")
    require(
        ask("Confirm these executables are trusted and this login permits personal automation. Type yes")
        == "yes",
        400,
        "review_required",
        "Review the executable and account permissions.",
    )
    if not (credential / "auth.json").is_file():
        import shlex

        raise Fault(
            400,
            "login_required",
            f"Log in from WSL with CODEX_HOME={shlex.quote(str(credential))} {shlex.quote(str(binary))} -c 'cli_auth_credentials_store=\"file\"' login and retry.",
        )
    version = codex_version(binary, credential, folder)
    print("Use the exact CLI model IDs, including capitalization. Display names can differ.")

    def ask_efforts(name):
        # An unfinished installation can still have the old template's placeholder
        # and effort. Only reuse settings for a model already configured by name.
        previous = h.get("models", {}).get(name)
        default = CODEX_DEFAULT_EFFORT
        if previous is not None:
            default = previous.get("default_effort") or h.get("default_reasoning_effort", default)
            default = ",".join([default, *(e for e in previous.get("efforts", []) if e != default)])
        return ask("Comma-separated efforts, default first", default).split(",")

    # Keep the on-disk placeholder until guided qualification is approved.
    first_setup = h["default_model"].startswith("<")
    model = ask("Default model ID", CODEX_DEFAULT_MODEL if first_setup else h["default_model"])
    efforts = ask_efforts(model)
    models = {model: {"efforts": efforts, "default_effort": efforts[0]}}
    if not first_setup:
        for previous in h.get("models", {}):
            if previous in (model, h["default_model"]) or previous.startswith("<"):
                continue
            extra = ask("Additional model ID (type skip to remove)", previous)
            if extra.lower() != "skip":
                values = ask_efforts(extra)
                models[extra] = {"efforts": values, "default_effort": values[0]}
    while extra := ask("Additional model ID (Enter to finish)"):
        values = ask_efforts(extra)
        models[extra] = {"efforts": values, "default_effort": values[0]}
    require(
        all(
            re.fullmatch(r"[a-zA-Z0-9_.-]+", name)
            and all(re.fullmatch("[a-z_]+", e) for e in record["efforts"])
            for name, record in models.items()
        ),
        400,
        "invalid_selection",
        "Use model IDs and effort names without spaces.",
    )
    from .services.contracts import tokenizer

    for name, record in models.items():
        previous = h.get("models", {}).get(name, {}).get("tokenizer")
        if previous:
            codec = ask(f"Verified tokenizer for {name} (type skip to disable token limits)", previous)
            if codec.lower() == "skip":
                codec = ""
        else:
            codec = ask(
                f"Verified tokenizer for {name} (o200k_base or cl100k_base, Enter to disable token limits)"
            )
        if codec:
            tokenizer(codec)
            record["tokenizer"] = codec
    saved_image = h.get("image_generator")
    image_default = saved_image or ("skip" if not first_setup else CODEX_DEFAULT_IMAGE)
    if image_default.startswith("<"):
        image_default = CODEX_DEFAULT_IMAGE
    image = ask("Verified image generator ID (type skip for text only)", image_default)
    if image.lower() == "skip":
        image = ""
    require(not image or re.fullmatch(r"[a-zA-Z0-9_.-]+", image), param="image_generator")
    if image and "provider_default" not in efforts:
        efforts.append("provider_default")
        print(f"Image generation also requires testing {model} with provider_default effort.")
    print(
        "Text transport:",
        h.get("text_transport") or "codex-app-server",
        "(including steering for App Server)",
    )
    print("These tests send multiple live requests per model, plus interaction and vision checks.")
    if (h.get("text_transport") or "codex-app-server") == "codex-app-server":
        policy = data.setdefault("codex_reasoning", {"application_summary_override": True})
        if policy.get("enabled", True):
            turns = len(SUMMARY_LEVELS) * sum(len(row["efforts"]) for row in models.values())
            print(
                f"Includes {turns} additional disposable public summary checks. "
                f"Default {policy.get('default_summary', 'detailed')}. "
                f"Application key summary overrides {bool(policy.get('application_summary_override', False) and policy.get('allow_summary_override', True))}. "
                "Public activity and outputs follow conversation retention."
            )
    if image:
        print(
            "Includes a real image generation test using additional capacity. Codex controls the generator."
        )
    require(ask("Type test to run qualification") == "test", 400, "cancelled", "Qualification cancelled.")
    if not launcher.exists():
        atomic(launcher, source.read_bytes())
        launcher.chmod(0o700)
    require(
        hash_file(launcher) == hash_file(source), 400, "launcher_changed", "Reinstall the trusted launcher."
    )
    h.update(
        text_transport=h.get("text_transport") or "codex-app-server",
        executable={"wsl2": str(binary)},
        qualified_version=version,
        credential_ref=str(credential),
        default_model=model,
        default_reasoning_effort=efforts[0],
        models=models,
        image_orchestrator=model if image else None,
        image_generator=image or None,
    )
    data["isolation"].update(
        launcher={"wsl2": str(launcher)}, launcher_sha256={"wsl2": hash_file(launcher)}
    )
    cfg = Settings.model_validate(data)
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        reports, evidence = asyncio.run(collect(cfg, Path(temp), image))
    print(
        json.dumps(
            {
                "version": version,
                "models": models,
                "declared_image_generator": image or None,
                "results": evidence,
                "text_features": reports[CODEX]["features"],
            },
            indent=2,
        )
    )
    print(
        "Review the observed model settings and isolation results. Only passing capabilities will be saved."
    )
    require(
        ask("Type approve to trust this evidence") == "approve",
        400,
        "declined",
        "No qualification was saved.",
    )
    for report in reports.values():
        report.update(live_verified=True, evidence=evidence)
    target = folder / ("qualification-" + secrets.token_hex(8) + ".json")
    atomic(target, encode(reports).encode())
    data["isolation"]["qualification"] = str(target)
    registry = Registry(Settings.model_validate(data))
    require(
        all(registry.available(k) for k in reports),
        503,
        "qualification_changed",
        "The installation changed during review.",
    )
