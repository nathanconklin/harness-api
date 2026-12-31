"""Own one interactive session, from live qualification to the last worker exit."""

import asyncio
import contextlib
import os
import secrets
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
from pathlib import Path

import httpx
import uvicorn
import yaml

from . import application_key
from .adapters.diagnostics import verification
from .adapters.probe import startup_check
from .app import create_app
from .cli import server_options
from .common import Fault, require
from .config import CODEX, load_config, profile
from .platforms.relay import credential_profile, provider_relay
from .services.local_dashboard import local_origin
from .startup_setup import QUALIFY, ask, configure, dashboard_key, notify, private_dir, saved_key
from .storage import atomic
from .terminal import Dashboard


@contextlib.contextmanager
def reserve(server):
    family = socket.AF_INET6 if server.bind == "::1" else socket.AF_INET
    with socket.socket(family) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((server.bind, server.port))
        except OSError:
            raise Fault(
                503,
                "port_unavailable",
                f"Cannot bind {server.bind} port {server.port}. Check for another running API.",
            ) from None
        yield listener


def local_client(server, key, tls, startup_token=None):
    # Connect directly to the reserved address, even on dual-stack machines.
    # Use localhost for certificate verification and the HTTP Host header.
    async def set_sni(request):
        request.extensions["sni_hostname"] = "localhost"

    host = "[::1]" if server.bind == "::1" else server.bind
    return httpx.AsyncClient(
        base_url=f"https://{host}:{server.port}/v1/",
        headers={
            "Host": local_origin(server).removeprefix("https://"),
            "Authorization": "Bearer " + key,
            **({"X-Harness-Startup": startup_token} if startup_token else {}),
        },
        event_hooks={"request": [set_sni]},
        verify=tls,
        timeout=10,
        trust_env=False,
    )


def verify_tls(server, client):
    """Check chain, dates, hostname and key pairing before spending Codex capacity."""
    incoming, outgoing, replies, requests = (ssl.MemoryBIO() for _ in range(4))
    host = server.wrap_bio(incoming, outgoing, server_side=True)
    device = client.wrap_bio(replies, requests, server_hostname="localhost")
    for _ in range(10):
        try:
            device.do_handshake()
            return
        except ssl.SSLWantReadError:
            incoming.write(requests.read())
        with contextlib.suppress(ssl.SSLWantReadError):
            host.do_handshake()
        replies.write(outgoing.read())
    raise ssl.SSLError("Local handshake did not finish.")


async def discover(api):
    models = (await api.get("models")).raise_for_status().json()
    caps = (await api.get("harness/capabilities")).raise_for_status().json()
    require(
        any(model["id"] == CODEX for model in models["data"])
        and caps["simulation"] is False
        and any(
            m["id"] == CODEX and m["available"] and m["transport"] in {"codex-cli", "codex-app-server"}
            for m in caps["models"]
        ),
        503,
        "discovery_failed",
        "Live text discovery failed. Check model settings and device permissions.",
    )
    (await api.get("harness/dashboard")).raise_for_status()
    page = await api.get(api.base_url.copy_with(path="/dashboard"))
    page.raise_for_status()
    require("dashboard.js" in page.text, 503, "dashboard_missing", "Reinstall the web dashboard assets.")


async def until_exit(work, watch, failure=None):
    """Always join both tasks, including on an exception or cancellation from the outer owner."""
    task = asyncio.create_task(work)
    watcher = asyncio.create_task(watch)
    try:
        done, _ = await asyncio.wait((task, watcher), return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            watcher.result()
            if failure:
                raise Fault(503, "component_stopped", failure)
        else:
            return task.result()
    finally:
        for child in (task, watcher):
            if not child.done():
                child.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)


async def terminal(app, api, url):
    """Only the owner can open the startup gate. An attached terminal is a normal API client."""
    try:
        await discover(api)
    except (TimeoutError, httpx.TimeoutException):
        raise Fault(
            504, "https_timeout", "Local HTTPS discovery timed out. Check the private listener."
        ) from None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise Fault(
                403, "dashboard_access", "Check the local dashboard key and its permissions."
            ) from None
        raise Fault(
            503, "https_status", f"Local HTTPS discovery returned HTTP {exc.response.status_code}."
        ) from None
    deadline = asyncio.timeout(15)
    activation_error = None

    def ready():
        nonlocal activation_error
        deadline.reschedule(None)
        if app is None:
            notify("attached")
        else:
            if pending := app.state.codex_switch:
                try:
                    pending.activate()
                except (Fault, OSError, ValueError) as error:
                    activation_error = error
                    board.exit()
                    return
            del api.headers["X-Harness-Startup"]
            app.state.startup_token = None
            atomic(app.state.launcher_pid, str(os.getpid()).encode())
            notify("ready")

    board = Dashboard(api, dashboard_url=url, ready=ready, attached=app is None)
    if app is not None:
        board.version_notice = app.state.codex_notice
    try:
        async with deadline:
            await board.run_async()
    except TimeoutError:
        if not deadline.expired():
            raise
    if activation_error:
        raise activation_error
    require(
        not deadline.expired(),
        503,
        "terminal_timeout",
        "The dashboard did not display live data within 15s.",
    )
    require(board.return_code in (None, 0), 503, "terminal_failed", "Dashboard exited unexpectedly.")


