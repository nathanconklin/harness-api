"""Per-output deadlines. Only the worker can report generation progress."""

import asyncio
import logging
from contextlib import asynccontextmanager, contextmanager

from ..common import Fault

logger = logging.getLogger(__name__)
DISCONNECT_GRACE = 300


class TextStream:
    def __init__(self):
        self.listeners = 0
        self.sequence = 0
        self.timer = None
        self.detached = None

    @contextmanager
    def listen(self):
        self.listeners += 1
        self.detached = None
        self.schedule()
        try:
            yield
        finally:
            self.listeners -= 1
            if not self.listeners:
                self.detached = asyncio.get_running_loop().time() + DISCONNECT_GRACE
                self.schedule()

    def schedule(self):
        if self.timer and not self.timer.expired():
            self.timer.reschedule(min(self.deadline, self.detached or float("inf")))

    def advance(self):
        if self.timer and not self.timer.expired():
            now = asyncio.get_running_loop().time()
            if now >= self.timer.when():
                return
            self.sequence += 1
            self.deadline = now + self.seconds
            self.schedule()

    @asynccontextmanager
    async def monitor(self, seconds):
        self.seconds = seconds
        now = asyncio.get_running_loop().time()
        self.deadline = now + seconds
        if not self.listeners and self.detached is None:
            self.detached = now + DISCONNECT_GRACE
        timer = asyncio.timeout(None)
        try:
            async with timer:
                self.timer = timer
                self.schedule()
                yield
        except TimeoutError:
            if not timer.expired():
                raise
            ended = asyncio.get_running_loop().time()
            detached = self.detached is not None and self.detached <= self.deadline
            logger.info(
                "text stream stopped code=%s limit_seconds=%s elapsed_ms=%d idle_ms=%d",
                "client_detached" if detached else "text_idle_timeout",
                DISCONNECT_GRACE if detached else seconds,
                (ended - now) * 1000,
                (ended - self.deadline + seconds) * 1000,
            )
            if detached:
                raise Fault(504, "client_detached", "No stream listener reconnected in time.") from None
            raise Fault(
                504, "text_idle_timeout", f"No generation progress for {seconds} seconds."
            ) from None
        finally:
            self.timer = None
