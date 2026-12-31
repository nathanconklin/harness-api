"""Stage a reviewed Codex release without changing the active installation."""

import asyncio
import contextlib
import datetime
import json
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import yaml

from .adapters import Registry, hash_file
from .common import Fault, encode, require
from .config import CODEX, IMAGE, Loader, Settings
from .platforms.relay import credential_profile
from .platforms.wsl import require_native
from .qualification import codex_version, collect
from .search.native import (
    NativeSearch,
    host_hash,
    report_path,
    search_host,
    stable_version,
    supports_search,
    verified_host_hash,
)
from .search.qualification import qualify
from .startup_setup import load_installation
from .storage import InstanceLock, atomic


def installed_binary():
    # systemd's PATH may differ from the interactive shell's.
    path = os.getenv("HARNESS_INSTALLED_CODEX") or shutil.which("codex") or Path.home() / ".local/bin/codex"
    return Path(path).resolve(strict=True)


def version_notice(cfg):
    """Never execute a newly discovered binary during an ordinary launch."""
    h = cfg.harnesses.get("codex")
    if not h or not h.enabled or cfg.execution_profile != "wsl2":
        return None
    try:
        binary = installed_binary()
        if binary == Path(h.executable["wsl2"]).resolve() or not binary.is_file():
            return None
        package = binary.parent.parent / "codex-package.json"
        version = "different executable"
        if package.is_file() and package.stat().st_size < 16384:
            info = json.loads(package.read_bytes())
            if info.get("entrypoint") == "bin/codex" and re.fullmatch(
                r"[0-9]+\.[0-9]+\.[0-9]+[-.\w]*", info["version"]
            ):
                version = info["version"]
                if version == h.qualified_version:
                    return None
        return f"Codex pinned {h.qualified_version}, installed {version}. Review with ./start.sh --upgrade-codex or .\\start.ps1 -UpgradeCodex."
    except (OSError, ValueError, KeyError, AttributeError, TypeError, RuntimeError):
        return None


def capabilities(cfg):
    """Capture only currently usable capabilities, never stale reports from another release."""
    registry = Registry(cfg)
    require(
        registry.available(CODEX),
        409,
        "text_unqualified",
        "Check the pinned Codex and qualification report.",
    )
    features = {
        route: sorted(registry.features(route)) for route in (CODEX, IMAGE) if registry.available(route)
    }
    search = NativeSearch(registry)
    variants = []
    if cfg.web_search.mode != "disabled":
        for model, options in cfg.harnesses["codex"].models.items():
            for effort in options.efforts:
                for mode in sorted(cfg.web_search.allowed_modes - {"disabled"}):
                    for kind in sorted(cfg.web_search.allowed_run_modes):
                        cap = search.capabilities(CODEX, model, effort, kind, mode)
                        if cap:
                            evidence = sorted(k for k, v in vars(cap.evidence).items() if v)
                            variants.append([model, effort, mode, kind, evidence])
    from .routing import summary_levels

    summaries = []
    for model, options in cfg.harnesses["codex"].models.items():
        for effort in options.efforts:
            for level, row in summary_levels(cfg, registry.reports[CODEX], model, effort).items():
                summaries.append(
                    [
                        model,
                        effort,
                        level,
                        sorted(k for k, v in row.items() if k.endswith("_observed") and v is True),
                    ]
                )
    return dict(features=features, search=variants, reasoning=summaries)


def check_coverage(required, actual):
    missing = []
    for route, features in required["features"].items():
        missing.extend(sorted(set(features) - set(actual["features"].get(route, []))))
    summaries = {tuple(key): proof for *key, proof in actual.get("reasoning", [])}
    for *key, proof in required.get("reasoning", []):
        if tuple(key) not in summaries or set(proof) - set(summaries[tuple(key)]):
            missing.append("summary " + "/".join(key))
    observed = {tuple(key): proof for *key, proof in actual["search"]}
    for *key, proof in required["search"]:
        if tuple(key) not in observed or set(proof) - set(observed[tuple(key)]):
            missing.append("search " + "/".join(key))
    require(
        not missing, 409, "capability_regression", "Missing verified capabilities: " + ", ".join(missing)
    )


def controls(variants, ask):
    result = {}
    for mode in sorted({entry[2] for entry in variants}):
        print(
            f"For {mode} search, independently check the {'latest stable' if mode == 'live' else 'selected'} Python release on python.org."
        )
        version = ask("Python release (3.x.y)")
        date = ask("Official release date (YYYY-MM-DD)")
        try:
            valid = (
                re.fullmatch(r"3\.\d{1,2}\.\d{1,3}", version)
                and datetime.date.fromisoformat(date).isoformat() == date
            )
        except ValueError:
            valid = False
        require(valid, 400, "invalid_control", "Check the Python release and date.")
        result[mode] = version, date
    return result