async def attach(cfg, key_path):
    """Connect to the owner's authenticated loopback API without starting any workers."""
    server = cfg.server
    require(
        server.access != "internet" and "localhost" in server.trusted_hosts,
        400,
        "private_only",
        "Use the private localhost listener for this dashboard.",
    )
    key = saved_key(server, key_path)
    require(key, 401, "missing_key", "The local dashboard key is unavailable. Check the first terminal.")
    tls = ssl.create_default_context(cafile=os.environ.get("HARNESS_CA") or server.dashboard_ca)
    async with local_client(server, key, tls) as api:
        await terminal(None, api, local_origin(server) + "/dashboard")


async def serve_session(app, server, listener, tls, key, effective, public=None):
    cfg = app.state.runs.cfg
    print("Testing live Codex with one short prompt (up to 60 seconds for the reply)…", flush=True)
    with verification(cfg, app.state.launcher_pid.parent, "startup") as trace:
        await startup_check(app.state.runs.router.registry, effective, trace=trace)
    url = local_origin(cfg.server) + "/dashboard"
    print(f"Codex passed. Checking HTTPS and dashboard access at {url}…", flush=True)
    # The outer owner runs the FastAPI lifespan once and handles all signals.
    server.lifespan = server.config.lifespan_class(server.config)
    app.state.startup_token = secrets.token_hex(32)
    await server.startup(sockets=[listener])
    try:
        async with local_client(cfg.server, key, tls, app.state.startup_token) as api:
            if public is None:
                await until_exit(terminal(app, api, url), server.main_loop(), "The HTTPS server stopped.")
            else:
                external, sock, gate = public
                external.lifespan = external.config.lifespan_class(external.config)
                await external.startup(sockets=[sock])
                try:
                    live = until_exit(
                        terminal(app, api, url), server.main_loop(), "The private HTTPS server stopped."
                    )
                    await until_exit(live, gate.watch(external), "The public HTTPS server stopped.")
                finally:
                    app.state.startup_token = secrets.token_hex(32)
                    await external.shutdown()
    finally:
        app.state.startup_token = secrets.token_hex(32)
        await server.shutdown()


async def lifetime(cfg, key_path, *, pending=None):
    from .codex_upgrade import version_notice

    app = create_app(cfg)
    app.state.codex_switch = pending
    app.state.codex_notice = version_notice(cfg)
    if app.state.codex_notice:
        print(app.state.codex_notice, flush=True)
    options = server_options(cfg)
    options["log_level"] = "error"
    config = uvicorn.Config(app, lifespan="off", **options)
    config.load()
    server = uvicorn.Server(config)
    tls = ssl.create_default_context(cafile=os.environ.get("HARNESS_CA") or cfg.server.dashboard_ca)
    verify_tls(config.ssl, tls)
    print("Local TLS certificate and key check passed.", flush=True)
    with reserve(cfg.server) as listener:
        # Keep the relay alive through worker shutdown. Acquire the database lock
        # before touching any relay socket or spending provider capacity.
        async with contextlib.AsyncExitStack() as resources, app.router.lifespan_context(app):
            app.state.launcher_pid = key_path.with_name("launcher.pid")
            resources.callback(app.state.launcher_pid.unlink, missing_ok=True)
            svc = app.state.runs
            registry = svc.router.registry
            require(
                registry.available(CODEX),
                503,
                "live_required",
                registry.errors.get(CODEX, "") + " " + QUALIFY,
            )
            public = None
            if cfg.internet.enabled:
                from .internet import public_server

                external, gate = public_server(app, cfg, registry)
                sock = resources.enter_context(reserve(cfg.internet))
                public = external, sock, gate
                print(f"Public API enabled via TCP passthrough for {cfg.internet.hostname}.", flush=True)
            profile_dir = credential_profile(cfg)
            key, kid, effective = dashboard_key(svc, key_path)
            owner = svc.auth.current(kid).owner
            mode = cfg.web_search.mode
            if mode != "disabled":
                search = svc.router.search.get("native")
                qualified = search.capabilities(
                    CODEX, effective["underlying_model"], effective["reasoning_effort"], "normal", mode
                )
                print(
                    f"Native search default {mode}. "
                    + (
                        "Qualified for the default text model."
                        if qualified
                        else "Unavailable for the default text model. Ordinary chat remains available."
                    ),
                    flush=True,
                )
            try:
                application_key.setup(svc.auth, owner, ask)
            except (Fault, OSError) as exc:
                if isinstance(exc, Fault) and (exc.code == "cancelled" or exc.status >= 500):
                    raise
                # A problem with the client file must not disable independent device keys.
                detail = exc.message if isinstance(exc, Fault) else "Check project .env permissions."
                print(f"Application key setup incomplete. {detail}", flush=True)
            app.state.pairing.enable_launcher(kid)
            print("Checking the private provider relay and worker isolation…", flush=True)
            relay = await resources.enter_async_context(provider_relay(profile_dir))
            work = serve_session(app, server, listener, tls, key, effective, public)
            if relay is None:
                await work
            else:
                await until_exit(work, relay.wait(), "The Codex provider relay stopped unexpectedly.")


