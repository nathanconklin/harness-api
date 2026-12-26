import os
import platform
import sys
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

from .common import unique

CODEX = "harness-api-codex"
CODEX_DEFAULT_MODEL = "gpt-6.3-astra"
CODEX_DEFAULT_EFFORT = "xhigh"
CODEX_DEFAULT_IMAGE = "gpt-image-2"
CLAUDE = "harness-api-claude"
AGY = "harness-api-antigravity"
IMAGE = CODEX + "-image"
ROUTES = {CODEX: "codex", CLAUDE: "claude", AGY: "antigravity", IMAGE: "codex"}
ALIASES = {
    "harness-api-agy": AGY,
    **{
        "harness-api/" + k: v
        for k, v in (
            ("codex", CODEX),
            ("claude", CLAUDE),
            ("antigravity", AGY),
            ("agy", AGY),
            ("codex-image", IMAGE),
        )
    },
}
SCOPES = set(
    "dashboard:read dashboard:host models:read conversations:read conversations:write conversations:delete conversations:export conversations:import files:read files:write runs:execute runs:steer runs:control interactions:answer permissions:decide plans:approve settings:override_model settings:override_effort sessions:control".split()
)


def profile():
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "linux":
        kernel = platform.release().lower()
        if "microsoft" in kernel:
            if "wsl2" not in kernel and "microsoft-standard" not in kernel:
                raise ValueError("WSL 2 is required")
            return "wsl2"
        return "linux"
    raise ValueError("Unsupported OS")


def home():
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / "HarnessAPI"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/HarnessAPI"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "harness-api"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Model(Strict):
    tokenizer: Literal["o200k_base", "cl100k_base"] | None = None
    efforts: list[str] = ["provider_default"]
    default_effort: str | None = None


class Harness(Strict):
    # Older configurations keep their pinned transport until guided qualification.
    text_transport: Literal["codex-cli", "codex-app-server"] | None = None
    enabled: bool = False
    executable: dict[str, str] = {}
    qualified_version: str = ""
    credential_ref: str = ""
    default_model: str
    default_reasoning_effort: str = "provider_default"
    allow_model_override: bool = False
    allow_effort_override: bool = False
    models: dict[str, Model]
    image_orchestrator: str | None = None
    image_generator: str | None = None
    disabled_managed_tools: list[str] = []
    allow_client_tools: bool = Field(default=True, strict=True)

    @model_validator(mode="after")
    def validate_tool_policy(self):
        if self.disabled_managed_tools:
            from .adapters.tools import MANAGED_TOOLS

            disabled = set(self.disabled_managed_tools)
            if disabled - MANAGED_TOOLS.keys():
                raise ValueError("Unknown managed tool in disabled_managed_tools")
            if self.enabled and disabled & {"harness_exec", "harness_progress"}:
                raise ValueError("Text qualification requires harness_progress and harness_exec")
            self.disabled_managed_tools = sorted(disabled)
        return self


class Policy(Strict):
    scopes: set[str] = set()
    allowed_routes: set[str] = set()
    max_concurrent_runs: PositiveInt = 2
    max_goal_seconds: int = Field(default=7200, ge=0)
    max_daily_images: int = Field(default=20, ge=0)
    chatbot: bool = False
    model_allowlist: dict[str, list[str]] = {}
    effort_allowlist: dict[str, list[str]] = {}


class Server(Strict):
    bind: Literal["127.0.0.1", "::1"] = "127.0.0.1"
    port: int = Field(default=9443, gt=0, lt=65536)
    certificate: Path | None = None
    private_key: Path | None = None
    access: Literal["loopback", "personal_vpn", "internet"] = "personal_vpn"
    client_ca: Path | None = None
    dashboard_ca: Path | None = None
    trusted_hosts: list[str] = ["localhost", "127.0.0.1", "[::1]"]


class Internet(Strict):
    enabled: bool = False
    bind: Literal["127.0.0.1"] = "127.0.0.1"
    port: int = Field(default=9444, gt=0, lt=65536)
    hostname: str = ""
    certificate: Path | None = None
    private_key: Path | None = None
    client_ca: Path | None = None
    client_crl: Path | None = None
    connections: int = Field(default=32, ge=2, le=512)
    active_per_device: PositiveInt = 4
    requests_per_minute: PositiveInt = 60
    body_seconds: PositiveInt = 30


