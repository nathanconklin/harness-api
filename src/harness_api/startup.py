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

import httpx
import uvicorn
import yaml

from .adapters.probe import startup_check
from .app import create_app
from .cli import server_options
from .common import Fault, require
from .config import CODEX, profile
from .platforms.relay import credential_profile, provider_relay
from .services.local_dashboard import local_origin
from .startup_setup import QUALIFY, configure, dashboard_key, notify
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


def local_client(server, key, tls, startup_token):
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
            "X-Harness-Startup": startup_token,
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
            m["id"] == CODEX and m["available"] and m["transport"] == "codex-cli" for m in caps["models"]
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
    await discover(api)
    async with asyncio.timeout(15) as deadline:

        def ready():
            deadline.reschedule(None)
            del api.headers["X-Harness-Startup"]
            app.state.startup_token = None
            notify("ready")

        board = Dashboard(api, dashboard_url=url, ready=ready)
        await board.run_async()
        require(
            not deadline.expired(),
            503,
            "terminal_timeout",
            "The terminal did not display live data in time.",
        )
        require(board.return_code in (None, 0), 503, "terminal_failed", "Dashboard exited unexpectedly.")


async def serve_session(app, server, listener, tls, key, effective, public=None):
    cfg = app.state.runs.cfg
    print("Testing live Codex with one short prompt (up to 60 seconds for the reply)…", flush=True)
    try:
        await startup_check(app.state.runs.router.registry, effective)
    except TimeoutError:
        raise Fault(
            503, "codex_timeout", "Codex timed out. Check login, relay and quota before retrying."
        ) from None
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


async def lifetime(cfg, key_path):
    app = create_app(cfg)
    options = server_options(cfg)
    options["log_level"] = "error"
    config = uvicorn.Config(app, lifespan="off", **options)
    config.load()
    server = uvicorn.Server(config)
    tls = ssl.create_default_context(cafile=os.environ.get("HARNESS_CA") or cfg.server.dashboard_ca)
    verify_tls(config.ssl, tls)
    with reserve(cfg.server) as listener:
        # Keep the relay alive through worker shutdown. Acquire the database lock
        # before touching any relay socket or spending provider capacity.
        async with contextlib.AsyncExitStack() as resources, app.router.lifespan_context(app):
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
            key, effective = dashboard_key(svc, key_path)
            print("Checking the private provider relay and worker isolation…", flush=True)
            relay = await resources.enter_async_context(provider_relay(profile_dir))
            work = serve_session(app, server, listener, tls, key, effective, public)
            if relay is None:
                await work
            else:
                await until_exit(work, relay.wait(), "The Codex provider relay stopped unexpectedly.")


async def supervise(cfg, key_path):
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    with contextlib.ExitStack() as stack:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(sig, stop.set)
            stack.callback(loop.remove_signal_handler, sig)
        # systemd-run owns the Windows-facing PTY. Also stop if the forwarder
        # vanishes without delivering a hangup to the inner terminal.
        if pid := os.environ.get("HARNESS_LAUNCHER_PID"):
            fd = os.pidfd_open(int(pid))
            stack.callback(os.close, fd)
            loop.add_reader(fd, stop.set)
            stack.callback(loop.remove_reader, fd)
        await until_exit(lifetime(cfg, key_path), stop.wait())


def start(config_path):
    require(
        profile() == "wsl2" and sys.stdin.isatty() and sys.stdout.isatty(),
        400,
        "terminal_required",
        "Run .\\start.ps1 from a private, interactive Windows terminal with WSL 2.",
    )
    print("Checking the WSL installation, TLS, login and live qualification…", flush=True)
    try:
        cfg, key_path = configure(config_path)
        asyncio.run(supervise(cfg, key_path))
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("Startup cancelled.") from None
    except Fault as exc:
        raise SystemExit(
            f"{exc.message} ({exc.code}) See docs/operations.md and retry .\\start.ps1."
        ) from None
    except (ssl.SSLError, httpx.HTTPError, TimeoutError):
        raise SystemExit(
            "Local HTTPS check failed. Verify localhost TLS, server.dashboard_ca and dashboard key permissions."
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
    print("Harness API and both dashboards stopped.")
