"""Gateway credentials never enter an adapter."""

import base64
import hashlib
import hmac
import os
import re
import secrets
from collections import defaultdict, deque
from dataclasses import dataclass

from .common import Fault, require
from .config import Policy

TOKEN = re.compile(r"hapi_([a-f0-9]{24})\.[a-zA-Z0-9_-]{43}")
SENSITIVE = re.compile(
    r"hapi_[a-f0-9]{24}\.[a-zA-Z0-9_-]{43}|\b(?:sk-|ghp_|gho_)[a-zA-Z0-9_-]{16,}|(?i:bearer\s+)[\w.~-]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def check_content(value):
    require(
        not SENSITIVE.search(str(value)), 400, "secret_detected", "Remove credentials before submission."
    )


@dataclass(frozen=True)
class Identity:
    kid: str
    owner: str
    policy: Policy

    def need(self, *scopes):
        require(
            set(scopes) <= self.policy.scopes, 403, "forbidden", "Key does not authorize this operation."
        )


def init_secret(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
        raw = secrets.token_bytes(32)
        if os.name == "nt":
            from .platforms.windows import protect

            raw = protect(raw)
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())


class Auth:
    def __init__(self, db):
        self.db = db
        self.failures = defaultdict(deque)
        self.seal = None

    def mac(self, value):
        try:
            path = self.db.settings.verifier_secret
            if os.name == "posix" and path.stat().st_mode & 0o077:
                raise OSError
            secret = path.read_bytes()
            if os.name == "nt":
                from .platforms.windows import unprotect

                secret = unprotect(secret)
            if len(secret) != 32:
                raise OSError
            seal = hmac.digest(secret, b"harness-api-verifier-identity", "sha256")
            if self.seal is not None and not hmac.compare_digest(self.seal, seal):
                raise OSError
            self.seal = seal
        except Exception:
            raise Fault(503, "verification_unavailable", "Key verification unavailable.") from None
        return hmac.digest(secret, value.encode(), "sha256")

    def issue(self, owner, device, policy="personal", expires=None, certificate=None):
        require(policy in self.db.settings.key_policies)
        require(
            self.db.sql("SELECT 1 FROM owners WHERE id=?", owner).fetchone(),
            404,
            "not_found",
            "Owner not found.",
        )
        kid = secrets.token_hex(12)
        token = f"hapi_{kid}." + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
        with self.db.tx():
            self.db.sql(
                "INSERT INTO keys VALUES (?,?,?,?,?,?,?,?,?)",
                kid,
                owner,
                device,
                policy,
                self.mac(token),
                self.db.clock.now(),
                expires,
                None,
                certificate,
            )
            self.db.audit(kid, "key.issued")
        return token

    def current(self, kid):
        # A previously accepted stream or task must also fail closed on key-store loss.
        self.mac("")
        row = self.db.sql("SELECT * FROM keys WHERE id=?", kid).fetchone()
        if (
            row
            and row["revoked"] is None
            and (row["expires"] is None or row["expires"] > self.db.clock.now())
        ):
            policy = self.db.settings.key_policies.get(row["policy"])
            if policy:
                return Identity(kid, row["owner"], policy)
        raise Fault(401, "invalid_api_key", "Invalid or missing API key.")

    def verify(self, values, peer, certificate=None):
        bucket = self.failures[peer]
        now = self.db.clock.mono()
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        raw = values[0] if len(values) == 1 and len(values[0]) < 160 else ""
        match = TOKEN.fullmatch(raw[7:]) if raw[:7].lower() == "bearer " else None
        row = self.db.sql("SELECT * FROM keys WHERE id=?", match[1] if match else "").fetchone()
        valid = hmac.compare_digest(
            self.mac(raw[7:] if match else ""), row["verifier"] if row else bytes(32)
        )
        if (
            valid
            and row
            and (
                row["certificate"] is None
                and certificate is None
                and self.db.settings.server.access != "internet"
                or certificate
                and certificate == row["certificate"]
            )
        ):
            try:
                return self.current(row["id"])
            except Fault as exc:
                if exc.status != 401:
                    raise
        if len(bucket) >= self.db.settings.limits.failures_per_minute:
            raise Fault(429, "rate_limit_exceeded", "Too many authentication failures.")
        bucket.append(now)
        self.db.audit(None, "authentication", hashlib.sha256(peer.encode()).hexdigest()[:12], "denied")
        raise Fault(401, "invalid_api_key", "Invalid or missing API key.")
