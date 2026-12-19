"""Qualification is specific to OS, binary, sandbox, provider login and route."""

import asyncio
import hashlib
import json
import os
from pathlib import Path

from ..common import require
from ..config import IMAGE, ROUTES
from .mock import Mock


def hash_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def identity(path):
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode)


class Registry:
    def __init__(self, cfg, simulation=False):
        self.cfg = cfg
        self.simulation = simulation
        self.starts = self.stops = 0
        self.commands = []
        self.hold = asyncio.Event()
        self.fail_resume = False
        self.reports = {}
        self.assets = {}
        self.errors = {}
        for route, provider in ROUTES.items():
            if simulation:
                self.reports[route] = {
                    "features": ["fixture"]
                    if route == IMAGE
                    else ["fixture", "client_tools", "questions", "permissions", "resume"]
                }
                if provider == "codex" and route != IMAGE:
                    self.reports[route]["features"].append("turn_settings")
                continue
            try:
                report = self.validate(route, provider)
                self.assets[route] = self.asset_identity(provider)
                self.reports[route] = report
            except (ValueError, OSError, KeyError, TypeError, AttributeError, ImportError) as e:
                self.errors[route] = (
                    str(e)
                    if isinstance(e, ValueError) and not isinstance(e, json.JSONDecodeError)
                    else "Invalid or missing qualification file."
                )

    def asset_identity(self, provider):
        profile = self.cfg.execution_profile
        paths = (
            Path(self.cfg.harnesses[provider].executable[profile]),
            Path(self.cfg.isolation.launcher[profile]),
            self.cfg.isolation.qualification,
        )
        return tuple(identity(path) for path in paths)

    def validate(self, route, provider):
        cfg = self.cfg
        h = cfg.harnesses.get(provider)
        if not h or not h.enabled:
            raise ValueError("Adapter disabled.")
        profile = cfg.execution_profile
        binary = Path(h.executable.get(profile, ""))
        if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("Configure an installed native executable.")
        launcher = Path(cfg.isolation.launcher.get(profile, ""))
        if (
            not launcher.is_absolute()
            or not launcher.is_file()
            or not os.access(launcher, os.X_OK)
            or hash_file(launcher) != cfg.isolation.launcher_sha256.get(profile)
        ):
            raise ValueError("Install and pin a verified isolation launcher.")
        if not cfg.isolation.qualification:
            raise ValueError("Run platform and adapter qualification.")
        report = json.loads(cfg.isolation.qualification.read_text())[route]
        for name, value in dict(
            profile=profile,
            version=h.qualified_version,
            executable_sha256=hash_file(binary),
            launcher_sha256=cfg.isolation.launcher_sha256[profile],
            credential_ref=h.credential_ref,
            login_permitted=True,
            isolation_verified=True,
            live_verified=True,
        ).items():
            if not value or type(report.get(name)) is not type(value) or report.get(name) != value:
                raise ValueError("Repeat live and isolation qualification.")
        features = report["features"]
        if not isinstance(features, list) or not all(isinstance(x, str) for x in features):
            raise ValueError("Missing capability report.")
        supported = {
            "codex": {
                "resume",
                "questions",
                "permissions",
                "workspace_approvals",
                "isolated_commands",
                "client_tools",
                "turn_settings",
                "read_reference",
                "image",
            },
            "antigravity": {"resume", "permissions", "workspace_approvals"},
            "claude": {"resume"},
        }
        if set(features) - supported[provider] or (
            "read_reference" in features and "isolated_commands" not in features
        ):
            raise ValueError("Unsupported capabilities in qualification report.")
        if provider != "codex" and ("isolated_commands" in features or "client_tools" in features):
            raise ValueError("This driver does not implement the Codex dynamic tools interface.")
        if "isolated_commands" in features and profile not in ("wsl2", "linux"):
            raise ValueError("The Linux command broker requires a Linux runtime.")
        if h.default_model not in h.models:
            raise ValueError("Unknown default model.")
        for name, m in h.models.items():
            if (m.default_effort or h.default_reasoning_effort) not in m.efforts or not set(
                m.efforts
            ) <= set(report["models"][name]):
                raise ValueError("Verify configured model and effort choices.")
        if route == IMAGE:
            if (
                h.image_orchestrator not in h.models
                or not h.image_generator
                or report.get("image_generator") != h.image_generator
                or "image" not in report["features"]
            ):
                raise ValueError("Native Codex image tool is unqualified.")
            import PIL

            if not PIL.__version__:
                raise ValueError("Install Pillow.")
        if cfg.server.access == "internet" and report.get("internet_permitted") is not True:
            raise ValueError("Internet mode has not been qualified.")
        return report

    def available(self, route):
        if not self.simulation and route in self.reports:
            try:
                if self.asset_identity(ROUTES[route]) == self.assets[route]:
                    return True
            except (OSError, KeyError):
                pass
            self.reports.pop(route, None)
            self.errors[route] = "Qualification changed. Requalify and restart."
        return route in self.reports

    def features(self, route):
        return self.reports[route]["features"]

    def driver(self, route, workspace):
        require(self.available(route), 503, "adapter_unavailable", "Check adapter qualification.")
        if self.simulation:
            return Mock(self)
        from .native import Native

        require(
            self.validate(route, ROUTES[route]) == self.reports[route],
            503,
            "qualification_changed",
            "Requalify the adapter.",
        )
        return Native(self.cfg, route, workspace, self.features(route))
