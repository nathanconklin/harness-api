import asyncio
import contextlib
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException

from .adapters import Registry
from .adapters.mock import configure
from .api import dashboard, inference, resources
from .common import Clock, Fault, require, uid
from .routing import Router
from .security import Auth
from .services.monitor import Monitor
from .services.runs import Runs
from .storage import Store


def error(e):
    return JSONResponse(
        e.body(), status_code=e.status, headers={"WWW-Authenticate": "Bearer"} if e.status == 401 else {}
    )


class Gate:
    def __init__(self, app, service, testing):
        self.app = app
        self.service = service
        self.testing = testing

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        svc = self.service.state.runs
        server = svc.cfg.server
        rid = uid("req")
        started = False
        who = None

        async def emit(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message["headers"].extend(
                    [
                        (b"x-request-id", rid.encode()),
                        (b"cache-control", b"no-store"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-accel-buffering", b"no"),
                    ]
                )
            await send(message)

        try:
            startup = getattr(self.service.state, "startup_token", None)
            if startup is not None:
                require(
                    scope["method"] == "GET"
                    and scope["path"]
                    in {"/v1/models", "/v1/harness/capabilities", "/v1/harness/dashboard", "/dashboard"}
                    and headers.get("x-harness-startup") == startup,
                    503,
                    "starting",
                    "Harness API is starting or stopping.",
                )
            public = scope.get("harness.public", False)
            if not self.testing and not public:
                require(scope["scheme"] == "https", 400, "tls_required", "HTTPS required.")
                require(
                    headers.get("host", "").removesuffix(":" + str(server.port)) in server.trusted_hosts,
                    400,
                    "invalid_host",
                    "Untrusted host.",
                )

            peer = (scope.get("client") or ["unknown"])[0]
            certificate = scope.get("client_cert_sha256")
            if public:
                peer = certificate
            if server.access == "internet":
                require(certificate, 401, "client_certificate", "Enrolled certificate required.")
            browser, who = (
                (False, None) if public else self.service.state.pairing.authenticate(scope, headers)
            )
            if not browser:
                who = svc.auth.verify(headers.getlist("authorization"), peer, certificate)
                who.check_endpoint(scope["method"], scope["path"])
            scope.setdefault("state", {})["who"] = who
            for name in (
                "idempotency-key",
                "x-harness-conversation-id",
                "x-harness-turn-id",
                "x-harness-underlying-model",
                "x-harness-session-mode",
                "x-harness-interaction-mode",
                "x-harness-search-evidence",
                "x-harness-text-idle-seconds",
                "if-match",
            ):
                require(len(headers.getlist(name)) <= 1, param=name)
            if "x-harness-interaction-mode" in headers:
                require(
                    scope["method"] == "POST"
                    and scope["path"] == "/v1/chat/completions"
                    and headers["x-harness-interaction-mode"] == "stateless"
                    and "x-harness-session-mode" not in headers,
                    400,
                    "invalid_interaction_mode",
                    "Use stateless on an ordinary Codex Chat request.",
                    "X-Harness-Interaction-Mode",
                )
            if "x-harness-session-mode" in headers:
                require(
                    scope["method"] == "POST"
                    and scope["path"] in ("/v1/chat/completions", "/v1/responses", "/v1/images/generations")
                    and headers["x-harness-session-mode"] == "visual-once",
                    400,
                    "invalid_session_mode",
                    "Use visual-once on a new text or image request.",
                    "X-Harness-Session-Mode",
                )
            maximum = svc.cfg.limits.max_request
            if (
                scope["path"] in ("/v1/files", "/v1/harness/conversations/import")
                or scope["method"] == "PUT"
            ):
                maximum = svc.cfg.limits.max_upload + 65536
            length = headers.get("content-length", "0")
            require(
                length.isdigit() and len(length) < 15 and int(length) <= maximum,
                413,
                "request_limit",
                "Request too large.",
            )
            total = 0

            async def bounded():
                nonlocal total
                msg = await receive()
                total += len(msg.get("body", b""))
                require(total <= maximum, 413, "request_limit", "Request too large.")
                return msg

            await self.app(scope, bounded, emit)
        except Fault as e:
            if not started:
                await error(e)(scope, receive, emit)
        except (OSError, sqlite3.Error):
            if not started:
                await error(Fault(503, "storage_unavailable", "Protected storage unavailable."))(
                    scope, receive, emit
                )


async def maintenance(runs, monitor):
    from .search.policy import revalidate

    next_scan = next_expiry = 0
    while True:
        await asyncio.sleep(1)
        db = runs.db
        await runs.expire_tool_waits()
        if db.clock.mono() >= next_expiry:
            db.expire_search_details()
            next_expiry = db.clock.mono() + 60
        if db.clock.mono() >= next_scan:
            monitor.observe()
            next_scan = db.clock.mono() + 2
        for cid, lease in list(runs.sessions.live.items()):
            if lease.search_run:
                try:
                    active = db.run(lease.search_run)
                    revalidate(runs.router, runs.auth.current(active["kid"]), active)
                except Fault:
                    lease.driver.healthy = False
                    if task := runs.tasks.get(cid):
                        if lease.state == "busy":
                            task.cancel()
            if cid in runs.revisions.live:
                try:
                    runs.auth.current(runs.revisions.live[cid][0]["kid"])
                    require(
                        lease.driver.healthy and not getattr(lease.driver, "completed", None),
                        503,
                        "revision_expired",
                    )
                except Fault:
                    runs.revisions.lost(cid)
            if lease.state == "idle" and not lease.driver.healthy:
                async with runs.sessions.locks[cid]:
                    if runs.sessions.live.get(cid) is lease and lease.state == "idle":
                        await runs.sessions.stop_locked(
                            cid, "unhealthy", keep_deadline=runs.sessions.protected(cid)
                        )
        for row in db.sql("SELECT data FROM runs WHERE status IN ('queued','running')").fetchall():
            import json

            r = json.loads(row[0])
            try:
                revalidate(runs.router, runs.auth.current(r["kid"]), r)
            except Fault:
                if r["status"] == "running":
                    if task := runs.tasks.get(r["conversation_id"]):
                        task.cancel()
                else:
                    runs.transition(r, "interrupted")
        if runs.cfg.event_retention_days:
            cutoff = db.clock.now() - runs.cfg.event_retention_days * 86400
            db.sql(
                """DELETE FROM search_turns WHERE created<? AND state IN ('settled','interrupted')
                      AND rid IN (SELECT id FROM runs WHERE status IN ('cancelled','completed','failed') AND created<?)
                      AND NOT EXISTS(SELECT 1 FROM events e WHERE e.rid=search_turns.rid AND ts>=?)""",
                cutoff,
                cutoff,
                cutoff,
            )
            db.sql("""DELETE FROM search_sources WHERE NOT EXISTS
                       (SELECT 1 FROM search_action_sources e WHERE e.source_id=search_sources.id)""")
            db.sql(
                """DELETE FROM events WHERE ts<? AND seq<(SELECT max(e.seq) FROM events e WHERE e.cid=events.cid)
            AND cid NOT IN (SELECT cid FROM runs WHERE status NOT IN ('cancelled','completed','failed'))""",
                db.clock.now() - runs.cfg.event_retention_days * 86400,
            )
        if runs.cfg.conversation_retention_days:
            for row in db.sql(
                "SELECT id FROM conversations WHERE modified<?",
                db.clock.now() - runs.cfg.conversation_retention_days * 86400,
            ).fetchall():
                cid = row[0]
                if not db.pending(cid) and cid not in runs.sessions.live and cid not in runs.tasks:
                    runs.files.delete_conversation(db.conv(cid))


def create_app(settings, *, simulation=False, testing=False, clock=None, enrollment=None):
    cfg = configure(settings) if simulation else settings
    if cfg.server.access == "internet" and (not cfg.server.client_ca or simulation or testing):
        raise ValueError("Internet mode requires mutual TLS and a qualified live deployment.")
    registry = Registry(cfg, simulation)

    @asynccontextmanager
    async def lifespan(app):
        db = Store(cfg, clock or Clock(), supervisor=True)
        try:
            mode = "fixture" if simulation else "live"
            db.sql("INSERT OR IGNORE INTO instance VALUES('backend',?)", mode)
            if db.sql("SELECT value FROM instance WHERE name='backend'").fetchone()[0] != mode:
                raise ValueError("Live execution and offline fixtures require separate data roots.")
            auth = Auth(db)
            auth.mac("")
            svc = Runs(db, Router(cfg, registry), auth)
            svc.reconcile()
            await svc.expire_tool_waits()
            app.state.runs = svc
            app.state.subscribers = {}
            app.state.pairing = dashboard.Pairing(svc, enrollment)
            app.state.monitor = Monitor(svc)
            app.state.monitor.observe()
            watcher = asyncio.create_task(maintenance(svc, app.state.monitor))
            try:
                yield
            finally:
                watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher
                await svc.shutdown()
        finally:
            db.close()

    app = FastAPI(
        lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False
    )
    app.add_middleware(Gate, service=app, testing=testing)

    @app.exception_handler(Fault)
    async def fault(request: Request, e):
        return error(e)

    @app.exception_handler(RequestValidationError)
    async def validation(request: Request, e):
        return error(Fault(400, "invalid_request", "Invalid request."))

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, e):
        return error(Fault(e.status_code, "http_error", "Request rejected."))

    app.include_router(dashboard.router)
    app.include_router(inference.router, prefix="/v1")
    app.include_router(resources.router, prefix="/v1")
    return app
