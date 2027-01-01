"""Public observations at the isolated process boundary. Never persist raw output."""

import asyncio
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

from ..common import Fault, uid
from .command_display import display as display
from .command_display import evidence

_observer = ContextVar("command_observer", default=None)
SUMMARY = re.compile(
    r"(?:[= ]*\d+ (?:passed|failed|skipped)(?:, \d+ (?:passed|failed|skipped))*(?: in [\d.]+s)?[= ]*|All checks passed!|nothing to commit, working tree clean)"
)


def observe_commands(fn):
    @wraps(fn)
    async def consume(self, c, r, *args, **kwargs):
        def emit(kind, data):
            try:
                identity = self.auth.current(r["kid"])
            except Fault:
                # Revocation must suppress evidence without masking the process outcome.
                return
            if (
                "commands:read" in identity.policy.scopes
                and not identity.application
                and r["model"] in identity.policy.allowed_routes
            ):
                self.db.event(c["id"], r["id"], "command." + kind, data)

        token = _observer.set((emit, self.db.clock, r["mode"]))
        try:
            return await fn(self, c, r, *args, **kwargs)
        finally:
            _observer.reset(token)

    return consume


@contextmanager
def observation(argv, readonly):
    context = _observer.get()
    if not context:
        yield None
        return
    emit, clock, mode = context
    data = dict(
        command_id=uid("cmd"),
        kind="verification" if readonly and mode == "goal" else "command",
        readonly=readonly,
        **evidence(argv),
        cwd=".",
    )
    start = clock.mono()
    state = {}
    try:
        yield (lambda: emit("started", data), state)
    except BaseException as exc:
        state["outcome"] = (
            "timed out"
            if isinstance(exc, TimeoutError)
            else "interrupted"
            if isinstance(exc, asyncio.CancelledError)
            else "denied"
            if isinstance(exc, Fault) and exc.status == 403
            else "failed"
        )
        raise
    finally:
        emit("finished", dict(data, **state, duration_ms=int((clock.mono() - start) * 1000)))


def result(observed, code, text):
    if observed:
        _, state = observed
        lines = [line for line in text.splitlines() if len(line) <= 120 and SUMMARY.fullmatch(line)]
        excerpt = "\n".join(lines[:4])
        state.update(
            exit_code=code,
            outcome="succeeded" if code == 0 else "failed",
            excerpt=excerpt,
            withheld=excerpt != text.strip(),
            truncated=len(lines) > 4,
        )
