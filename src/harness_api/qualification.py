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

from .adapters import Registry, hash_file, qualification_identity
from .adapters.cli import CodexCLI
from .adapters.probe import probe
from .common import Fault, encode, require
from .config import CODEX, IMAGE, Settings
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
        run["prompt"] = (
            "Use harness_question to ask me for the test value. Then return only the value I provide."
        )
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
    driver = CodexCLI(cfg, CODEX, workspace, features)
    try:
        async with asyncio.timeout(cfg.limits.startup + 90):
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


async def collect(cfg, root, image):
    profile = credential_profile(cfg)
    from .services.parsing import isolated

    print(
        "Checking isolated Bash, separate workspaces, read-only access and network isolation…", flush=True
    )
    await isolation_test(cfg, root)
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
    provisional = root / "pending.json"
    cfg.isolation.qualification = provisional
    results = {"isolation": "passed", "text": []}
    async with provider_relay(profile):
        for name, choices in h.models.items():
            for effort in choices.efforts:
                print(f"Checking Codex {name} ({effort})…", flush=True)
                atomic(provisional, encode(reports).encode())
                evidence = await probe(
                    cfg, SimpleNamespace(live=True, image=False, model=name, effort=effort)
                )
                results["text"].append(evidence)
        for feature in ("resume", "questions", "client_tools", "read_reference", "image_input"):
            print(f"Checking {feature}…", flush=True)
            try:
                if feature == "resume":
                    reports[CODEX]["features"].append("resume")
                    atomic(provisional, encode(reports).encode())
                for name, choices in h.models.items():
                    for effort in choices.efforts:
                        if feature == "resume":
                            result = await probe(
                                cfg, SimpleNamespace(live=True, image=False, model=name, effort=effort)
                            )
                            require(result["native_resume"])
                        else:
                            selected = cfg.model_copy(deep=True)
                            selected.harnesses["codex"].default_model = name
                            selected.harnesses["codex"].models[name].default_effort = effort
                            with tempfile.TemporaryDirectory(dir=root) as folder:
                                if feature == "image_input":
                                    await vision_test(selected, Path(folder))
                                else:
                                    await interaction_test(selected, Path(folder), feature)
            except (Fault, OSError, ValueError, TimeoutError) as exc:
                if feature == "resume":
                    reports[CODEX]["features"].remove("resume")
                results[feature] = getattr(exc, "code", "failed")
            else:
                results[feature] = "passed"
                if feature != "resume":
                    reports[CODEX]["features"].append(feature)
                if feature == "read_reference":
                    reports[CODEX]["features"].append("permissions")
        if image:
            reports[IMAGE] = dict(base, features=["image"], image_generator=h.image_generator)
            atomic(provisional, encode(reports).encode())
            try:
                results["image"] = await probe(
                    cfg, SimpleNamespace(live=True, image=True, model=None, effort=None)
                )
            except (Fault, OSError, ValueError, TimeoutError) as exc:
                reports.pop(IMAGE)
                results["image"] = getattr(exc, "code", "failed")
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
    driver = CodexCLI(cfg, CODEX, workspace, ["image_input"])
    try:
        async with asyncio.timeout(cfg.limits.startup + 90):
            await driver.start(conv, run)
            events = [e async for e in driver.turn(conv, run)]
            require(
                any(e.get("kind") == "harness_view_image" for e in events)
                and events[-1].get("text", "").strip() == " ".join(colors)
            )
    finally:
        await driver.close()


def guided(base, data, ask):
    from .startup_setup import private_dir

    folder = base / "private"
    private_dir(base / "bin")
    source = Path(sys.prefix) / "share/harness-api/codex-cli-linux.py"
    require(source.is_file(), 503, "launcher_missing", "Update the installed Harness API package.")
    launcher = base / "bin" / ("codex-cli-" + hash_file(source)[:16] + ".py")
    binary = (
        Path(
            ask(
                "Reviewed native Codex executable",
                shutil.which("codex") or str(Path.home() / ".local/bin/codex"),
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
    h = data["harnesses"]["codex"]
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
    model = ask("Default model ID", h["default_model"] if "<" not in h["default_model"] else "")
    efforts = ask(
        "Comma-separated efforts, default first", h.get("default_reasoning_effort", "medium")
    ).split(",")
    models = {model: {"efforts": efforts, "default_effort": efforts[0]}}
    while extra := ask("Additional model ID (Enter to finish)"):
        values = ask("Comma-separated efforts, default first", "medium").split(",")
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
        codec = ask(
            f"Verified tokenizer for {name} (o200k_base or cl100k_base, Enter to disable token limits)"
        )
        if codec:
            tokenizer(codec)
            record["tokenizer"] = codec
    image = ask("Image generator ID to test (Enter to skip image generation)")
    require(not image or re.fullmatch(r"[a-zA-Z0-9_.-]+", image), param="image_generator")
    if image and "provider_default" not in efforts:
        efforts.append("provider_default")
    print(
        "These tests send multiple live requests per model, plus interaction and vision checks. Images use additional capacity."
    )
    require(ask("Type test to run qualification") == "test", 400, "cancelled", "Qualification cancelled.")
    if not launcher.exists():
        atomic(launcher, source.read_bytes())
        launcher.chmod(0o700)
    require(
        hash_file(launcher) == hash_file(source), 400, "launcher_changed", "Reinstall the trusted launcher."
    )
    h.update(
        executable={"wsl2": str(binary)},
        qualified_version=match[1],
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
                "version": match[1],
                "models": models,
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
