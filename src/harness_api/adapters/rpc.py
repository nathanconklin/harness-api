"""One reader for correlated RPC replies and asynchronous controller events."""

import asyncio
import re

from ..common import Fault, require


class Rpc:
    def __init__(self, channel, observe, failed):
        self.channel = channel
        self.observe = observe
        self.failed = failed
        self.serial = asyncio.Lock()
        self.pending = {}
        self.counter = 0
        self.reader = asyncio.create_task(self.read())

    async def send(self, packet):
        async with self.serial:
            await self.channel.send({"op": "rpc", "packet": packet})

    async def request(self, method, params, callback=None):
        self.counter += 1
        key = self.counter
        reply = asyncio.get_running_loop().create_future()
        self.pending[key] = reply, callback
        try:
            require(not self.reader.done(), 502, "worker_exited")
            await self.send(dict(id=key, method=method, params=params))
            packet = await reply
            if "error" in packet:
                if method == "account/read":
                    error = packet["error"]
                    message = error.get("message") if isinstance(error, dict) else None
                    if isinstance(message, str) and re.search(r"\b(?:401|unauthorized)\b", message, re.I):
                        raise Fault(
                            503,
                            "codex_login",
                            "Codex rejected the dedicated WSL login. Sign in again with the dedicated "
                            "CODEX_HOME. See docs/operations.md#refresh-the-dedicated-login.",
                        )
                    raise Fault(502, "provider_rejected", "Codex could not verify the dedicated account.")
                if method == "thread/resume" and packet["error"] == {
                    "code": -32600,
                    "message": "no rollout found for thread id " + params["threadId"],
                }:
                    raise Fault(502, "missing_rollout", "The saved Codex thread is unavailable.")
                raise Fault(502, "provider_rejected", "Codex refused the protocol request.")
            return packet["result"]
        finally:
            self.pending.pop(key, None)

    async def read(self):
        try:
            received = 0
            while True:
                received += 1
                if received % 32 == 0:
                    # A busy buffered pipe must also let the exchange drain and timers run.
                    await asyncio.sleep(0)
                event = await self.channel.receive()
                if event.get("event") == "rpc":
                    packet = event["packet"]
                    if "method" not in packet:
                        key = packet.get("id")
                        require(type(key) is int and 0 < key <= self.counter, 502, "invalid_rpc")
                        pair = self.pending.get(key)
                        if pair and not pair[0].done():
                            future, callback = pair
                            require(("result" in packet) != ("error" in packet), 502, "invalid_rpc")
                            if callback:
                                callback(packet)
                            future.set_result(packet)
                        continue
                self.observe(event)
        except Exception as exc:
            error = (
                exc if isinstance(exc, Fault) else Fault(502, "protocol_error", "Invalid Codex message.")
            )
            self.failed(error)
        finally:
            for future, _ in self.pending.values():
                if not future.done():
                    future.set_exception(Fault(502, "worker_exited", "Codex connection closed."))

    async def close(self):
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
