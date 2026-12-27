"""Bounded, content-free diagnostics for the launcher's disposable Codex checks."""

import contextlib
import json
import re
import time
from collections import deque

from ..common import Fault, encode, utc
from ..storage import atomic
from .tools import MANAGED_TOOLS

FAILURE_FILE = "last-codex-failure.json"
IMAGE_FAILURE_FILE = "last-image-failure.json"
IMAGE_HINTS = {
    "TOOL_NOT_FOUND": ("image_tool_unavailable", "Codex reported that image_gen.imagegen is unavailable."),
    "TOOL_DENIED": (
        "image_provider_denied",
        "Codex reported an image request denial. Check account access.",
    ),
    "QUOTA_EXCEEDED": ("codex_capacity", "Check Codex image capacity and rate limits."),
    "TOOL_ERROR": ("image_tool_failed", "Codex reported an error calling the image tool."),
}
HOOKS = ("SessionStart", "UserPromptSubmit", "Stop", "Interrupt")
SOURCES = ("startup", "resume", "compact", "clear", "fork")
REJECTIONS = {
    "missing_session": ("not_ready", "Codex has not confirmed a session yet."),
    "invalid_session": ("invalid_session", "Invalid Codex session UUID."),
    "wrong_session": ("session_mismatch", "The hook belongs to a different Codex session."),
    "duplicate_session": ("codex_duplicate_session", "Codex started a second session unexpectedly."),
    "missing_turn": ("codex_missing_turn", "The hook lacked a valid turn ID."),
    "duplicate_submit": ("codex_duplicate_submit", "Codex submitted again while a turn was active."),
    "replayed_turn": ("codex_replayed_turn", "Codex reused a previous turn ID."),
    "unprepared_submit": ("codex_unexpected_submit", "No prompt was prepared for this submission."),
    "wrong_digest": ("dispatch_mismatch", "The submitted prompt did not match the prepared prompt."),
    "no_active_turn": ("codex_no_active_turn", "The hook arrived without an active turn."),
    "wrong_turn": ("turn_mismatch", "The hook belongs to a different Codex turn."),
}
TOOL_REJECTIONS = {"tool_session_rejected", "tool_not_authorized"}
FAILURE_CODES = (
    TOOL_REJECTIONS
    | {code for code, _ in IMAGE_HINTS.values()}
    | {code for code, _ in REJECTIONS.values()}
    | set(
        "codex_start_timeout codex_terminal_timeout codex_hook_timeout codex_submit_timeout "
        "codex_reply_timeout codex_interrupted codex_unexpected_event codex_hook_rejected "
        "codex_login codex_connection codex_hook_failed codex_capacity codex_model codex_tools "
        "steering_unavailable steering_unconfirmed turn_failed provider_rejected invalid_rpc worker_exited protocol_error isolation_failed unknown_tool invalid_output empty_output "
        "probe_failed missing_tools wrong_reply unexpected_event sandbox_error cgroup_unavailable "
        "image_directory_missing image_missing image_ambiguous image_timeout invalid_image".split()
    )
)


def search_turn_failure(turn):
    """Classify a disposable probe without forwarding provider text or details."""
    if turn.get("status") == "completed":
        return "Codex completed without a matching Stop hook."
    if turn.get("status") == "interrupted":
        return "Codex interrupted the search probe."
    error = turn.get("error")
    if not isinstance(error, dict):
        return "Codex did not confirm the search probe."
    info = error.get("codexErrorInfo")
    if isinstance(info, dict):
        info = next(iter(info), None)
    category = (
        info
        if info
        in (
            "badRequest",
            "usageLimitExceeded",
            "rateLimitExceeded",
            "serverOverloaded",
            "modelNotFound",
            "unauthorized",
            "sandboxError",
            "internalServerError",
            "httpConnectionFailed",
            "responseStreamConnectionFailed",
            "responseStreamDisconnected",
            "inferenceHookDenied",
        )
        else "unknown"
    )
    text = " ".join(str(error.get(k) or "")[:4096] for k in ("message", "additionalDetails")).lower()
    hints = [
        term
        for term in (
            "namespace",
            "reserved",
            "collision",
            "invalid schema",
            "web_search",
            "web.run",
            "unsupported",
            "invalid_request_error",
            "code-mode-host",
            "quota",
            "timeout",
        )
        if term in text
    ]
    return f"Codex search probe failed ({category}). Diagnostic categories: {', '.join(hints) or 'none'}."


def rejection(name, reason):
    """The controller and an older or custom launcher can send different fields."""
    name = name if name in HOOKS else "hook"
    code, message = REJECTIONS.get(
        reason if isinstance(reason, str) else None,
        ("codex_hook_rejected", "The controller did not provide a recognized reason."),
    )
    return Fault(
        502, code, f"Codex {name} rejected. {message} Check the reviewed controller and CLI version."
    )