async def supervise(cfg, key_path, *, owner_pid=None, pending=None):
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    with contextlib.ExitStack() as stack:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(sig, stop.set)
            stack.callback(loop.remove_signal_handler, sig)
        # Watch the terminal forwarder in either shell. An extra dashboard also
        # belongs to this exact owner process, even if the API restarts quickly.
        for pid in filter(None, (os.environ.get("HARNESS_LAUNCHER_PID"), owner_pid)):
            fd = os.pidfd_open(int(pid))
            stack.callback(os.close, fd)
            loop.add_reader(fd, stop.set)
            stack.callback(loop.remove_reader, fd)
        work = attach(cfg, key_path) if owner_pid else lifetime(cfg, key_path, pending=pending)
        await until_exit(work, stop.wait())


def claim_installation(fd, marker):
    """Hold the installation lock through shutdown, or wait for its owner's first render."""
    import fcntl

    def acquired():
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    if acquired():
        marker.unlink(missing_ok=True)
        return None
    require(
        os.getenv("HARNESS_QUALIFY") not in ("1", "image", "upgrade", "rollback"),
        409,
        "already_running",
        "Stop Harness API in the first terminal before requalifying.",
    )
    if not marker.is_file():
        print("Waiting for the first dashboard. Complete any setup in its terminal.", flush=True)
    deadline = time.monotonic() + 120
    while not marker.is_file():
        require(
            time.monotonic() < deadline,
            503,
            "owner_starting",
            "Wait for the first dashboard to open, then retry.",
        )
        time.sleep(0.25)
        if acquired():
            raise Fault(503, "owner_stopped", "The first launcher stopped. Check its terminal.")
    owner = int(marker.read_text())
    require(owner > 0, 503, "owner_stopped", "Restart the first launcher.")
    return owner


def launch(config_path):
    path = Path(config_path).expanduser().resolve()
    private = path.parent / "private"
    private_dir(path.parent)
    private_dir(private)
    fd = os.open(private, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        owner = claim_installation(fd, private / "launcher.pid")
        if (mode := os.getenv("HARNESS_QUALIFY")) in ("upgrade", "rollback"):
            from .codex_upgrade import switch

            with switch(path, mode == "rollback", ask) as pending:
                asyncio.run(supervise(pending.cfg, private / "dashboard.key", pending=pending))
            print(
                f"Harness API stopped. Codex {pending.cfg.harnesses['codex'].qualified_version} selected."
            )
            return
        if os.getenv("HARNESS_QUALIFY") == "image":
            from .qualification import qualify_image

            qualify_image(path, ask)
            notify("qualified")
            return
        if owner is not None:
            print("Attaching to Harness API. Q closes only this dashboard.", flush=True)
            asyncio.run(supervise(load_config(path), private / "dashboard.key", owner_pid=owner))
            print("Extra dashboard closed.")
            return
        print("Checking the WSL installation, TLS, login and live qualification…", flush=True)
        cfg, key_path = configure(path)
        asyncio.run(supervise(cfg, key_path))
        print("Harness API and both dashboards stopped.")
    finally:
        os.close(fd)


def start(config_path):
    require(
        profile() == "wsl2" and sys.stdin.isatty() and sys.stdout.isatty(),
        400,
        "terminal_required",
        "Run ./start.sh in an interactive WSL 2 terminal or .\\start.ps1 in Windows PowerShell.",
    )
    try:
        launch(config_path)
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("Startup cancelled.") from None
    except Fault as exc:
        raise SystemExit(
            f"{exc.message} ({exc.code}) See docs/operations.md and retry ./start.sh or .\\start.ps1."
        ) from None
    except (ssl.SSLError, httpx.HTTPError):
        raise SystemExit(
            "Local HTTPS check failed. Verify localhost TLS, server.dashboard_ca and dashboard key permissions."
        ) from None
    except TimeoutError:
        raise SystemExit(
            "Startup operation timed out. Check the last reported step in this terminal."
        ) from None
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(
            f"Codex version check timed out after {exc.timeout}s. Check the native executable."
        ) from None
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        yaml.YAMLError,
        OSError,
        RuntimeError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ):
        raise SystemExit(
            f"Cannot start. Check {config_path}, private paths, isolation and the supervisor lock. See docs/operations.md."
        ) from None
