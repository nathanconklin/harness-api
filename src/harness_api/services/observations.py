"""Public observations at the isolated process boundary. Never persist raw output."""

import asyncio
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

from ..common import Fault, uid

_observer = ContextVar("command_observer", default=None)
SAFE = frozenset(
    "ls pwd cat head tail wc find rg grep git python python3 pytest ruff npm node npx cargo go make tsc".split()
)
WORDS = frozenset(
    "test tests run build lint check status diff log -q -l -a -la -n -m --short --stat --version pytest ruff vitest tsc . src docs".split()
)
PATH = re.compile(r"(?:[\w.-]{1,50}/){0,6}[\w.-]{1,64}\.(?:py|ts|tsx|js|jsx|md|css|html|rs|go)")
SUMMARY = re.compile(
    r"(?:[= ]*\d+ (?:passed|failed|skipped)(?:, \d+ (?:passed|failed|skipped))*(?: in [\d.]+s)?[= ]*|All checks passed!|nothing to commit, working tree clean)"
)


def display(argv):
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(x, str) for x in argv)
        or argv[0] not in SAFE
    ):
        return None
    result = [argv[0]]
    for arg in argv[1:16]:
        if arg in WORDS:
            result.append(arg)
        elif (
            argv[0] in {"cat", "ls", "head", "tail", "wc", "pytest", "ruff"}
            and PATH.fullmatch(arg)
            and not re.search(r"(?i)secret|token|passw|credential|key|private|\.\.|[a-z0-9]{24}", arg)
        ):
            result.append(arg)
        else:
            result.append("[withheld]")
            break
    if len(argv) > 16:
        result.append("…")
    return result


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
        argv=display(argv),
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
