"""An optional API-only TLS listener sharing the dashboard session's supervisor."""

import asyncio
import re
import ssl
import time
from collections import defaultdict, deque
from datetime import UTC, datetime

import uvicorn
from cryptography import x509
from starlette.datastructures import Headers

from .adapters import identity
from .app import error
from .common import Fault, require
from .config import CODEX
from .platforms.tls import PeerProtocol


class PublicAPI:
    def __init__(self, app, settings, registry, expires):
        self.app = app
        self.settings = settings
        self.registry = registry
        self.expires = expires
        self.paths = {
            p: identity(p)
            for p in (settings.client_crl, settings.client_ca, settings.certificate, settings.private_key)
        }
        self.active = defaultdict(int)
        self.calls = defaultdict(deque)

    def current(self):
        try:
            return (
                datetime.now(UTC) < self.expires
                and self.registry.available(CODEX)
                and all(identity(p) == stamp for p, stamp in self.paths.items())
            )
        except OSError:
            return False

    async def watch(self, server):
        task = asyncio.create_task(server.main_loop())
        try:
            while not task.done():
                await asyncio.sleep(1)
                require(
                    self.current(),
                    503,
                    "public_trust_changed",
                    "Public trust or qualification changed. Review and restart.",
                )
                for key, bucket in list(self.calls.items()):
                    if bucket and bucket[-1] <= time.monotonic() - 60:
                        del self.calls[key]
            await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def __call__(self, scope, receive, send):
        headers = Headers(scope=scope)
        cert = scope.get("client_cert_sha256")
        path = scope["path"]
        cfg = self.settings
        try:
            require(
                scope["type"] == "http" and scope.get("scheme") == "https" and cert,
                401,
                "client_certificate",
                "Device certificate required.",
            )
            require(
                path.startswith("/v1/")
                and not path.startswith("/v1/harness/dashboard")
                and all(x not in (".", "..", "") for x in path.split("/")[1:]),
                404,
                "not_found",
                "Unknown API path.",
            )
            require(
                len(headers.getlist("host")) == 1
                and headers["host"].lower() in (cfg.hostname, cfg.hostname + ":443")
                and not any(
                    k.startswith(("x-forwarded-", "x-client-cert", "x-harness-startup", "x-harness-local"))
                    or k in ("forwarded", "cookie", "origin", "upgrade")
                    for k in headers
                ),
                400,
                "invalid_headers",
                "Direct API requests only.",
            )
            require(
                self.app.state.startup_token is None and self.current(),
                503,
                "unavailable",
                "Public API unavailable.",
            )
            now = time.monotonic()
            calls = self.calls[cert]
            while calls and calls[0] <= now - 60:
                calls.popleft()
            require(
                len(calls) < cfg.requests_per_minute and self.active.get(cert, 0) < cfg.active_per_device,
                429,
                "capacity",
                "Device limit reached.",
            )
            calls.append(now)
        except Fault as exc:
            await error(exc)(scope, receive, send)
            return
        self.active[cert] += 1
        deadline = asyncio.get_running_loop().time() + cfg.body_seconds
        complete = False

        async def bounded():
            nonlocal complete
            if complete:
                return await receive()
            try:
                async with asyncio.timeout_at(deadline):
                    item = await receive()
            except TimeoutError:
                raise Fault(408, "request_timeout", "Request body timed out.") from None
            complete = not item.get("more_body", False)
            return item

        try:
            await self.app({**scope, "harness.public": True}, bounded, send)
        finally:
            self.active[cert] -= 1
            if not self.active[cert]:
                del self.active[cert]


def public_server(app, cfg, registry):
    s = cfg.internet
    require(
        s.enabled
        and not registry.simulation
        and cfg.server.access != "internet"
        and s.port != cfg.server.port
        and re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", s.hostname)
        and s.hostname not in cfg.server.trusted_hosts
        and all(
            p and p.is_absolute() and p.is_file()
            for p in (s.certificate, s.private_key, s.client_ca, s.client_crl)
        )
        and s.private_key.resolve() != cfg.server.private_key.resolve()
        and not s.private_key.stat().st_mode & 0o077,
        503,
        "public_config",
        "Configure a separate private key, public name, certificates and client CRL.",
    )
    require(
        registry.available(CODEX)
        and all(r.get("internet_permitted") is True for r in registry.reports.values()),
        503,
        "public_review",
        "Review every live route for Internet access before enabling it.",
    )
    try:
        return configured_server(app, cfg, registry)
    except (ValueError, OSError, x509.ExtensionNotFound, x509.DuplicateExtension) as exc:
        raise Fault(
            503, "public_tls", "Verify the public certificate, key, device CA and signed CRL."
        ) from exc


def configured_server(app, cfg, registry):
    s = cfg.internet
    (ca,) = x509.load_pem_x509_certificates(s.client_ca.read_bytes())
    crl = x509.load_pem_x509_crl(s.client_crl.read_bytes())
    leaf = x509.load_pem_x509_certificate(s.certificate.read_bytes())
    now = datetime.now(UTC)
    require(
        ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        and ca.not_valid_before_utc <= now < ca.not_valid_after_utc
        and crl.issuer == ca.subject
        and crl.is_signature_valid(ca.public_key())
        and crl.next_update_utc
        and crl.last_update_utc <= now < crl.next_update_utc
        and leaf.not_valid_before_utc <= now < leaf.not_valid_after_utc
        and s.hostname
        in leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
            x509.DNSName
        ),
        503,
        "public_tls",
        "Check public hostname, certificate dates and signed CRL.",
    )
    gate = PublicAPI(
        app, s, registry, min(crl.next_update_utc, ca.not_valid_after_utc, leaf.not_valid_after_utc)
    )
    config = uvicorn.Config(
        gate,
        host=s.bind,
        port=s.port,
        lifespan="off",
        http=PeerProtocol,
        ws="none",
        ssl_certfile=str(s.certificate),
        ssl_keyfile=str(s.private_key),
        ssl_cert_reqs=ssl.CERT_REQUIRED,
        ssl_ca_certs=str(s.client_ca),
        access_log=False,
        log_level="error",
        proxy_headers=False,
        server_header=False,
        timeout_graceful_shutdown=cfg.limits.shutdown,
        timeout_keep_alive=5,
        limit_concurrency=s.connections,
    )
    config.load()
    config.ssl.minimum_version = ssl.TLSVersion.TLSv1_2
    config.ssl.load_verify_locations(cafile=str(s.client_crl))
    config.ssl.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF
    return uvicorn.Server(config), gate
