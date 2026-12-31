"""One event loop and one OS-locked supervisor per data root.

Transitions use per-conversation locks. Admission and timer renewal are synchronous,
so another request can enqueue during a slow shutdown but cannot dispatch early.
"""

import asyncio
import math
from dataclasses import dataclass
from itertools import count
from weakref import WeakValueDictionary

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
    search_run: str | None = None
    visual_run: str | None = None
    idle_order: int = 0
    cleanup_failed: bool = False

    @property
    def pool(self):
        return "visual" if self.visual_run else "ordinary"

    def memory_bytes(self):
        job = getattr(getattr(self.driver, "channel", None), "job", None)
        return job.memory_current() if hasattr(job, "memory_current") else None


class ConversationLocks(WeakValueDictionary):
    """Holders and waiters keep a strong reference for the entire transition."""

    def __getitem__(self, cid):
        lock = self.get(cid)
        if lock is None:
            self[cid] = lock = asyncio.Lock()
        return lock


class Sessions:
    def __init__(self, db, router):
        self.db = db
        self.router = router
        self.cfg = db.settings
        self.clock = db.clock
        self.live = {}
        self.allocating = asyncio.Lock()
        self.idle_order = count(1)
        self.locks = ConversationLocks()
        self.deadlines = {}
        self.timers = {}
        self.epoch = {}
        self.renewals = count(1)
        self.expiring = set()
        self.closing = False
        self.on_stop = None

    def protected(self, cid):
        pending = self.db.pending(cid)
        if not pending:
            return False
        run = pending[0]
        return run["status"] in ("running", "queued") or (
            run.get("session_mode") == "visual-once"
            and run["status"] in ("awaiting_input", "awaiting_permission")
        )

    def mark_idle(self, lease):
        lease.state = "idle"
        # Becoming idle, not the invocation time, determines eviction order.
        lease.idle_order = next(self.idle_order)

    def capacity(self):
        limits = self.cfg.limits
        total = limits.sessions
        reserved = limits.reserved_visual_sessions
        occupied = len(self.live)
        visual = sum(lease.visual_run is not None for lease in self.live.values())
        ordinary = occupied - visual
        free = max(0, total - occupied)
        return dict(
            total=total,
            occupied=occupied,
            available=free,
            ordinary=ordinary,
            ordinary_limit=total - reserved,
            ordinary_available=max(0, min(free, total - reserved - ordinary)),
            visual=visual,
            visual_available=free,
            reserved=reserved,
            reserved_used=min(visual, reserved),
            borrowed=max(0, visual - reserved),
        )

    def reclaimable(self, cid, lease):
        # Suspended MCP calls also have an idle driver. Require durable settlement.
        return (
            lease.state == "idle"
            and not lease.visual_run
            and lease.driver.healthy
            and not self.db.sql(
                "SELECT 1 FROM runs WHERE cid=? AND status NOT IN ('completed','failed','cancelled') LIMIT 1",
                cid,
            ).fetchone()
            and not self.db.sql(
                "SELECT 1 FROM interactions WHERE cid=? AND status='pending' LIMIT 1", cid
            ).fetchone()
        )

    async def make_room(self, who, cid, r, pool):
        if self.capacity()[pool + "_available"]:
            return
        for other, lease in sorted(self.live.items(), key=lambda pair: pair[1].idle_order):
            # Never wait for a busy victim lock while holding the caller's lock.
            if other == cid or self.locks[other].locked() or lease.route not in who.policy.allowed_routes:
                continue
            if not self.reclaimable(other, lease):
                continue
            async with self.locks[other]:
                if self.live.get(other) is not lease or not self.reclaimable(other, lease):
                    continue
                c = self.db.conv(other)
                if (
                    c["owner"] != who.owner
                    or bool(c.get("application")) != who.application
                    or c.get("active_generation") != lease.generation
                    or c["recovery"] == "blocked"
                ):
                    continue
                if self.capacity()[pool + "_available"]:
                    return
                try:
                    self.db.verify_checkpoint(other)
                    self.db.checkpoint(other)
                except Fault:
                    self.db.audit(None, "session.reclaim", other, "checkpoint_blocked")
                    continue
                try:
                    await self.stop_locked(other, "capacity_reclaimed", checkpointed=True)
                except Exception:
                    if not lease.cleanup_failed:
                        raise
                    if r.get("status") == "queued":
                        require(self.db.run(r["id"])["status"] == "queued", 409, "state_conflict")
                    continue
                return
        self.db.audit(who.kid, "session.capacity", cid, pool)
        self.db.event(cid, r.get("id"), "session.capacity_refused", {"pool": pool})
        raise Fault(
            429,
            "session_capacity",
            "No visual workflow session is available. Wait for an active request to finish, then retry."
            if pool == "visual"
            else "No ordinary session is available. Wait for a session to finish or close an idle session, then retry.",
            capacity=dict(pool=pool, reason=pool + "_capacity_exhausted", retryable=True),
        )

    def renew(self, c):
        cid = c["id"]
        c["last_invocation"] = self.clock.now()
        self.deadlines[cid] = self.clock.mono() + self.cfg.session_idle_timeout_seconds
        self.epoch[cid] = next(self.renewals)
        self.schedule(cid)
        if cid in self.live:
            self.live[cid].deferred = False

    def schedule(self, cid):
        self.disarm(cid)
        if not self.closing and cid in self.deadlines:
            revision = self.epoch[cid]
            delay = max(0, self.deadlines[cid] - self.clock.mono())
            self.timers[cid] = asyncio.get_running_loop().call_later(
                delay, lambda: asyncio.create_task(self.expire(cid, revision))
            )

    def disarm(self, cid):
        if timer := self.timers.pop(cid, None):
            timer.cancel()

    def clear_deadline(self, cid):
        self.disarm(cid)
        self.deadlines.pop(cid, None)
        self.epoch.pop(cid, None)

    def due(self, cid):
        return cid in self.deadlines and self.clock.mono() >= self.deadlines[cid]

    def before_admission(self, cid):
        if self.due(cid) and cid in self.live and not self.protected(cid):
            self.expiring.add(cid)

    async def expire(self, cid, revision):
        async with self.locks[cid]:
            if cid not in self.live or revision != self.epoch.get(cid):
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
            session_pool=lease.pool if lease else c.get("last_session_pool"),
            automatic_cleanup=bool(lease and lease.visual_run),
            cleanup_failed=bool(lease and lease.cleanup_failed),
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
        effective = r["effective"].copy()
        effective.pop("reasoning_summary", None)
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
                r.get("search_policy", {}).get("worker_fingerprint", ""),
                r.get("tools", []),
                r.get("instructions", ""),
                r.get("response_schema"),
                r.get("input_images", []),
                harness.credential_ref,
                harness.qualified_version,
                self.router.registry.reports[r["model"]],
            ]
        )

    def verify_search(self, driver, r):
        from ..search.models import EffectiveSearchPolicy

        policy = r.get("search_policy")
        if policy and policy["execution"]:
            strategy = self.router.search.get(policy["execution"])
            require(strategy, 503, "search_unavailable")
            strategy.verify(driver, EffectiveSearchPolicy(**policy))
        else:
            require(
                getattr(driver, "search_mode", "disabled") == "disabled", 409, "search_session_incompatible"
            )

    async def ensure(self, who, cid, r):
        async with self.locks[cid]:
            return await self.start_locked(who, cid, r)

    async def start_locked(self, who, cid, r):
        self.db.verify_checkpoint(cid)
        signature = self.signature(r)
        # Image generation owns its worker even for a bound conversation. A
        # manual session start has no run ID and uses ordinary capacity.
        visual = r["mode"] == "image" or r.get("session_mode") == "visual-once"
        visual_run = r.get("id") if visual else None
        current = self.live.get(cid)
        if current and (
            cid in self.expiring
            or not current.driver.healthy
            or current.signature != signature
            or current.visual_run != visual_run
            or current.cleanup_failed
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
            self.verify_search(current.driver, r)
            if r.get("search_policy", {}).get("execution"):
                current.search_run = r.get("id")
            if current.driver.native_id:
                c["recovery"] = "reused"
                self.db.save(c, False)
            self.db.event(cid, r.get("id"), "session.reused")
            return current
        pool = "visual" if visual_run else "ordinary"
        async with self.allocating:
            if r.get("status") == "queued":
                require(self.db.run(r["id"])["status"] == "queued", 409, "state_conflict")
            await self.make_room(who, cid, r, pool)
            if r.get("status") == "queued":
                require(self.db.run(r["id"])["status"] == "queued", 409, "state_conflict")
            c = self.db.conv(cid)
            driver = self.router.registry.driver(r["model"], self.db.workspace(cid))
            c["generation"] += 1
            c["active_generation"] = c["generation"]
            c["session_started"] = self.clock.now()
            c.pop("session_stopped", None)
            c["model"] = r["model"]
            c["last_session_pool"] = pool
            self.db.save(c, False)
            lease = Lease(
                c["generation"],
                uid("sess"),
                r["model"],
                self.clock.now(),
                signature,
                driver,
                visual_run=visual_run,
            )
            self.live[cid] = lease
        try:
            self.db.event(cid, r.get("id"), "session.starting", {"pool": pool})
            if c["history"] or c.get("native"):
                lease.state = "restoring"
                self.db.event(cid, r.get("id"), "session.restoring")
            if c.get("native", {}).get("signature") != signature:
                c.pop("native", None)
            timeout = self.cfg.limits.restore if lease.state == "restoring" else self.cfg.limits.startup
            launch = r
            if policy := r.get("search_policy"):
                if policy["execution"]:
                    from ..search.models import EffectiveSearchPolicy

                    strategy = self.router.search.get(policy["execution"])
                    require(strategy, 503, "search_unavailable")
                    selection = strategy.prepare(EffectiveSearchPolicy(**policy))
                    require(selection == policy["mode"], 409, "search_session_incompatible")
                    launch = dict(r, search_mode=selection)
            outcome = await asyncio.wait_for(driver.start(c, launch), timeout)
            self.verify_search(driver, r)
            if r.get("search_policy", {}).get("execution"):
                lease.search_run = r.get("id")
            c = self.db.conv(cid)
            if driver.native_id:
                c["native"] = {"id": driver.native_id, "signature": signature}
            elif outcome != "resume_pending":
                c.pop("native", None)
            c["recovery"] = outcome
            self.db.save(c, False)
            self.db.event(cid, r.get("id"), "session.ready", {"recovery": outcome})
            self.mark_idle(lease)
            return lease
        except BaseException:
            await self.stop_locked(cid, "startup_failed")
            raise

    async def finish_visual(self, cid, rid):
        lease = self.live.get(cid)
        if not lease or lease.visual_run != rid:
            return
        async with self.locks[cid]:
            if self.live.get(cid) is not lease or lease.cleanup_failed:
                return
            status = self.db.run(rid)["status"]
            if status in ("completed", "failed", "cancelled"):
                try:
                    # Another image may already be queued in this conversation.
                    await self.stop_locked(cid, "visual_" + status, keep_deadline=self.protected(cid))
                except Exception:
                    # The completed output is already durable. Do not turn a close
                    # failure into a failed image request or a second generation.
                    if not lease.cleanup_failed:
                        raise

    async def stop_locked(self, cid, reason, keep_deadline=False, *, checkpointed=False):
        lease = self.live.get(cid)
        if not lease:
            return
        if self.on_stop:
            self.on_stop(cid)
        lease.state = "stopping"
        revision = self.epoch.get(cid)
        self.disarm(cid)
        self.db.event(cid, None, "session.stopping", {"reason": reason})
        try:
            try:
                if not checkpointed:
                    self.db.verify_checkpoint(cid)
            except Fault:
                # Preserve the damaged evidence for recovery, including on shutdown.
                self.db.audit(None, "checkpoint.invalid", cid, "blocked")
            else:
                if not checkpointed:
                    self.db.checkpoint(cid)
        finally:
            try:
                await lease.driver.close()
            except BaseException:
                # Keep charging this slot until a subsequent controlled stop succeeds.
                lease.cleanup_failed = True
                self.db.event(cid, lease.visual_run, "session.cleanup_failed", {"reason": reason})
                self.db.audit(None, "session.cleanup", cid, "failed")
                raise
            c = self.db.conv(cid)
            c.pop("active_generation", None)
            c["shutdown"] = reason
            c["session_stopped"] = self.clock.now()
            self.db.save(c, False)
            self.live.pop(cid, None)
            self.expiring.discard(cid)
            self.db.event(cid, lease.visual_run, "session.stopped", {"reason": reason, "pool": lease.pool})
            if revision == self.epoch.get(cid) and not keep_deadline:
                self.clear_deadline(cid)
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
            noop = (
                action == "start" and current and current.driver.healthy and not current.cleanup_failed
            ) or (action == "stop" and not current)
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
                        from ..search.policy import revalidate

                        revalidate(self.router, who, r)
                    else:
                        endpoint = "images" if c["model"] == self.cfg.defaults["images"] else "chat"
                        r = self.router.settings(who, {}, endpoint, c["model"])
                        r["mode"] = "image" if endpoint == "images" else "normal"
                if current:
                    await self.stop_locked(cid, "manual_" + action)
                if action != "stop":
                    await self.start_locked(who, cid, r)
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