async def verify_candidate(cfg, folder, required, control):
    # collect() saves sanitized diagnostics in the parent of its disposable workspace.
    with (
        contextlib.closing(InstanceLock(cfg.data_root / "supervisor.lock")),
        tempfile.TemporaryDirectory(dir=folder.parent) as tmp,
    ):
        generator = cfg.harnesses["codex"].image_generator if IMAGE in required["features"] else None
        reports, evidence = await collect(cfg, Path(tmp), generator)
    print(json.dumps(evidence, indent=2), flush=True)
    for report in reports.values():
        report.update(live_verified=True, evidence=evidence)
    cfg.isolation.qualification = folder / "qualification.json"
    atomic(cfg.isolation.qualification, encode(reports).encode())
    check_coverage(dict(required, search=[]), capabilities(cfg))
    groups = {}
    for model, effort, mode, kind, _ in required["search"]:
        groups.setdefault((model, effort, mode), []).append(kind)
    for (model, effort, mode), kinds in groups.items():
        version, date = control[mode]
        for kind in ["all"] if len(kinds) == 3 else kinds:
            print(f"Checking {mode} search for {model} ({effort}, {kind})…", flush=True)
            await qualify(
                cfg,
                SimpleNamespace(
                    live=True,
                    mode=mode,
                    run_mode=kind,
                    model=model,
                    effort=effort,
                    expected_version=version,
                    expected_date=date,
                ),
            )


def pins(cfg):
    h = cfg.harnesses["codex"]
    return dict(
        binary=h.executable["wsl2"],
        version=h.qualified_version,
        helper=cfg.web_search.code_mode_host_sha256,
        report=str(cfg.isolation.qualification),
    )


def apply_pins(original, selected):
    # Rollback restores only version-specific fields. Never restore old keys, scopes or retention settings.
    data = yaml.load(original, Loader=Loader)
    h = data["harnesses"]["codex"]
    h["executable"]["wsl2"] = selected["binary"]
    h["qualified_version"] = selected["version"]
    data["isolation"]["qualification"] = selected["report"]
    if "web_search" in data:
        data["web_search"]["code_mode_host_sha256"] = selected["helper"]
    return data


def assets(cfg):
    h = cfg.harnesses["codex"]
    controller = hash_file(Path(sys.prefix) / "share/harness-api/codex-cli-linux.py")
    require(
        controller == cfg.isolation.launcher_sha256["wsl2"],
        409,
        "controller_changed",
        "Review and qualify the packaged controller before changing Codex versions.",
    )
    current = dict(
        binary=hash_file(Path(h.executable["wsl2"])),
        controller=controller,
        report=hash_file(cfg.isolation.qualification),
    )
    if cfg.web_search.mode != "disabled" and cfg.web_search.code_mode_host_sha256:
        current.update(
            helper=verified_host_hash(cfg),
            relay=hash_file(Path(sys.prefix) / "share/harness-api/provider-proxy.py"),
        )
        if report_path(cfg).exists():
            current["search"] = hash_file(report_path(cfg))
    return current


@dataclass
class Switch:
    path: Path
    original: bytes
    cfg: Settings
    required: dict
    reviewed: dict
    committed: bool = False

    def activate(self):
        # Called once under both launcher and supervisor locks after authenticated discovery and first render.
        require(
            self.path.read_bytes() == self.original and assets(self.cfg) == self.reviewed,
            409,
            "qualification_changed",
            "Installation changed before activation.",
        )
        credential_profile(self.cfg)
        check_coverage(self.required, capabilities(self.cfg))
        data = apply_pins(self.original, pins(self.cfg))
        require(
            Settings.model_validate(data) == self.cfg,
            409,
            "qualification_changed",
            "Candidate configuration changed.",
        )
        atomic(self.path, yaml.safe_dump(data, sort_keys=False).encode())
        self.committed = True


