"""Independently qualified native Codex search. No direct retrieval or fallback."""

import json
import os
import re
import sys
from pathlib import Path

from ..common import digest, require
from ..config import CODEX
from .models import SearchCapabilities, SearchEvidence


def stable_version(version):
    if isinstance(version, str) and re.fullmatch(
        r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", version
    ):
        return tuple(map(int, version.split(".")))
    return ()


def supports_search(report):
    """A stable App Server may attempt qualification. A version alone proves no capabilities."""
    return report.get("transport") == "codex-app-server" and stable_version(report.get("version")) >= (
        0,
        179,
        0,
    )


def report_path(cfg):
    return cfg.isolation.qualification.with_name("web-search-v1.json")


def search_host(cfg):
    binary = Path(cfg.harnesses["codex"].executable[cfg.execution_profile])
    return binary.with_name("codex-code-mode-host")


def host_hash(cfg):
    from ..adapters import hash_file

    path = search_host(cfg)
    if not (
        path.is_absolute()
        and path.is_file()
        and not path.is_symlink()
        and os.access(path, os.X_OK)
        and path.stat().st_uid in (0, os.getuid())
        and not path.stat().st_mode & 0o022
    ):
        raise ValueError("Missing or unsafe Codex code-mode host.")
    return hash_file(path)


def verified_host_hash(cfg):
    if not cfg.web_search.code_mode_host_sha256 or host_hash(cfg) != cfg.web_search.code_mode_host_sha256:
        raise ValueError("Missing or changed Codex code-mode host.")
    return cfg.web_search.code_mode_host_sha256


def identity(cfg, report):
    from ..adapters import hash_file, qualification_identity
    from ..platforms.process import SEARCH_ADDRESS_MIB

    return digest(
        [
            1,
            qualification_identity(cfg),
            report["transport"],
            report["version"],
            report["executable_sha256"],
            report["launcher_sha256"],
            verified_host_hash(cfg),
            SEARCH_ADDRESS_MIB,
            "cgroup-no-swap-data-limit",
            hash_file(Path(sys.prefix) / "share/harness-api/provider-proxy.py"),
            "read-only",
            "deny",
            "single-mode",
        ]
    )


def qualification_key(pin, model, effort, run_mode, mode):
    return digest([pin, model, effort, run_mode, mode])


class NativeSearch:
    name = "native"

    def __init__(self, registry):
        self.registry = registry
        self.records = {}
        self.pin = None
        if not registry.simulation and registry.available(CODEX):
            try:
                from ..adapters import identity as file_identity

                self.paths = (
                    report_path(registry.cfg),
                    Path(sys.prefix) / "share/harness-api/provider-proxy.py",
                    search_host(registry.cfg),
                )
                self.assets = tuple(file_identity(p) for p in self.paths)
                self.pin = identity(registry.cfg, registry.reports[CODEX])
                records = json.loads(report_path(registry.cfg).read_text())
                if isinstance(records, dict):
                    self.records = records
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                # The optional search report cannot invalidate base inference.
                pass

    def capabilities(self, route, model, effort, run_mode, mode):
        if route != CODEX or not self.pin or not self.registry.available(route):
            return None
        from ..adapters import identity as file_identity

        try:
            if tuple(file_identity(p) for p in self.paths) != self.assets:
                return None
        except (OSError, AttributeError):
            return None
        key = qualification_key(self.pin, model, effort, run_mode, mode)
        item = self.records.get(key)
        report = self.registry.reports[route]
        transport = report["transport"]
        if (
            not isinstance(item, dict)
            or item.get("schema_version") != 1
            or item.get("identity") != self.pin
            or item.get("mode") != mode
            or item.get("model") != model
            or item.get("effort") != effort
            or item.get("run_mode") != run_mode
            or item.get("transport") != transport
            or item.get("effective_mode_verified") is not True
            or item.get("action_observed") is not True
            or item.get("control_passed") is not True
            or item.get("source_verified") is not True
            or not supports_search(report)
            or item.get("version", report["version"]) != report["version"]
        ):
            return None
        if run_mode == "goal" and (
            item.get("scope_assessed") is not True
            or "harness_goal_scope" in self.registry.cfg.harnesses["codex"].disabled_managed_tools
        ):
            return None
        proof = item.get("evidence")
        structured = isinstance(proof, dict) and proof.get("structured_results") is True
        evidence = SearchEvidence(
            structured_results=structured,
            result_titles=structured and proof.get("result_titles") is True,
            result_snippets=structured and proof.get("result_snippets") is True,
            search_retrieval_confirmation=structured and proof.get("search_retrieval_confirmation") is True,
        )
        return SearchCapabilities(key, transport, "results" if structured else "actions", evidence=evidence)

    def prepare(self, policy):
        return policy.mode

    def verify(self, driver, policy):
        require(
            getattr(driver, "search_mode", None) == policy.mode,
            409,
            "search_session_incompatible",
            "Search configuration was not verified.",
        )

    def observe(self, event):
        return event

    def finalize(self, actions):
        outcomes = {a["status"] for a in actions if a.get("action") == "search"}
        if not outcomes:
            outcomes = {a["status"] for a in actions}
        if len(outcomes) > 1:
            return "mixed"
        if outcomes & {"verified", "empty", "failed"}:
            return outcomes.pop()
        return "unknown"