class Limits(Strict):
    steering_bytes: PositiveInt = 32768
    steering_pending: PositiveInt = 16
    steering_ack: PositiveInt = 15
    startup: PositiveInt = 60
    restore: PositiveInt = 120
    shutdown: PositiveInt = 15
    wait: PositiveInt = 300
    tool: PositiveInt = 300
    normal: PositiveInt = 1800
    plan: PositiveInt = 3600
    goal: PositiveInt = 7200
    image: PositiveInt = 540
    concurrent: PositiveInt = 2
    sessions: PositiveInt = 4
    queue: PositiveInt = 20
    max_steps: PositiveInt = 100
    max_tool_calls: PositiveInt = 200
    max_request: PositiveInt = 4194304
    max_upload: PositiveInt = 104857600
    max_expanded: PositiveInt = 536870912
    max_entries: PositiveInt = 10000
    max_ratio: PositiveInt = 100
    max_image: PositiveInt = 26214400
    max_pixels: PositiveInt = 40000000
    max_workspace: PositiveInt = 4294967296
    subscribers: PositiveInt = 8
    failures_per_minute: PositiveInt = 10


class Isolation(Strict):
    launcher: dict[str, str] = {}
    launcher_sha256: dict[str, str] = {}
    qualification: Path | None = None
    memory_mib: PositiveInt = 4096
    processes: PositiveInt = 128
    cpu_cores: PositiveInt = 2
    development_sources: set[Literal["pypi", "npm", "github"]] = set()
    approved_read_mounts: dict[str, Path] = {}


class Settings(Strict):
    project_root: Path = Field(default_factory=Path.cwd)
    runtime_root: Path = Field(default_factory=lambda: home() / "runtime")
    data_root: Path = Field(default_factory=lambda: home() / "data")
    verifier_secret: Path = Field(default_factory=lambda: home() / "private/verifier")
    execution_profile: Literal["auto", "wsl2", "windows", "linux", "macos"] = "auto"
    wsl_distribution: str | None = None
    server: Server = Server()
    internet: Internet = Internet()
    isolation: Isolation = Isolation()
    limits: Limits = Limits()
    key_policies: dict[str, Policy] = {
        "personal": Policy(scopes=SCOPES - {"dashboard:host"}, allowed_routes=set(ROUTES))
    }
    session_idle_timeout_seconds: PositiveInt = 1800
    goal_checks: list[list[str]] = []
    event_retention_days: PositiveInt | None = None
    conversation_retention_days: PositiveInt | None = None
    log_level: Literal["WARNING", "INFO", "ERROR"] = "INFO"
    heartbeat_seconds: PositiveInt = 15
    aliases: dict[str, str] = ALIASES
    defaults: dict[str, str] = {"chat": CODEX, "responses": CODEX, "images": IMAGE}
    harnesses: dict[str, Harness] = {}

    @model_validator(mode="after")
    def validate_settings(self):
        current = profile()
        if self.execution_profile not in ("auto", current):
            raise ValueError("Configured execution profile differs from actual runtime")
        self.execution_profile = current
        if (
            current == "wsl2"
            and self.wsl_distribution
            and self.wsl_distribution != os.environ.get("WSL_DISTRO_NAME")
        ):
            raise ValueError("Unexpected WSL distribution")
        for key in ("project_root", "runtime_root", "data_root", "verifier_secret"):
            setattr(self, key, getattr(self, key).expanduser().resolve())
        if current == "wsl2":
            from .platforms.wsl import require_native

            require_native(self.data_root, self.runtime_root, self.verifier_secret)
        if self.verifier_secret.is_relative_to(self.data_root):
            raise ValueError("Store verifier secret outside data root")
        if set(self.harnesses) - set(ROUTES.values()):
            raise ValueError("Unknown harness")
        if (
            set(self.defaults) != {"chat", "responses", "images"}
            or self.defaults["images"] != IMAGE
            or any(
                k not in ROUTES or k == IMAGE for k in (self.defaults["chat"], self.defaults["responses"])
            )
        ):
            raise ValueError("Invalid endpoint defaults")
        for alias, route in self.aliases.items():
            if alias in ROUTES or route not in ROUTES or ".." in alias or not alias:
                raise ValueError("Invalid alias")
        for policy in self.key_policies.values():
            if policy.scopes - SCOPES or policy.allowed_routes - set(ROUTES):
                raise ValueError("Unknown scope or route")
        return self


class Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        return unique(self.construct_pairs(node, deep=deep))


def load_config(path):
    with Path(path).open(encoding="utf-8") as stream:
        return Settings.model_validate(yaml.load(stream, Loader=Loader))
