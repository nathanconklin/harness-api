"""Interactive, restartable setup for the private WSL installation."""

import contextlib
import getpass
import json
import os
import re
import signal
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from .adapters import Registry, hash_file
from .common import Fault, require, uid
from .config import CODEX, CODEX_DEFAULT_EFFORT, Loader, Settings, load_config
from .platforms.wsl import require_native
from .security import init_secret
from .services.local_dashboard import local_origin
from .storage import atomic

QUALIFY = "Follow the qualification steps in docs/isolation.md, then run ./start.sh in WSL 2 or .\\start.ps1 in PowerShell."


def notify(state):
    """A separate PowerShell window receives only a non-secret status word."""
    path = os.environ.get("HARNESS_START_NOTICE")
    if (
        path
        and re.fullmatch(r"harness-[0-9a-f-]{36}\.status", Path(path).name)
        and Path(path).is_dir()
        and not Path(path).is_symlink()
    ):
        (Path(path) / state).touch()


def ask(prompt, default="", *, secret=False):
    notify("setup")
    with contextlib.ExitStack() as handlers:
        # No workers are running during setup. Interrupt blocking console input
        # immediately even when the asyncio owner has installed signal callbacks.
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            old = signal.signal(sig, signal.default_int_handler)
            handlers.callback(signal.signal, sig, old)
        try:
            read = getpass.getpass if secret else input
            return read(prompt + (f" [{default}]" if default else "") + " > ").strip() or default
        except KeyboardInterrupt:
            raise Fault(400, "cancelled", "Setup cancelled.") from None


def private_dir(folder):
    require_native(folder.resolve())
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    require(
        not folder.is_symlink() and info.st_uid == os.getuid() and not info.st_mode & 0o077,
        400,
        "private_directory",
        f"Use a private directory owned by this account (chmod 700 {folder}).",
    )


def local_certificate(folder):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    cert, key = folder / "localhost.pem", folder / "localhost.key"
    require(
        not cert.exists() and not key.exists(),
        400,
        "tls_exists",
        "Existing localhost certificate files found. Supply their paths or move them before retrying.",
    )
    private = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    public = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(private, hashes.SHA256())
    )
    atomic(
        key,
        private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ),
    )
    atomic(cert, public.public_bytes(serialization.Encoding.PEM))
    print(f"Trust the public certificate {cert} in your clients. Keep localhost.key private.")
    return str(cert), str(key), str(cert)


def setup_tls(folder, server):
    print("HTTPS needs a certificate for localhost. Enter absolute WSL paths.")
    cert = ask("Certificate chain PEM (Enter to create a local-only certificate)")
    if cert:
        key = ask("Private key PEM")
        ca = ask("CA bundle PEM (Enter for system trust)") or None
        require(
            all(Path(p).is_absolute() and Path(p).is_file() for p in (cert, key, ca) if p) and key,
            400,
            "tls_required",
            "Supply existing certificate and private key paths.",
        )
    else:
        cert, key, ca = local_certificate(folder)
        server.update(access="loopback", trusted_hosts=["localhost"])
    server.update(certificate=cert, private_key=key, dashboard_ca=ca)
    server["trusted_hosts"] = [s for s in server.get("trusted_hosts", ["localhost"]) if "<" not in s]


def setup_route(base, data, force=False):
    existing = base / "private/qualification.json"
    choice = (
        "auto"
        if force
        else ask(
            "Qualification JSON path or auto for guided live checks",
            str(existing) if existing.exists() else "auto",
        )
    )
    if choice == "auto":
        from .qualification import guided

        return guided(base, data, ask)
    report_path = Path(choice)
    require(report_path.is_absolute() and report_path.is_file(), 400, "no_report", QUALIFY)
    try:
        report = json.loads(report_path.read_text())[CODEX]
    except (KeyError, TypeError, ValueError, OSError):
        raise Fault(
            400, "invalid_report", "Cannot read the text qualification report. " + QUALIFY
        ) from None
    require(report.get("live_verified") is True and report.get("models"), 400, "not_qualified", QUALIFY)
    binary = ask("Absolute path to the qualified native Codex executable")
    launcher = ask("Reviewed isolation launcher", str(base / "bin/codex-cli-linux.py"))
    models = report["models"]
    model = ask("Default text model " + json.dumps(list(models)), next(iter(models)))
    require(model in models and models[model], 400, "unknown_model", QUALIFY)
    verified = models[model]
    default = CODEX_DEFAULT_EFFORT if CODEX_DEFAULT_EFFORT in verified else verified[0]
    effort = ask("Reasoning effort " + json.dumps(verified), default)
    data["isolation"].update(
        qualification=str(report_path),
        launcher={"wsl2": launcher},
        launcher_sha256={"wsl2": report["launcher_sha256"]},
    )
    data["harnesses"]["codex"].update(
        text_transport=report["transport"],
        executable={"wsl2": binary},
        credential_ref=report["credential_ref"],
        qualified_version=report["version"],
        default_model=model,
        default_reasoning_effort=effort,
        models={
            model: {
                "efforts": models[model],
                "default_effort": effort,
                "tokenizer": report.get("tokenizers", {}).get(model),
            }
        },
        image_orchestrator=None,
        image_generator=None,
    )
    registry = Registry(Settings.model_validate(data))
    require(registry.available(CODEX), 503, "not_qualified", registry.errors.get(CODEX, "") + " " + QUALIFY)


