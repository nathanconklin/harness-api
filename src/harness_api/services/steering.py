"""Single-supervisor admission, evidence and FIFO dispatch for live turn windows."""

import asyncio
from collections import deque
from dataclasses import dataclass, field

from ..adapters.steering import SCOPES, ActiveTurn, SteeringInstruction, SteeringObserver
from ..common import Fault, fields, found, require, uid
from ..security import check_content
from .sessions import Lease

PENDING = "('received','sending','acknowledged')"
FINAL = {"delivered", "rejected", "failed"}


def public(row):
    return dict(
        id=row["id"],
        conversation_id=row["cid"],
        run_id=row["rid"],
        turn_id=row["turn_token"],
        source="human",
        message=row["message"],
        status=row["status"],
        submitted_at=row["submitted_at"],
        sending_at=row["sending_at"],
        acknowledged_at=row["acknowledged_at"],
        delivered_at=row["delivered_at"],
        received_event_seq=row["received_seq"],
        last_event_seq=row["last_seq"],
        delivery_evidence=row["evidence"],
        error=row["error_code"],
    )


@dataclass
class Window:
    run: dict
    lease: Lease
    native: ActiveTurn
    token: str = field(default_factory=lambda: uid("turn"))
    queue: deque = field(default_factory=deque)
    task: asyncio.Task | None = None


