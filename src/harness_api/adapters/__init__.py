"""Qualification is specific to OS, binary, sandbox, provider login and route."""

import asyncio
import hashlib
import json
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Protocol

from ..common import digest, require
from ..config import CODEX, IMAGE, ROUTES
from .cli import CodexCLI
from .mock import Mock
from .tools import MANAGED_TOOLS, effective_features


class Driver(Protocol):
    """The supervisor owns lifecycle and durable state for every transport."""

    native_id: str | None
    healthy: bool

    async def start(self, conversation: dict, run: dict) -> str: ...
    def turn(self, conversation: dict, run: dict) -> AsyncIterator[dict]: ...
    async def close(self) -> None: ...


LIVE_DRIVERS = {"codex": CodexCLI}


def driver_type(cfg, route):
    if route == CODEX and cfg.harnesses["codex"].text_transport == "codex-app-server":
        from .codex_app_server import CodexAppServer

        return CodexAppServer
    return LIVE_DRIVERS[ROUTES[route]]


def hash_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def qualification_identity(cfg):
    import platform

    return digest(
        [
            platform.release(),
            os.getenv("WSL_DISTRO_NAME"),
            cfg.harnesses["codex"].model_dump(mode="json"),
            sorted(MANAGED_TOOLS),
            cfg.isolation.model_dump(mode="json", exclude={"qualification", "development_sources"}),
            sorted(cfg.isolation.development_sources),
        ]
    )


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
        self.interventions = []
        self.fail_resume = False
        self.reports = {}
        self.assets = {}
        self.errors = {}
        for route, provider in ROUTES.items():
            if simulation:
                self.reports[route] = {
                    "features": ["fixture"]
                    if route == IMAGE
                    else ["fixture", "client_tools", "questions", "permissions", "resume", "image_input"]
                }
                if provider == "codex" and route != IMAGE:
                    self.reports[route]["features"].extend(["turn_settings", "steering"])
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

    def validate(self, route, provider, *, probe=False):
        cfg = self.cfg
        if provider not in LIVE_DRIVERS:
            raise ValueError("Adapter deferred. Only the Codex CLI is available.")
        if cfg.execution_profile not in LIVE_DRIVERS[provider].profiles:
            raise ValueError("Codex CLI requires a qualified WSL 2 host.")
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
            transport=driver_type(cfg, route).transport,
            profile=profile,
            version=h.qualified_version,
            executable_sha256=hash_file(binary),
            launcher_sha256=cfg.isolation.launcher_sha256[profile],
            credential_ref=h.credential_ref,
            login_permitted=True,
            isolation_verified=True,
            **({} if probe else {"live_verified": True}),
        ).items():
            if not value or type(report.get(name)) is not type(value) or report.get(name) != value:
                raise ValueError("Repeat live and isolation qualification.")
        if "environment" in report and report["environment"] != qualification_identity(cfg):
            raise ValueError(
                "Isolation or model settings changed. Run ./start.sh --qualify or .\\start.ps1 -Qualify."
            )
        features = report["features"]
        if not isinstance(features, list) or not all(isinstance(x, str) for x in features):
            raise ValueError("Missing capability report.")
        if report["transport"] == "codex-app-server" and "steering" not in features:
            raise ValueError("Repeat live steering qualification.")
        if set(features) - driver_type(cfg, route).capabilities(route) or (
            "read_reference" in features and not {"isolated_commands", "permissions"} <= set(features)
        ):
            raise ValueError("Unsupported capabilities in qualification report.")
        if "steering" in features and not probe:
            evidence = report.get("evidence", {})
            tested = {
                (e["requested"]["underlying_model"], e["requested"]["reasoning_effort"])
                for e in evidence.get("text", [])
                if e.get("steering") == "passed" and e.get("transport") == report["transport"]
            }
            if (
                report.get("environment") != qualification_identity(cfg)
                or evidence.get("isolation") != "passed"
                or not all(
                    (model, effort) in tested
                    for model, options in h.models.items()
                    for effort in options.efforts
                )
            ):
                raise ValueError("Repeat live steering qualification.")
        if h.default_model not in h.models:
            raise ValueError("Unknown default model.")
        for name, m in h.models.items():
            if report.get("tokenizers", {}).get(name) != m.tokenizer:
                raise ValueError("Qualify the selected model tokenizer.")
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
        features = self.reports[route]["features"]
        if route == CODEX:
            return effective_features(self.cfg.harnesses["codex"], features)
        return features

    def steering(self, route):
        if self.available(route) and "steering" in self.features(route):
            driver = Mock if self.simulation else driver_type(self.cfg, route)
            caps = driver.steering_capabilities()
            if (
                route == CODEX
                and "harness_goal_scope" in self.cfg.harnesses["codex"].disabled_managed_tools
            ):
                caps = replace(caps, modes=tuple(m for m in caps.modes if m != "goal"))
            return caps
        return None

    def driver(self, route, workspace) -> Driver:
        require(self.available(route), 503, "adapter_unavailable", "Check adapter qualification.")
        if self.simulation:
            return Mock(self)

        require(
            self.validate(route, ROUTES[route]) == self.reports[route],
            503,
            "qualification_changed",
            "Requalify the adapter.",
        )
        return driver_type(self.cfg, route)(self.cfg, route, workspace, self.features(route))