def load_installation(path):
    path = Path(path).expanduser().resolve()
    base = path.parent
    private = base / "private"
    private_dir(base)
    private_dir(private)
    require(
        path.is_file(),
        400,
        "no_config",
        "Run ./start.sh in WSL 2 or .\\start.ps1 in PowerShell from the project root.",
    )
    cfg = load_config(path)
    require(
        not private.is_relative_to(cfg.data_root),
        400,
        "unsafe_storage",
        "Keep private dashboard credentials outside the data root.",
    )
    require(
        cfg.execution_profile == "wsl2" and cfg.server.access != "internet",
        400,
        "private_only",
        "Use a private loopback or personal VPN installation on WSL 2.",
    )
    # A fixture may still have the example model placeholders. Never run the
    # live setup wizard against that installation or rewrite its configuration.
    database = cfg.data_root / "harness.sqlite3"
    if database.is_file():
        with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            mode = db.execute("SELECT value FROM instance WHERE name='backend'").fetchone()
        require(
            mode is None or mode == ("live",),
            400,
            "fixture_database",
            "Choose a separate live installation with --root or -WslRuntimeRoot. This database uses the fixture.",
        )
        require(
            cfg.verifier_secret.is_file(),
            503,
            "verifier_missing",
            "Restore the original verifier secret before opening this database.",
        )
    return cfg


def configure(path):
    path = Path(path).expanduser().resolve()
    base = path.parent
    private = base / "private"
    cfg = load_installation(path)
    if not cfg.server.certificate or str(cfg.server.certificate).startswith("<"):
        data = yaml.load(path.read_text(), Loader=Loader)
        setup_tls(private, data.setdefault("server", {}))
        Settings.model_validate(data)
        atomic(path, yaml.safe_dump(data, sort_keys=False).encode())
        cfg = load_config(path)
    require(
        "localhost" in cfg.server.trusted_hosts,
        400,
        "localhost_required",
        "Include localhost in server.trusted_hosts and the TLS certificate.",
    )
    harness = cfg.harnesses.get("codex")
    force = os.environ.get("HARNESS_QUALIFY") == "1"
    pinned = Path(cfg.isolation.launcher.get("wsl2", ""))
    packaged = Path(sys.prefix) / "share/harness-api/codex-cli-linux.py"
    if (
        not force
        and harness
        and harness.enabled
        and pinned.parent == base / "bin"
        and re.fullmatch(r"codex-cli-[0-9a-f]{16}\.py", pinned.name)
        and packaged.is_file()
        and cfg.isolation.launcher_sha256.get("wsl2") != hash_file(packaged)
    ):
        print("The packaged Codex controller changed. Review the new launcher before requalifying.")
        force = True
    if harness and harness.enabled and (force or harness.default_model == "<CODEX_MODEL>"):
        data = yaml.load(path.read_text(), Loader=Loader)
        setup_route(base, data, force)
        atomic(path, yaml.safe_dump(data, sort_keys=False).encode())
        cfg = load_config(path)
    require(harness and harness.enabled, 400, "codex_disabled", "Enable and qualify Codex. " + QUALIFY)
    if not cfg.verifier_secret.exists():
        init_secret(cfg.verifier_secret)
    return cfg, private / "dashboard.key"


def check_key(svc, key):
    who = svc.auth.verify(["Bearer " + key], "local-terminal")
    who.need("models:read", "dashboard:read", "conversations:read")
    return key, who.kid, svc.router.settings(who, {"model": CODEX}, "chat")["effective"]


def saved_key(server, path, *, allow_keyring=True):
    """Read a local dashboard credential without opening or changing the database."""
    key = os.environ.get("HARNESS_API_KEY")
    if not key and path.exists():
        info = path.lstat()
        require(
            path.is_file()
            and not path.is_symlink()
            and info.st_uid == os.getuid()
            and not info.st_mode & 0o077,
            400,
            "unsafe_key",
            "Protect private/dashboard.key with mode 0600.",
        )
        key = path.read_text().strip()
    if not key and allow_keyring:
        try:
            import keyring
        except ImportError:
            pass
        else:
            try:
                key = keyring.get_password("Harness API", local_origin(server) + "/v1")
            except keyring.errors.KeyringError:
                pass
    return key


def dashboard_key(svc, path):
    existing = svc.db.sql("SELECT 1 FROM owners").fetchone()
    key = saved_key(svc.cfg.server, path, allow_keyring=bool(existing))
    if key:
        return check_key(svc, key)
    if existing:
        key = ask("Existing local device API key (saved privately in WSL)", secret=True)
        checked = check_key(svc, key)
        atomic(path, key.encode())
        return checked
    name = ask("First owner name for the personal dashboard", "personal")
    owner = uid("owner")
    with svc.db.tx():
        svc.db.sql("INSERT INTO owners VALUES(?,?)", owner, name)
        key = svc.auth.issue(owner, "local-terminal")
        checked = check_key(svc, key)
        atomic(path, key.encode())
    print(f"Saved the local device key privately in {path}. Issue separate keys for other applications.")
    return checked