class Steering:
    def __init__(self, svc):
        self.svc = svc
        self.db = svc.db
        self.windows = {}
        self.tasks = set()

    def readable(self, who, rid, cid=None):
        r = self.db.run(rid, who.owner)
        self.db.conversation_for(who, r["conversation_id"])
        require(
            (cid is None or r["conversation_id"] == cid)
            and (not who.application or r.get("initiator_application")),
            404,
            "not_found",
            "Resource not found.",
        )
        require(r["model"] in who.policy.allowed_routes, 403, "forbidden", "Route unavailable.")
        return r

    def authorized(self, who, r):
        return (
            SCOPES <= who.policy.scopes
            and (who.application or r.get("initiator_kid") == who.kid)
            and who.application == r.get("initiator_application", False)
            and (r["mode"] != "goal" or who.policy.max_goal_seconds > 0)
        )

    def supported(self, r):
        reg = self.svc.router.registry
        caps = reg.steering(r["model"])
        return bool(caps and r["mode"] in caps.modes)

    def snapshot(self, who, r):
        w = self.windows.get(r["id"])
        supported = self.supported(r)
        allowed = self.authorized(who, r)
        available = bool(supported and allowed and w and self.current(w))
        count = self.db.sql(
            f"SELECT count(*) FROM steering_instructions WHERE rid=? AND status IN {PENDING}", r["id"]
        ).fetchone()[0]
        phase = "executing" if available else r["status"]
        if phase == "running" and r["mode"] == "goal" and not w:
            phase = "between_turns"
        return dict(
            supported=supported,
            available=available,
            active_turn_id=w.token if available else None,
            phase=phase,
            pending_count=count,
            reason=None
            if available
            else "unsupported_capability"
            if not supported
            else "forbidden"
            if not allowed
            else "run_not_steerable",
        )

    def current(self, w):
        r = w.run
        return (
            self.windows.get(r["id"]) is w
            and r["status"] == "running"
            and r["id"] not in self.svc.controls
            and not self.svc.shutting_down
            and self.svc.sessions.live.get(r["conversation_id"]) is w.lease
            and w.lease.state == "busy"
            and w.lease.driver.healthy
            and w.lease.driver.active_turn() == w.native
        )

    def bind(self, r, lease):
        if hasattr(lease.driver, "observer"):
            lease.driver.observer = None
        if not self.supported(r) or not hasattr(lease.driver, "steer"):
            return
        rid, cid = r["id"], r["conversation_id"]

        def opened(native):
            require(rid not in self.windows and lease.driver.active_turn() == native, 502, "turn_mismatch")
            w = Window(r, lease, native)
            self.windows[rid] = w
            self.db.event(cid, rid, "turn.steering_opened", {"turn_id": w.token})

        def evidence(native, sid, status):
            row = self.db.sql(
                """SELECT * FROM steering_instructions WHERE id=? AND rid=?
                AND generation=? AND native_thread_id=? AND native_turn_id=?""",
                sid,
                rid,
                lease.generation,
                native.thread,
                native.turn,
            ).fetchone()
            if row and row["status"] != "received":
                with self.db.tx():
                    if status == "delivered" and r["mode"] == "plan" and r.pop("proposal", None):
                        # A late confirmation may race an answer on this run.
                        # Preserve the latest status and interaction fields.
                        saved = self.db.run(rid)
                        if saved.get("dispatch_id") == r.get("dispatch_id"):
                            saved.pop("proposal", None)
                            self.db.put_run(saved)
                    self.transition(row, status, "native_rejected" if status == "rejected" else None)

        lease.driver.observer = SteeringObserver(opened, lambda reason: self.close(rid, reason), evidence)

    def close(self, rid, reason):
        w = self.windows.pop(rid, None)
        if not w:
            return
        if w.task and w.task is not asyncio.current_task():
            w.task.cancel()
        with self.db.tx():
            for row in self.db.sql(
                f"SELECT * FROM steering_instructions WHERE turn_token=? AND status IN {PENDING}", w.token
            ).fetchall():
                self.transition(row, "rejected" if row["status"] == "received" else "uncertain", reason)
            self.db.event(
                w.run["conversation_id"],
                rid,
                "turn.steering_closed",
                {"turn_id": w.token, "reason": reason},
            )

    def recover(self):
        for row in self.db.sql(f"SELECT * FROM steering_instructions WHERE status IN {PENDING}").fetchall():
            self.transition(
                row, "failed" if row["status"] == "received" else "uncertain", "dispatch_interrupted"
            )

    def transition(self, row, status, error=None):
        previous = row["status"]
        late_ack = status == "acknowledged" and previous in {"delivered", "uncertain"}
        if (
            previous == status
            or (previous in FINAL and not late_ack)
            or (status == "acknowledged" and row["acknowledged_at"] is not None)
        ):
            return
        state = previous if late_ack else status
        if late_ack:
            error = row["error_code"]
        now = self.db.clock.now()
        with self.db.tx():
            data = dict(steering_id=row["id"], turn_id=row["turn_token"], status=state)
            evidence = row["evidence"]
            if status == "delivered":
                self.db.save(self.db.conv(row["cid"]), False)
                caps = self.svc.router.registry.steering(self.db.run(row["rid"])["model"])
                evidence = data["evidence"] = caps.delivery_evidence if caps else "adapter_confirmed"
            if error:
                data["error"] = error
            seq = self.db.event(row["cid"], row["rid"], "steering." + status, data)
            self.db.sql(
                """UPDATE steering_instructions SET status=?, last_seq=?, error_code=?, evidence=?,
                sending_at=coalesce(sending_at,?), acknowledged_at=coalesce(acknowledged_at,?),
                delivered_at=coalesce(delivered_at,?) WHERE id=?""",
                state,
                seq,
                error,
                evidence,
                now if status == "sending" else None,
                now if status == "acknowledged" else None,
                now if status == "delivered" else None,
                row["id"],
            )
            self.db.audit(row["initiator_kid"], "steering." + status, row["id"])

    def record(self, rid, sid):
        return found(
            self.db.sql("SELECT * FROM steering_instructions WHERE id=? AND rid=?", sid, rid).fetchone()
        )

    def validate(self, who, r):
        require(self.authorized(who, r), 403, "forbidden", "Only the authorized initiating key may steer.")
        require(
            self.supported(r),
            501,
            "unsupported_capability",
            "Native steering unavailable for this adapter.",
        )
        self.svc.router.revalidate(who, r)
        self.svc.router.revalidate(self.svc.auth.current(r["kid"]), r)
        if r.get("approved_by"):
            self.svc.auth.current(r["approved_by"]).need("plans:approve")

    def submit(self, who, rid, data, token, key):
        r = self.readable(who, rid)
        require(self.authorized(who, r), 403, "forbidden", "Only the authorized initiating key may steer.")
        # An unsupported adapter cannot supply a token. With both headers present,
        # a retry can still retrieve a past receipt after qualification changes.
        if not token or not key:
            self.validate(who, r)
        fields(data, {"message"})
        message = data.get("message")
        require(
            isinstance(message, str)
            and message.strip()
            and all(
                s in "\t\r\n"
                or ord(s) >= 32
                and not 127 <= ord(s) <= 159
                and not 0xD800 <= ord(s) <= 0xDFFF
                for s in message
            ),
            param="message",
        )
        require(
            len(message.encode()) <= self.svc.cfg.limits.steering_bytes,
            413,
            "request_limit",
            "Instruction too long.",
        )
        check_content(message)
        require(token and len(token) <= 200, param="X-Harness-Turn-Id")
        require(key, param="Idempotency-Key")
        cid = r["conversation_id"]
        w = self.windows.get(rid)

        def create():
            self.validate(who, r)
            require(w and self.current(w), 409, "run_not_steerable", "No eligible active turn.")
            require(token == w.token, 409, "turn_mismatch", "The active turn has changed.")
            require(
                self.snapshot(who, r)["pending_count"] < self.svc.cfg.limits.steering_pending,
                429,
                "steering_capacity",
                "Too many pending steering instructions.",
            )
            sid = uid("steer")
            seq = self.db.event(
                cid, rid, "steering.received", dict(steering_id=sid, turn_id=token, status="received")
            )
            history = self.db.conv(cid)["history"]
            self.db.sql(
                """INSERT INTO steering_instructions
                (id,cid,rid,turn_token,native_thread_id,native_turn_id,generation,initiator_kid,message,
                 status,submitted_at,received_seq,last_seq,anchor) VALUES(?,?,?,?,?,?,?,?,?,'received',?,?,?,?)""",
                sid,
                cid,
                rid,
                token,
                w.native.thread,
                w.native.turn,
                w.lease.generation,
                who.kid,
                message,
                self.db.clock.now(),
                seq,
                seq,
                history[-1]["id"] if history else None,
            )
            self.db.audit(who.kid, "steering.received", sid)
            return sid

        sid, duplicate = self.db.dedup(
            who.ledger_owner,
            key,
            ["steer", None if who.application else who.kid, rid, token, message],
            create,
        )
        if not duplicate:
            w.queue.append(sid)
            if not w.task or w.task.done():
                w.task = asyncio.create_task(self.dispatch(w))
                self.tasks.add(w.task)
                w.task.add_done_callback(self.tasks.discard)
        return public(self.record(rid, sid)), duplicate

    async def dispatch(self, w):
        rid = w.run["id"]
        while w.queue:
            sid = w.queue.popleft()
            row = self.record(rid, sid)
            if row["status"] != "received":
                continue
            try:
                self.validate(self.svc.auth.current(row["initiator_kid"]), w.run)
                require(self.current(w), 409, "turn_mismatch")
            except Fault as error:
                self.transition(row, "rejected", error.code)
                continue
            self.transition(row, "sending")
            try:
                async with asyncio.timeout(self.svc.cfg.limits.steering_ack):
                    result = await w.lease.driver.steer(SteeringInstruction(sid, row["message"]), w.native)
                self.transition(self.record(rid, sid), result.status, result.error)
                if result.status == "uncertain":
                    self.close(rid, "delivery_uncertain")
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                self.close(rid, "delivery_uncertain")
                return
