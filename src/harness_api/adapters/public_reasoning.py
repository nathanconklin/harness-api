"""Bounded per-turn projection of Codex public summaries and completed commentary."""

import asyncio
import hashlib
import re
from dataclasses import dataclass, field
from urllib.parse import unquote_plus

from ..common import uid
from ..search.evidence import PRIVATE_PARAMETER, safe_metadata
from ..security import SENSITIVE

DELTA = "item/reasoning/summaryTextDelta"
PART = "item/reasoning/summaryPartAdded"
UNSAFE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]|"
    r"-----BEGIN|\bbearer\b|\b(?:password|passwd|secret|api[_-]?key|authorization|(?:access[_-]?)?token)\s*[:=]|"
    r"(?:file://|/(?:home|root|workspace|proc|mnt|tmp|run|etc)/|[a-z]:\\|\.codex/|auth\.json\b)",
    re.I,
)
# Keep a possible assignment together even if its value arrives on the next read.
ASSIGNMENT = re.compile(
    r"\b(?:password|passwd|secret|api[_-]?key|authorization|(?:access[_-]?)?token)\s*$", re.I
)


def sanitized(text):
    probe = text
    for _ in range(4):
        if UNSAFE.search(probe) or SENSITIVE.search(probe) or PRIVATE_PARAMETER.search(probe):
            return None
        decoded = unquote_plus(probe)
        if decoded == probe:
            return safe_metadata(text)
        probe = decoded
    return None


class Section:
    def __init__(self):
        self.digest = hashlib.sha256()
        self.length = 0
        self.tail = ""
        self.blocked = False

    def suffix(self, full):
        if self.digest.digest() != hashlib.sha256(full[: self.length].encode()).digest():
            return None
        return full[self.length :]

    def take(self, delta, final):
        self.digest.update(delta.encode())
        self.length += len(delta)
        text = self.tail + delta
        self.tail = ""
        if not final:
            # No token, escape, credential or URL is published in pieces before inspection.
            if not re.search(r"\s", delta):
                if len(text) > 8192:
                    return None
                self.tail = text
                return ""
            cut = len(text)
            while cut and not text[cut - 1].isspace():
                cut -= 1
            match = ASSIGNMENT.search(text[:cut])
            if match:
                cut = match.start()
            self.tail = text[cut:]
            if len(self.tail) > 8192:
                return None
            text = text[:cut]
        return sanitized(text) if text else ""


@dataclass
class Summary:
    id: str = field(default_factory=lambda: uid("rs"))
    index: int = 0
    section: Section = field(default_factory=Section)
    future: dict = field(default_factory=dict)


