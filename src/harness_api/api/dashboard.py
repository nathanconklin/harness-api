"""Session-bound browser access to a narrow subset of the management API."""

import hmac
import math
import re
import secrets
from pathlib import Path

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse

from .. import application_key
from ..common import Fault, digest, fields, require
from ..services.local_dashboard import PROOF, READS, ROOT, LocalDashboard, check_local, check_transport
from .inference import body

router = APIRouter()
LOCAL = ("/dashboard/local/status", "/dashboard/local/challenge", "/dashboard/local/enroll")
LAUNCHER = "x-harness-local-dashboard"
REVEAL = ROOT + "/client-key/reveal"
COOKIE = "__Host-harness"
CODE_LIFETIME = 300
LIFETIME = 8 * 3600
PUBLIC = {
    "/dashboard": "index.html",
    "/dashboard/dashboard.js": "dashboard.js",
    "/dashboard/dashboard.css": "dashboard.css",
}
LOGIN = "/dashboard/login"
CONTROL = re.compile(
    r"/v1/harness/(?:sessions/conv_[a-f0-9]{32}/(?:start|stop|restart)|runs/run_[a-f0-9]{32}/(?:pause|resume|cancel))"
)
REVIEW = re.compile(r"/v1/harness/runs/run_[a-f0-9]{32}/recovery")


class Pairing:
    """Pairing codes, browser sessions and local control access live for one supervisor."""

    def __init__(self, svc, enrollment=None):
        self.local = LocalDashboard(svc, enrollment)
        self.svc = svc
        self.clock = svc.db.clock
        self.launcher = None
        self.code_key = secrets.token_bytes(32)
        self.codes = {}
        self.sessions = {}
        self.failures = {}

    def expire(self):
        for table in (self.codes, self.sessions, self.failures):
            for k, v in list(table.items()):
                if v[0] <= self.clock.mono():
                    del table[k]

    def enable_launcher(self, kid):
        # Only the terminal that starts the private listener sets this identity.
        self.launcher = (kid, secrets.token_urlsafe(32))

    def display_code(self, nonce):
        # Authorized terminals can reproduce the same code without storing it in cleartext.
        return hmac.digest(self.code_key, nonce, "sha256")[:6].hex().upper()

    def issue(self, who, *, reuse=False):
        who.need("dashboard:read", "conversations:read")
        self.expire()
        require(
            self.svc.cfg.server.access != "internet",
            403,
            "private_only",
            "Dashboard requires private access.",
        )
        now = self.clock.mono()
        for key, (expires, kid, nonce) in list(self.codes.items()):
            if kid == who.kid:
                if reuse and expires > now:
                    return dict(code=self.display_code(nonce), expires_in=math.ceil(expires - now))
                del self.codes[key]
        while True:
            nonce = secrets.token_bytes(16)
            code = self.display_code(nonce)
            if digest(code) not in self.codes:
                break
        self.svc.db.audit(who.kid, "dashboard.pair")
        self.codes[digest(code)] = (now + CODE_LIFETIME, who.kid, nonce)
        return dict(code=code, expires_in=CODE_LIFETIME)

    def redeem(self, peer, code):
        self.expire()
        until, n = self.failures.get(peer, (self.clock.mono() + 60, 0))
        require(n < 5, 429, "rate_limit_exceeded", "Wait a minute before retrying.")
        self.failures[peer] = (until, n + 1)
        entry = self.codes.pop(digest(code.strip().upper()), None) if isinstance(code, str) else None
        require(entry, 401, "pairing_invalid", "Invalid or expired pairing code.")
        who = self.svc.auth.current(entry[1])
        who.need("dashboard:read", "conversations:read")
        self.failures.pop(peer, None)
        token = secrets.token_urlsafe(32)
        self.sessions[digest(token)] = (self.clock.mono() + LIFETIME, who.kid, secrets.token_urlsafe(32))
        self.svc.db.audit(who.kid, "dashboard.login")
        return token

    def authenticate(self, scope, headers):
        request = Request(scope)
        path, method = scope["path"], scope["method"]
        origin = headers.get("origin")
        same = bool(
            origin and headers.get("host") and headers.getlist("origin") == ["https://" + headers["host"]]
        )
        if LAUNCHER in headers:
            check_local(self.svc.cfg.server, scope, headers)
            require(
                self.launcher is not None
                and headers.getlist(LAUNCHER) == ["1"]
                and PROOF not in headers
                and "cookie" not in headers
                and (same or headers.getlist("sec-fetch-site") == ["same-origin"]),
                403,
                "launcher_only",
                "Use the launcher on this computer or pair this browser.",
            )
            return self.browser_access(scope, headers, *self.launcher)
        if PROOF in headers or path in LOCAL:
            check_local(self.svc.cfg.server, scope, headers)
            if PROOF in headers:
                require(
                    method == "GET" and path in READS and len(headers.getlist(PROOF)) == 1,
                    403,
                    "read_only",
                    "Local dashboard access is read-only.",
                )
                challenge = self.local.verify(headers[PROOF], path)
                who = self.local.identity(challenge.public_key)
                scope.setdefault("state", {})["browser_mode"] = "local"
                return True, who
            require(
                method == "POST" and headers.get("content-type", "").split(";")[0] == "application/json"
            )
            return True, None
        page = path in PUBLIC or path.startswith("/dashboard/")
        token = request.cookies.get(COOKIE)
        if not page and (not token or "authorization" in headers):
            require(origin is None, 403, "browser_denied", "Use the authenticated backend.")
            return False, None
        require(
            self.svc.cfg.server.access != "internet",
            403,
            "private_only",
            "Dashboard requires private access.",
        )
        require(
            (origin is None and method == "GET") or same, 403, "origin_denied", "Use the dashboard origin."
        )
        if path in PUBLIC and method == "GET":
            return True, None
        if path == LOGIN and method == "POST":
            require(headers.get("content-type", "").split(";")[0] == "application/json")
            return True, None
        self.expire()
        sid = digest(token or "")
        session = self.sessions.get(sid)
        require(session, 401, "session_expired", "Pair this browser again.")
        _, kid, csrf = session
        return self.browser_access(scope, headers, kid, csrf, sid)

    def browser_access(self, scope, headers, kid, csrf, sid=None):
        path, method = scope["path"], scope["method"]
        require(
            (method == "GET" and (path in READS or REVIEW.fullmatch(path)))
            or (
                method == "POST"
                and (
                    CONTROL.fullmatch(path)
                    or (sid and path == "/dashboard/logout")
                    or (sid is None and path == REVEAL)
                )
            ),
            403,
            "forbidden",
            "Dashboard access only.",
        )
        who = self.svc.auth.current(kid)
        who.need("dashboard:read", "conversations:read")
        if method == "POST":
            require(
                len(headers.getlist("x-csrf-token")) == 1
                and hmac.compare_digest(headers["x-csrf-token"].encode(), csrf.encode()),
                403,
                "csrf",
                "Refresh the dashboard.",
            )
        scope.setdefault("state", {}).update(
            browser_mode="paired" if sid else "launcher", browser_session=sid, csrf=csrf
        )
        return True, who


