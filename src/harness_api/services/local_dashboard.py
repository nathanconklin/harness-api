"""A foreground operator can enroll one local browser for signed status reads."""

import asyncio
import base64
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from ipaddress import ip_address

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from ..common import Fault, digest, require
from ..security import Identity

ROOT = "/v1/harness/dashboard"
READS = ("/dashboard/session", ROOT, ROOT + "/history")
PROOF = "x-harness-local-proof"
ENROLL = "enroll"
WORDS = "amber birch cedar dawn elm fern glade hill iris jade lake maple oak pine reed sage teal wave willow wren".split()
READ_SCOPES = {"dashboard:read", "dashboard:host", "conversations:read"}


@dataclass(frozen=True)
class Enrollment:
    kid: str
    confirm: Callable[[str], Awaitable[bool]]


@dataclass(frozen=True)
class Challenge:
    expires: float
    target: str
    public_key: bytes
    phrase: str | None


def local_origin(server):
    return "https://localhost" + (f":{server.port}" if server.port != 443 else "")


def check_transport(server, scope, headers):
    """Use the socket peer. Uvicorn is configured with proxy_headers=False."""
    peer = scope.get("client")
    try:
        loopback = bool(peer) and ip_address(peer[0]).is_loopback
    except ValueError:
        loopback = False
    origin = local_origin(server)
    forwarded = any(
        name.startswith("x-forwarded") or name in {"forwarded", "via", "x-real-ip", "x-original-host"}
        for name in headers
    )
    require(
        server.access != "internet"
        and "localhost" in server.trusted_hosts
        and scope["scheme"] == "https"
        and loopback
        and not forwarded
        and headers.getlist("host") == [origin.removeprefix("https://")],
        403,
        "local_only",
        "Use the local HTTPS dashboard or pair this browser.",
    )


def check_local(server, scope, headers):
    check_transport(server, scope, headers)
    require(
        "authorization" not in headers
        and headers.getlist("sec-fetch-site") in ([], ["same-origin"])
        and (
            headers.getlist("origin") == [local_origin(server)]
            or (scope["method"] == "GET" and "origin" not in headers)
        ),
        403,
        "local_only",
        "Use the local HTTPS dashboard or pair this browser.",
    )


def public_bytes(value):
    require(isinstance(value, str) and len(value) == 88)
    try:
        raw = base64.b64decode(value, validate=True)
        require(len(raw) == 65 and raw[0] == 4)
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
        return raw
    except ValueError:
        raise Fault(400, "invalid_browser_key", "Invalid browser public key.") from None


class LocalDashboard:
    def __init__(self, svc, enrollment=None):
        self.svc = svc
        self.clock = svc.db.clock
        self.enrollment = enrollment
        self.enroll_until = self.clock.mono() + 300
        self.challenges: dict[str, Challenge] = {}

    @property
    def accepting(self):
        return self.enrollment is not None and self.clock.mono() < self.enroll_until

    def identity(self, raw):
        row = self.svc.db.sql(
            "SELECT kid FROM dashboard_browsers WHERE id=? AND public_key=? AND revoked IS NULL",
            digest(raw),
            raw,
        ).fetchone()
        require(row, 401, "untrusted_browser", "Pair this browser or enroll it locally.")
        who = self.svc.auth.current(row["kid"])
        who.need("dashboard:read", "conversations:read")
        # Bind the owner and route list to the original key, always clipping its
        # scopes even if an administrator later grants that key more privileges.
        policy = who.policy.model_copy(update={"scopes": who.policy.scopes & READ_SCOPES})
        return Identity(who.kid, who.owner, policy)

    def challenge(self, target, key):
        require(target in (*READS, ENROLL))
        raw = public_bytes(key)
        phrase = None
        if target == ENROLL:
            require(
                self.accepting, 403, "enrollment_closed", "Start the service in browser enrollment mode."
            )
            phrase = f"{secrets.choice(WORDS)} {secrets.choice(WORDS)} {secrets.token_hex(3).upper()}"
        else:
            self.identity(raw)
        now = self.clock.mono()
        while self.challenges:
            first = next(iter(self.challenges))
            if self.challenges[first].expires > now:
                break
            del self.challenges[first]
        require(len(self.challenges) < 256, 429, "challenge_limit", "Try again in a minute.")
        nonce = secrets.token_urlsafe(32)
        self.challenges[nonce] = Challenge(now + 60, target, raw, phrase)
        return dict(challenge=nonce, phrase=phrase)

    def verify(self, proof, target):
        require(
            isinstance(proof, str) and len(proof) <= 160,
            401,
            "invalid_proof",
            "Browser verification failed.",
        )
        nonce, _, encoded = proof.partition(".")
        challenge = self.challenges.pop(nonce, None)
        require(
            challenge and challenge.expires > self.clock.mono() and challenge.target == target,
            401,
            "invalid_challenge",
            "Request a fresh browser challenge.",
        )
        origin = local_origin(self.svc.cfg.server)
        message = f"Harness API local dashboard v1\n{origin}\n{target}\n{nonce}".encode()
        try:
            # Web Crypto returns fixed-width r || s. The verification library expects DER.
            raw = base64.b64decode(encoded, validate=True)
            if len(raw) != 64:
                raise ValueError
            signature = encode_dss_signature(
                int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")
            )
            key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), challenge.public_key)
            key.verify(signature, message, ec.ECDSA(hashes.SHA256()))
        except (ValueError, InvalidSignature):
            raise Fault(401, "invalid_proof", "Browser verification failed.") from None
        return challenge

    async def enroll(self, proof):
        challenge = self.verify(proof, ENROLL)
        require(self.accepting, 403, "enrollment_closed", "Enrollment is closed.")
        # Consume the operator's one-use invitation before yielding to another request.
        invitation, self.enrollment = self.enrollment, None
        browser_id = digest(challenge.public_key)
        try:
            approved = await asyncio.wait_for(invitation.confirm(challenge.phrase), 120)
        except (TimeoutError, EOFError, OSError):
            approved = False
        db = self.svc.db
        if not approved:
            db.audit(invitation.kid, "dashboard.enroll", browser_id, "denied")
            raise Fault(403, "enrollment_denied", "Browser enrollment was declined or timed out.")
        with db.tx():
            who = self.svc.auth.current(invitation.kid)
            who.need("dashboard:read", "conversations:read")
            require(
                not db.sql("SELECT 1 FROM dashboard_browsers WHERE id=?", browser_id).fetchone(),
                409,
                "key_reused",
                "Generate a new browser key to enroll.",
            )
            db.sql(
                "INSERT INTO dashboard_browsers(id,kid,public_key,created) VALUES(?,?,?,?)",
                browser_id,
                who.kid,
                challenge.public_key,
                self.clock.now(),
            )
            db.audit(who.kid, "dashboard.enroll", browser_id)
        return {"enrolled": True}