def upgrade(cfg, folder, ask):
    required = capabilities(cfg)
    old = assets(cfg)
    candidate = cfg.model_copy(deep=True)
    h = candidate.harnesses["codex"]
    try:
        binary = installed_binary()
    except (OSError, RuntimeError) as exc:
        raise Fault(400, "missing_codex", "Install the native WSL Codex CLI and check your PATH.") from exc
    require_native(binary)
    require(
        binary.is_file()
        and os.access(binary, os.X_OK)
        and binary.stat().st_uid in (0, os.getuid())
        and not binary.stat().st_mode & 0o022,
        400,
        "missing_codex",
        "Check the native Codex executable and its permissions.",
    )
    h.executable["wsl2"] = str(binary)
    reviewed = hash_file(binary)
    require(
        reviewed != old["binary"], 400, "already_current", "The installed Codex binary is already selected."
    )
    print(
        f"Codex {h.qualified_version} → {binary}\nCodex SHA-256 {reviewed}\nController SHA-256 {old['controller']}"
    )
    if "helper" in old:
        candidate.web_search.code_mode_host_sha256 = host_hash(candidate)
        print(
            f"Search helper {search_host(candidate)}\nHelper SHA-256 {candidate.web_search.code_mode_host_sha256}"
        )
    require(
        ask("Type yes to trust these executables and confirm the dedicated login permits automation")
        == "yes",
        400,
        "review_required",
        "Upgrade cancelled.",
    )
    require(hash_file(binary) == reviewed, 409, "qualification_changed", "Codex changed during review.")
    h.qualified_version = codex_version(binary, credential_profile(candidate), folder)
    require(
        stable_version(h.qualified_version),
        400,
        "unstable_codex",
        "Select a stable Codex release.",
    )
    print(
        f"Candidate Codex {h.qualified_version}. Live checks use capacity for text, interactions and vision."
    )
    if h.text_transport == "codex-app-server" and candidate.codex_reasoning.enabled:
        print("Includes four additional public summary checks for each model and effort.")
    if IMAGE in required["features"]:
        print(f"Includes one live {h.image_generator} image generation.")
    if required["search"]:
        require(
            supports_search(dict(transport=h.text_transport, version=h.qualified_version)),
            400,
            "search_mode_unsupported",
            "Select a stable Codex App Server release from 0.179.0 onward.",
        )
        print("Includes native search and disabled controls. Public test queries go to the provider.")
        print(json.dumps(required["search"], indent=2))
    control = controls(required["search"], ask)
    require(ask("Type test to run these checks") == "test", 400, "cancelled", "Upgrade cancelled.")
    require(hash_file(binary) == reviewed, 409, "qualification_changed", "Codex changed during review.")
    asyncio.run(verify_candidate(candidate, folder, required, control))
    actual = capabilities(candidate)
    check_coverage(required, actual)
    current = assets(candidate)
    require(
        current["binary"] == reviewed and assets(cfg) == old,
        409,
        "qualification_changed",
        "Installation changed during qualification.",
    )
    print(json.dumps(actual, indent=2))
    require(
        ask("Type approve to activate after the live startup check and dashboard render") == "approve",
        400,
        "declined",
        "The previous release remains selected.",
    )
    atomic(folder / "previous.json", encode(dict(pins=pins(cfg), required=required, assets=old)).encode())
    return candidate, required, current


@contextlib.contextmanager
def switch(path, rollback, ask):
    original = path.read_bytes()
    cfg = load_installation(path)
    folder = None
    pending = None
    try:
        if rollback:
            previous = cfg.isolation.qualification.parent / "previous.json"
            require(
                previous.is_file() and not previous.is_symlink(),
                409,
                "no_rollback",
                "No previous Codex qualification is available.",
            )
            saved = json.loads(previous.read_bytes())
            target = Settings.model_validate(apply_pins(original, saved["pins"]))
            required, reviewed = saved["required"], saved["assets"]
            try:
                require(assets(target) == reviewed, 409, "changed_assets", "Previous assets changed.")
                check_coverage(required, capabilities(target))
            except (Fault, OSError, ValueError) as exc:
                raise Fault(
                    409,
                    "rollback_unavailable",
                    "Restore the exact previous Codex, helper and qualification files or requalify.",
                ) from exc
            print(f"Verified previous Codex {saved['pins']['version']}. Running the normal startup check.")
        else:
            folder = Path(tempfile.mkdtemp(prefix="codex-release-", dir=path.parent / "private"))
            target, required, reviewed = upgrade(cfg, folder, ask)
        pending = Switch(path, original, target, required, reviewed)
        yield pending
        require(
            pending.committed,
            409,
            "not_activated",
            "Dashboard did not become ready. Previous release unchanged.",
        )
    finally:
        if folder and not (pending and pending.committed):
            # An fsync failure after os.replace must never orphan the selected report.
            if path.read_bytes() == original:
                shutil.rmtree(folder)