@router.get("/dashboard")
@router.get("/dashboard/dashboard.js")
@router.get("/dashboard/dashboard.css")
async def assets(request: Request):
    path = Path(__file__).resolve().parents[1] / "web" / PUBLIC[request.scope["path"]]
    return FileResponse(
        path,
        headers={
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.post(ROOT + "/pair")
async def pair(request: Request):
    return request.app.state.pairing.issue(request.state.who)


@router.post(ROOT + "/pair/current")
async def current_pair(request: Request):
    return request.app.state.pairing.issue(request.state.who, reuse=True)


@router.post(REVEAL)
async def reveal_key(request: Request):
    pairing = request.app.state.pairing
    who = request.state.who
    mode = getattr(request.state, "browser_mode", None)
    require(
        pairing.launcher
        and who.kid == pairing.launcher[0]
        and mode in (None, "launcher")
        and "cookie" not in request.headers,
        403,
        "launcher_only",
        "Use the local launcher dashboard.",
    )
    if mode is None:
        # The authenticated terminal uses the same loopback listener without a browser Origin.
        check_transport(pairing.svc.cfg.server, request.scope, request.headers)
    with pairing.svc.db.tx():
        who = pairing.svc.auth.current(who.kid)
        who.need("dashboard:read", "conversations:read")
        try:
            token = application_key.reveal(pairing.svc.auth, who.owner)
        except (Fault, OSError):
            raise Fault(
                409, "key_unavailable", "Application key unavailable. Check .env and key setup."
            ) from None
        pairing.svc.db.audit(who.kid, "application_key.reveal")
    return {"api_key": token}


@router.post(LOGIN)
async def login(request: Request, response: Response):
    data = await body(request)
    token = request.app.state.pairing.redeem(
        request.client.host if request.client else "local", data.get("code")
    )
    response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite="strict", max_age=LIFETIME)
    return {"authenticated": True}


@router.post("/dashboard/local/status")
async def local_status(request: Request):
    return {"enrollment": request.app.state.pairing.local.accepting}


@router.post("/dashboard/local/challenge")
async def challenge(request: Request):
    data = await body(request)
    fields(data, {"target", "public_key"})
    return request.app.state.pairing.local.challenge(data.get("target"), data.get("public_key"))


@router.post("/dashboard/local/enroll")
async def enroll(request: Request):
    data = await body(request)
    fields(data, {"proof"})
    return await request.app.state.pairing.local.enroll(data.get("proof"))


@router.get("/dashboard/session")
async def session(request: Request):
    if request.state.browser_mode == "local":
        return {"mode": "local"}
    return {"mode": request.state.browser_mode, "csrf": request.state.csrf}


@router.post("/dashboard/logout")
async def logout(request: Request, response: Response):
    request.app.state.pairing.sessions.pop(request.state.browser_session, None)
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
    return {"authenticated": False}


@router.get(ROOT)
@router.get(ROOT + "/history")
async def snapshot(request: Request, page: int = 1, limit: int = 8):
    require(1 <= page <= 1000000 and 1 <= limit <= 100)
    return request.app.state.monitor.snapshot(
        request.state.who, page, limit, request.scope["path"].endswith("/history")
    )