class PublicReasoning:
    """One writer, called synchronously from the RPC reader and the flush timer.

    Delivery enters the existing FIFO before each mandatory event. Only submit's
    confirmed exchange can drain it. No native identifiers are persisted.
    """

    def __init__(self, config, level, queue, stats):
        self.cfg, self.level, self.queue, self.stats = config, level, queue, stats
        self.remaining = config.max_public_text_bytes
        self.loop = asyncio.get_running_loop()
        self.started = self.loop.time()
        self.items = {}
        self.closed = set()
        self.timer = None
        self.buffer = []
        self.size = 0
        self.key = None
        self.last_flush = None
        self.count = 0
        self.sections = 0
        self.turn = None
        self.disabled = False
        self.batch = None
        self.current = None

    def discard(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self.items.clear()
        self.batch = self.current = None
        self.buffer.clear()
        self.disabled = True

    def truncate(self):
        self.stats["truncated"] = True
        self.discard()

    def barrier(self):
        # The next event belongs to another source. Finish the preceding word first.
        if self.current:
            self.append(self.current, "", True)
            self.current = None
        self.flush()
        self.batch = None

    def enqueue(self, activity):
        # The consumer takes ownership with pop(), so a drained batch is never reused.
        if not self.batch or not self.batch.get("activities") or len(self.batch["activities"]) >= 32:
            if self.queue.qsize() >= self.queue.maxsize - 16:
                self.truncate()
                return False
            self.batch = dict(event="public_activity", turn_id=self.turn, activities=[])
            self.queue.put_nowait(self.batch)
        self.batch["activities"].append(activity)
        return True

    def flush(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if not self.buffer:
            return
        text = "".join(self.buffer)
        self.buffer.clear()
        self.size = 0
        source, public_id, index = self.key
        # Keep slots available for Stop, web evidence, hooks and tool requests.
        # Slice after sanitization, never through a Unicode code point.
        for offset in range(0, len(text), 1024):
            if self.count >= self.cfg.max_public_updates:
                self.truncate()
                return
            piece = text[offset : offset + 1024]
            activity = dict(type="activity", source=source, item_id=public_id, text=piece)
            if not self.enqueue(activity):
                return
            if source == "reasoning_summary":
                activity["summary_index"] = index
                self.stats.setdefault("first_summary_ms", round((self.loop.time() - self.started) * 1000))
                self.stats["summary_updates"] = self.stats.get("summary_updates", 0) + 1
                self.stats["summary_bytes"] = self.stats.get("summary_bytes", 0) + len(piece.encode())
            else:
                self.stats["commentary_updates"] = self.stats.get("commentary_updates", 0) + 1
            self.count += 1
        self.last_flush = self.loop.time()

    def add(self, key, text):
        if not text or self.disabled:
            return
        if key != self.key:
            self.flush()
            self.key = key
            self.last_flush = None
        if self.disabled:
            return
        self.buffer.append(text)
        self.size += len(text)
        delay = self.cfg.coalesce_ms / 1000
        if self.last_flush is None or self.size >= 1024 or self.loop.time() - self.last_flush >= delay:
            self.flush()
        elif self.timer is None:
            self.timer = self.loop.call_at(self.last_flush + delay, self.flush)

    def append(self, state, delta, final=False):
        section = state.section
        if section.blocked or self.disabled:
            return
        text = section.take(delta, final)
        if text is None:
            section.blocked = True
            self.stats["withheld"] = True
            return
        self.add(("reasoning_summary", state.id, state.index), text)
        if final:
            self.flush()

    def advance(self, state, index):
        if index == state.index:
            return True
        if self.sections >= 1024:
            self.truncate()
            return False
        if index != state.index + 1:
            return False
        self.append(state, "", True)
        self.sections += 1
        state.index = index
        state.section = Section()
        return True

    def finish(self):
        self.barrier()
        for state in list(self.items.values()):
            for index in sorted(state.future):
                if not self.advance(state, index):
                    break
                self.append(state, "".join(state.future[index]), True)
        self.flush()
        self.discard()

    def valid(self, text):
        if not isinstance(text, str) or len(text) > 1048576 or re.search(r"[\ud800-\udfff]", text):
            return False
        return True

    def charge(self, text):
        self.remaining -= len(text.encode())
        if self.remaining < 0:
            self.flush()
            self.truncate()
            return False
        return True

    def observe(self, method, params):
        if self.disabled:
            return
        self.turn = params["turnId"]
        item = params.get("item", {})
        stream = method in (PART, DELTA)
        iid = params.get("itemId") if stream else item.get("id")
        if not isinstance(iid, str) or not 0 < len(iid) <= 256 or iid in self.closed:
            return
        if iid not in self.items and len(self.items) + len(self.closed) >= 512:
            self.truncate()
            return
        if not stream and item.get("type") == "agentMessage":
            if (
                method != "item/completed"
                or item.get("phase") != "commentary"
                or not self.cfg.public_commentary
                or iid in self.items
                or item.get("questions")
                or item.get("moderation") is not None
                or item.get("display") is not None
                or not self.valid(item.get("text"))
            ):
                return
            self.barrier()
            self.closed.add(iid)
            if self.charge(item["text"]):
                text = sanitized(item["text"])
                if text and text.strip():
                    self.add(("commentary", uid("cmt"), None), text)
                    self.flush()
                elif text is None:
                    self.stats["withheld"] = True
            return
        if self.level == "none" or not stream and item.get("type") != "reasoning":
            return
        if iid not in self.items:
            self.items[iid] = Summary()
        state = self.items[iid]
        if stream:
            index = params.get("summaryIndex")
            text = params.get("delta") if method == DELTA else ""
            if (
                type(index) is not int
                or not 0 <= index < 1024
                or index < state.index
                or not self.valid(text)
                or not self.charge(text)
            ):
                return
            if self.current is not state:
                self.barrier()
                self.current = state
            if method == PART:
                self.stats["part_added"] = True
            if index > state.index and (not state.section.length or not self.advance(state, index)):
                # Don't publish a later section before its predecessor.
                self.stats["out_of_order"] = True
                if text:
                    if sum(len(v) for v in state.future.values()) >= 1024:
                        self.truncate()
                        return
                    state.future.setdefault(index, []).append(text)
                return
            if index in state.future:
                text = "".join(state.future.pop(index)) + text
            if text:
                before = self.count
                self.append(state, text)
                if self.count > before:
                    self.stats["incremental"] = True
            return
        if method != "item/completed":
            return
        parts = item.get("summary")
        if not isinstance(parts, list) or len(parts) > 1024 or not all(self.valid(t) for t in parts):
            return
        if self.current is not state:
            self.barrier()
        self.current = None
        self.closed.add(iid)
        self.items.pop(iid, None)
        for index in range(state.index, len(parts)):
            if not self.advance(state, index) or self.disabled:
                break
            suffix = state.section.suffix(parts[index])
            if suffix is None:
                self.stats["conflict"] = True
            elif self.charge(suffix):
                self.append(state, suffix, True)
        self.append(state, "", True)
        if not self.disabled:
            self.enqueue(dict(type="summary_done", item_id=state.id))
