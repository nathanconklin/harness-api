"""Shared identifiers, canonical fingerprints, errors and a replaceable clock."""

import hashlib
import json
import time
import uuid
from datetime import UTC, datetime


def uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def encode(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def digest(value) -> str:
    content = value if isinstance(value, bytes) else encode(value).encode()
    return hashlib.sha256(content).hexdigest()


def utc(value):
    return (
        datetime.fromtimestamp(value, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        if value is not None
        else None
    )


class Clock:
    now = staticmethod(time.time)
    mono = staticmethod(time.monotonic)


class Fault(Exception):
    def __init__(self, status, code, message, param=None, *, capacity=None):
        self.status = status
        self.code = code
        self.message = message
        self.param = param
        self.capacity = capacity
        super().__init__(message)

    def body(self):
        kind = {401: "authentication_error", 403: "permission_error", 429: "rate_limit_error"}.get(
            self.status, "server_error" if self.status >= 500 else "invalid_request_error"
        )
        error = {"message": self.message, "type": kind, "code": self.code, "param": self.param}
        if self.capacity is not None:
            error["capacity"] = self.capacity
        return {"error": error}


def require(condition, status=400, code="invalid_parameter", message="Invalid request.", param=None):
    if not condition:
        raise Fault(status, code, message, param)


def found(value):
    require(value is not None, 404, "not_found", "Resource not found.")
    return value


def fields(data, allowed, prefix=""):
    require(isinstance(data, dict), param=prefix or None)
    for name in data:
        require(name in allowed, 400, "unsupported_parameter", "Unsupported parameter.", prefix + name)


def unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate field")
        result[k] = v
    return result


def parse(raw):
    try:
        data = json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: float("nan"))
        encode(data)
        return data
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise Fault(400, "invalid_json", "Expected valid JSON without duplicate fields.") from None
