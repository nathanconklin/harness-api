"""One event loop and one OS-locked supervisor per data root.

Transitions use per-conversation locks. Admission and timer renewal are synchronous,
so another request can enqueue during a slow shutdown but cannot dispatch early.
"""

import asyncio
import math
from collections import defaultdict
from dataclasses import dataclass

from ..adapters.tools import managed_tools
from ..common import Fault, digest, require, uid, utc


@dataclass
class Lease:
    generation: int
    sid: str
    route: str
    started: float
    signature: str
    driver: object
    state: str = "starting"
    deferred: bool = False


class Sessions:
    def __init__(self, db, router):
        self.db = db
        self.router = router
        self.cfg = db.settings
        self.clock = db.clock
        self.live = {}
        self.locks = defaultdict(asyncio.Lock)
        self.deadlines = {}
        self.timers = {}
        self.epoch = defaultdict(int)
        self.expiring = set()
        self.closing = False
        self.on_stop = None

    def protected(self, cid):
        pending = self.db.pending(cid)
        return bool(pending and pending[0]["status"] in ("running", "queued"))

    def renew(self, c):
        cid = c["id"]
        c["last_invocation"] = self.clock.now()
        self.deadlines[cid] = self.clock.mono() + self.cfg.session_idle_timeout_seconds
        self.epoch[cid] += 1
        self.schedule(cid)
        if cid in self.live:
            self.live[cid].deferred = False

    def schedule(self, cid):
        self.disarm(cid)
        revision = self.epoch[cid]
        if not self.closing and cid in self.deadlines:
            delay = max(0, self.deadlines[cid] - self.clock.mono())
            self.timers[cid] = asyncio.get_running_loop().call_later(
                delay, lambda: asyncio.create_task(self.expire(cid, revision))
            )

    def disarm(self, cid):
        if timer := self.timers.pop(cid, None):
            timer.cancel()

    def due(self, cid):
        return cid in self.deadlines and self.clock.mono() >= self.deadlines[cid]

    def before_admission(self, cid):
        if self.due(cid) and cid in self.live and not self.protected(cid):
            self.expiring.add(cid)

    async def expire(self, cid, revision):
        async with self.locks[cid]:
            if cid not in self.live or revision != self.epoch[cid]:
                return
            if not self.due(cid):
                self.schedule(cid)
                return
            if self.protected(cid):
                self.live[cid].deferred = True
                return
            await self.stop_locked(cid, "idle_timeout")

    def snapshot(self, c):
        now = self.clock.now()
        cid = c["id"]
        lease = self.live.get(cid)
        pending = self.db.pending(cid)
        remaining = max(0, math.ceil(self.deadlines.get(cid, self.clock.mono()) - self.clock.mono()))
        return dict(
            conversation_id=cid,
            session_id=lease.sid if lease else None,
            model=lease.route if lease else c["model"],
            state=lease.state if lease else "stopped",
            run_status=pending[0]["status"] if pending else None,
            started_at=utc(lease.started) if lease else None,
            last_invocation_at=utc(c["last_invocation"]),
            as_of=utc(now),
            idle_timeout_seconds=self.cfg.session_idle_timeout_seconds,
            idle_deadline_at=utc(c["last_invocation"] + self.cfg.session_idle_timeout_seconds)
            if lease and c["last_invocation"] is not None and cid in self.deadlines
            else None,
            idle_remaining_seconds=remaining if lease else None,
            shutdown_deferred=bool(lease and remaining == 0 and self.protected(cid)),
            last_shutdown_reason=c["shutdown"],
            recovery_outcome=c["recovery"],
        )

    def signature(self, r):
        adapter = r["adapter"]
        harness = self.cfg.harnesses[adapter]
        effective = r["effective"]
        tool_policy = None
        if adapter == "codex":
            features = self.router.registry.features(r["model"])
            tool_policy = [
                harness.allow_client_tools,
                harness.disabled_managed_tools,
                sorted(managed_tools(self.cfg, r, features)),
            ]
        if (
            adapter == "codex"
            and "turn_settings" in self.router.registry.features(r["model"])
            and effective["reasoning_effort"] != "provider_default"
        ):
            # Every turn provides both fields. Omitting effort requires a fresh thread.
            effective = "explicit_turn_settings"
        return digest(
            [
                r["model"],
                effective,
                r["mode"],
                tool_policy,
                r.get("tools", []),
                r.get("instructions", ""),
                r.get("response_schema"),
                r.get("input_images", []),
                harness.credential_ref,
                harness.qualified_version,
                self.router.registry.reports[r["model"]],
            ]
        )

    async def ensure(self, cid, r):
        async with self.locks[cid]:
            return await self.start_locked(cid, r)

    async def start_locked(self, cid, r):
        self.db.verify_checkpoint(cid)
        signature = self.signature(r)
        current = self.live.get(cid)
        if current and (
            cid in self.expiring or not current.driver.healthy or current.signature != signature
        ):
            reason = (
                "idle_timeout"
                if cid in self.expiring
                else "incompatible"
                if current.driver.healthy
                else "unhealthy"
            )
            await self.stop_locked(cid, reason, keep_deadline=True)
            current = None
        c = self.db.conv(cid)
        require(
            c["recovery"] != "blocked", 409, "recovery_blocked", "Check durable state before continuing."
        )
        if current:
            if current.driver.native_id:
                c["recovery"] = "reused"
                self.db.save(c, False)
            self.db.event(cid, r.get("id"), "session.reused")
            return current
        require(
            len(self.live) < self.cfg.limits.sessions,
            429,
            "session_capacity",
            "Stop an idle session or wait for expiry.",
        )
        driver = self.router.registry.driver(r["model"], self.db.workspace(cid))
        c["generation"] += 1
        c["active_generation"] = c["generation"]
        c["session_started"] = self.clock.now()
        c.pop("session_stopped", None)
        c["model"] = r["model"]
        self.db.save(c, False)
        lease = Lease(c["generation"], uid("sess"), r["model"], self.clock.now(), signature, driver)
        self.live[cid] = lease
        self.db.event(cid, r.get("id"), "session.starting")
        try:
            if c["history"] or c.get("native"):
                lease.state = "restoring"
                self.db.event(cid, r.get("id"), "session.restoring")
            if c.get("native", {}).get("signature") != signature:
                c.pop("native", None)
            timeout = self.cfg.limits.restore if lease.state == "restoring" else self.cfg.limits.startup
            outcome = await asyncio.wait_for(driver.start(c, r), timeout)
            c = self.db.conv(cid)
            if driver.native_id:
                c["native"] = {"id": driver.native_id, "signature": signature}
            elif outcome != "resume_pending":
                c.pop("native", None)
            c["recovery"] = outcome
            self.db.save(c, False)
            self.db.event(cid, r.get("id"), "session.ready", {"recovery": outcome})
            lease.state = "idle"
            return lease
        except BaseException:
            await self.stop_locked(cid, "startup_failed")
            raise

    async def stop_locked(self, cid, reason, keep_deadline=False):
        lease = self.live.get(cid)
        if not lease:
            return
        if self.on_stop:
            self.on_stop(cid)
        lease.state = "stopping"
        revision = self.epoch[cid]
        self.disarm(cid)
        self.db.event(cid, None, "session.stopping", {"reason": reason})
        try:
            try:
                self.db.verify_checkpoint(cid)
            except Fault:
                # Preserve the damaged evidence for recovery, including on shutdown.
                self.db.audit(None, "checkpoint.invalid", cid, "blocked")
            else:
                self.db.checkpoint(cid)
        finally:
            await lease.driver.close()
            c = self.db.conv(cid)
            c.pop("active_generation", None)
            c["shutdown"] = reason
            c["session_stopped"] = self.clock.now()
            self.db.save(c, False)
            self.live.pop(cid, None)
            self.expiring.discard(cid)
            self.db.event(cid, None, "session.stopped", {"reason": reason})
            if revision == self.epoch[cid] and not keep_deadline:
                self.deadlines.pop(cid, None)
            else:
                self.schedule(cid)

    async def control(self, who, cid, action, key):
        who.need("sessions:control")
        require(action in {"start", "stop", "restart"}, 404, "not_found", "Unknown action.")
        async with self.locks[cid]:
            c = self.db.conv(cid, who.owner)
            current = self.live.get(cid)
            pending = self.db.pending(cid)
            if key:
                cached = self.db.sql(
                    "SELECT * FROM ledger WHERE owner=? AND key=?", who.owner, digest(key)
                ).fetchone()
                if cached:
                    require(
                        cached["fingerprint"] == digest([action, cid]),
                        409,
                        "idempotency_conflict",
                        "Conflicting restart.",
                    )
                    return self.snapshot(c)
            if current and self.due(cid) and not self.protected(cid):
                await self.stop_locked(cid, "idle_timeout")
                current = None
            noop = (action == "start" and current and current.driver.healthy) or (
                action == "stop" and not current
            )
            if not noop:
                require(
                    not any(x["status"] in ("running", "queued") for x in pending),
                    409,
                    "session_busy",
                    "Cancel active and queued runs first.",
                )
                if action != "stop":
                    from .workspace import reconcile

                    self.db.verify_checkpoint(cid)
                    reconcile(self.db, cid)
                    who.need("runs:execute")
                    if pending:
                        r = pending[0]
                        self.router.revalidate(who, r)
                    else:
                        endpoint = "images" if c["model"] == self.cfg.defaults["images"] else "chat"
                        r = self.router.settings(who, {}, endpoint, c["model"])
                        r["mode"] = "image" if endpoint == "images" else "normal"
                if current:
                    await self.stop_locked(cid, "manual_" + action)
                if action != "stop":
                    await self.start_locked(cid, r)
                    c = self.db.conv(cid)
                    self.renew(c)
                    self.db.save(c, False)
            if key:
                self.db.dedup(who.owner, key, [action, cid], lambda: {"cid": cid})
            return self.snapshot(self.db.conv(cid))

    async def shutdown(self):
        self.closing = True
        for cid in list(self.timers):
            self.disarm(cid)
        for cid in list(self.live):
            async with self.locks[cid]:
                await self.stop_locked(cid, "service_shutdown")