class Verification:
    def __init__(self):
        self.started = time.monotonic()
        self.last_success = "preflight"
        self.events = deque(maxlen=32)
        self.hint = None
        self.image = {}

    def elapsed(self):
        return round((time.monotonic() - self.started) * 1000)

    def image_hint(self, message, problem):
        """Hints explain an unsuccessful disposable check. Only verified bytes can pass it."""
        self.image["invocation"] = "unconfirmed"
        if isinstance(message, str) and message.strip() in IMAGE_HINTS:
            self.hint = IMAGE_HINTS[message.strip()][0]
        elif problem:
            self.hint = problem.code

    def raise_image_hint(self):
        for code, advice in IMAGE_HINTS.values():
            if self.hint == code:
                raise Fault(503, code, advice)

    def observe_image_rollout(self, home, thread, maximum):
        """Read only the disposable single-turn probe's events, after Codex exits.

        Rollouts vary by CLI version. They can help explain missing output, but cannot
        select a file or authorize a result. Keep only allowlisted categories.
        """
        from ..services.files import read_file

        if not thread or not re.fullmatch("[a-f0-9-]{36}", thread):
            return
        self.image.setdefault("invocation", "unconfirmed")
        try:
            for path in (home / "sessions").glob(f"*/*/*/rollout-*-{thread}.jsonl"):
                if any(parent.is_symlink() for parent in path.parents):
                    continue
                raw = read_file(path, maximum)
                for line in raw.splitlines():
                    if b"image_gen" not in line and b"imageGeneration" not in line:
                        continue
                    record = json.loads(line)
                    payload = record.get("payload", {})
                    kind = payload.get("type")
                    if record.get("type") == "response_item" and kind == "function_call":
                        if payload.get("namespace") == "image_gen" and payload.get("name") == "imagegen":
                            self.image["invocation"] = "requested"
                    elif record.get("type") == "event_msg":
                        if kind == "item_completed":
                            payload = payload.get("item", {})
                            if payload.get("type") not in ("image_generation", "imageGeneration"):
                                continue
                        elif kind != "image_generation_end":
                            continue
                        status = payload.get("status")
                        if status in ("failed", "completed"):
                            self.image["invocation"] = status
                            self.image["save_reported"] = bool(
                                payload.get("saved_path") or payload.get("savedPath")
                            )
                break
        except (Fault, OSError, ValueError, TypeError, AttributeError, RecursionError):
            # Missing, malformed or oversized diagnostic data must never mask a probe failure.
            return

    def observe(self, event, session, turn):
        # Construct a new record from fixed categories. Never copy packets,
        # exception messages, tool arguments or terminal text to the report.
        kind = event.get("event")
        row = {"elapsed_ms": self.elapsed()}
        if kind == "rejected":
            hook = event.get("hook")
            reason = event.get("reason")
            row["hook"] = hook if hook in HOOKS else "unknown"
            row["reason"] = reason if isinstance(reason, str) and reason in REJECTIONS else "unknown"
            for key in ("session_match", "turn_match"):
                if isinstance(event.get(key), bool):
                    row[key] = event[key]
        elif kind in HOOKS:
            if session:
                row["session_match"] = event.get("session_id") == session
            if turn and kind != "SessionStart":
                row["turn_match"] = event.get("turn_id") == turn
        elif kind == "tool_rejected":
            reason = event.get("reason")
            if isinstance(reason, str) and reason in TOOL_REJECTIONS:
                row["reason"] = reason
                self.hint = reason
        elif kind == "tool":
            if isinstance(event.get("name"), str) and event["name"] in MANAGED_TOOLS:
                row["tool"] = event["name"]
        elif kind not in ("TerminalReady", "secondary_start_blocked"):
            kind = "unknown"
        if event.get("source") in SOURCES:
            row["source"] = event["source"]
        row["event"] = kind
        self.events.append(row)


@contextlib.contextmanager
def verification(cfg, private, check):
    """Only the owner doing a live check may replace or clear the report."""
    from ..startup_setup import private_dir

    trace = Verification()
    target = private / (IMAGE_FAILURE_FILE if check == "image" else FAILURE_FILE)
    try:
        yield trace
    except (Fault, OSError, ValueError, RuntimeError) as exc:
        elapsed = trace.elapsed()
        version = cfg.harnesses["codex"].qualified_version
        controller = cfg.isolation.launcher_sha256.get(cfg.execution_profile, "")
        code = exc.code if isinstance(exc, Fault) else None
        report = {
            "at": utc(time.time()),
            "check": check,
            "codex_version": version if re.fullmatch(r"\d+\.\d+\.\d+(?:[-.]\d+)?", version) else "unknown",
            "controller_version": controller[:16]
            if re.fullmatch(r"[0-9a-f]{64}", controller)
            else "unknown",
            "elapsed_ms": elapsed,
            "last_success": trace.last_success,
            "events": list(trace.events),
            "error": code if code in FAILURE_CODES else "codex_check_failed",
            "hint": trace.hint,
        }
        if check == "image":
            report["image"] = trace.image
        print(
            f"Codex {check} failed after {elapsed / 1000:.1f}s. Last confirmed step was {trace.last_success}.",
            flush=True,
        )
        try:
            private_dir(private)
            atomic(target, encode(report).encode())
        except (OSError, ValueError, Fault):
            print("Could not save the private Codex failure summary.", flush=True)
        else:
            print(f"Private failure summary saved in private/{target.name}.", flush=True)
        raise
    else:
        try:
            private_dir(private)
            target.unlink(missing_ok=True)
        except (OSError, ValueError, Fault):
            print("Could not clear the previous Codex failure summary.", flush=True)
