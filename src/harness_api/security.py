"""Gateway credentials never enter an adapter."""

import hashlib
import hmac
import os
import re
import secrets
from collections import defaultdict, deque
from dataclasses import dataclass

from .common import Fault, require
from .config import CODEX, IMAGE, Policy

TOKEN = re.compile(r"hapi_([a-f0-9]{24})\.[a-zA-Z0-9_-]{43}")
APP_POLICY = "env-application"
APP_PATHS = {
    "GET": re.compile(
        r"/v1/(?:models(?:/.+)?|harness/(?:capabilities|conversations)|responses/[^/]+"
        r"|harness/runs/run_[a-f0-9]{32}(?:/steering/steer_[a-f0-9]{32})?"
        r"|harness/conversations/conv_[a-f0-9]{32}/(?:events|steering)"
        r"|conversations/[^/]+(?:/items(?:/[^/]+)?)?)"
    ),
    "POST": re.compile(
        r"/v1/(?:chat/completions|responses|images/generations|conversations|harness/runs/run_[a-f0-9]{32}/steer)"
    ),
}
SENSITIVE = re.compile(
    r"hapi_[a-f0-9]{24}\.[a-zA-Z0-9_-]{43}|\b(?:sk-|ghp_|gho_)[a-zA-Z0-9_-]{16,}|(?i:bearer\s+)[\w.~-]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def check_content(value):
    require(
        not SENSITIVE.search(str(value)), 400, "secret_detected", "Remove credentials before submission."
    )


def generate_key():
    return f"hapi_{secrets.token_hex(12)}.{secrets.token_urlsafe(32)}"


@dataclass(frozen=True)
class Identity:
    kid: str
    owner: str
    policy: Policy
    application: bool = False

    @property
    def ledger_owner(self):
        # Keep idempotent results separate across the two sets of conversations,
        # while allowing the application to retry requests after a key rotation.
        return "application:" + self.owner if self.application else self.owner

    def check_endpoint(self, method, path):
        if self.application:
            require(
                method in APP_PATHS and APP_PATHS[method].fullmatch(path),
                403,
                "forbidden",
                "This endpoint is unavailable to the application key.",
            )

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
        require(policy != APP_POLICY and policy in self.db.settings.key_policies)
        token = generate_key()
        self.register(token, owner, device, policy, expires, certificate)
        return token

    def register(self, token, owner, device, policy, expires=None, certificate=None):
        match = TOKEN.fullmatch(token)
        require(match, 400, "invalid_api_key", "Invalid application key format.")
        kid = match[1]
        require(
            self.db.sql("SELECT 1 FROM owners WHERE id=?", owner).fetchone(),
            404,
            "not_found",
            "Owner not found.",
        )
        with self.db.tx():
            require(
                not self.db.sql("SELECT 1 FROM keys WHERE id=?", kid).fetchone(),
                409,
                "key_reused",
                "This key ID has already been registered. Use a new application key.",
            )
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
        return kid

    def current(self, kid):
        # A previously accepted stream or task must also fail closed on key-store loss.
        self.mac("")
        row = self.db.sql("SELECT * FROM keys WHERE id=?", kid).fetchone()
        if (
            row
            and row["revoked"] is None
            and (row["expires"] is None or row["expires"] > self.db.clock.now())
        ):
            if row["policy"] == APP_POLICY:
                # Fixed privileges for the single managed application per installation.
                # Existing custom policies (including chatbot tool restrictions) stay separate.
                require(
                    self.db.sql("SELECT 1 FROM instance WHERE name='app_key' AND value=?", kid).fetchone(),
                    401,
                    "invalid_api_key",
                    "Inactive application key.",
                )
                policy = Policy(
                    scopes={
                        "models:read",
                        "conversations:read",
                        "conversations:write",
                        "runs:execute",
                        "runs:steer",
                        "settings:override_effort",
                        "interactions:answer",
                    },
                    allowed_routes={CODEX, IMAGE},
                    max_goal_seconds=0,
                )
                if self.db.settings.codex_reasoning.application_summary_override:
                    policy.scopes.add("settings:override_summary")
                search = self.db.settings.web_search
                if search.mode != "disabled":
                    policy.scopes.add("search:" + search.mode)
                    if search.application_query_details and search.retain_queries:
                        policy.scopes.add("search:queries:read")
                    if search.application_source_details and search.detail_retention_days:
                        policy.scopes.add("search:sources:read")
                return Identity(kid, row["owner"], policy, application=True)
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
