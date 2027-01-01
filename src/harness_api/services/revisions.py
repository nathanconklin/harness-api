"""Hold exactly one managed tool call on the original worker for plan review."""

import asyncio
import json

from ..common import Fault, fields, require, uid
from .planning import approve_plan, make_plan, plan_digest, proposal
from .workspace import reconcile


class Revisions:
    def __init__(self, svc):
        self.svc = svc
        self.db = svc.db
        self.live = {}

    def recover(self):
        for row in self.db.sql("""SELECT data FROM interactions WHERE status='pending'
            AND json_extract(data,'$.kind')='plan_revision'""").fetchall():
            interaction = json.loads(row[0])
            r = self.db.run(interaction["run_id"])
            if "review_started_at" in interaction:
                # A crashed worker cannot settle its timer. Charge work up to the
                # last possible review deadline, never the full server downtime.
                end = min(self.db.clock.now(), interaction["review_expires_at"])
                r["elapsed"] = interaction["elapsed_before_review"] + max(
                    0, end - interaction["review_started_at"]
                )
            interaction.update(status="expired")
            self.db.put_interaction(interaction)
            self.db.event(
                r["conversation_id"],
                r["id"],
                "plan.revision_expired",
                {"interaction_id": interaction["id"]},
            )
            r.pop("interaction_id", None)
            self.svc.fail(
                r,
                Fault(409, "revision_expired", "The original turn ended. Review before resuming."),
                "interrupted",
            )

    def lost(self, cid):
        if cid in self.live:
            future = self.live[cid][-1]
            if not future.done():
                future.set_exception(Fault(503, "revision_expired", "The review worker stopped."))

    async def wait(self, r, lease, event, started):
        cid, rid = r["conversation_id"], r["id"]
        self.svc.steering.close(rid, "plan_revision")
        require(not self.svc.sessions.due(cid), 503, "revision_expired", "The review deadline has elapsed.")
        require(
            r["mode"] == "goal"
            and (
                self.db.sql(
                    "SELECT 1 FROM steering_instructions WHERE rid=? AND status='delivered'", rid
                ).fetchone()
                or self.db.sql(
                    "SELECT 1 FROM search_actions a JOIN search_turns t ON t.id=a.turn_id WHERE t.rid=? AND t.id=?",
                    rid,
                    r.get("search_turn"),
                ).fetchone()
            ),
            502,
            "unexpected_revision",
        )
        reconcile(self.db, cid, rid)
        c = self.db.conv(cid)
        draft = make_plan(
            c, dict(r, proposal=proposal(event["proposal"])), event["objective"], self.svc.cfg.goal_checks
        )
        require(
            draft["checks"], 409, "verification_required", "Keep independent checks in the revised plan."
        )
        iid = uid("revision")
        now = self.db.clock.now()
        elapsed = r["elapsed"] + self.db.clock.mono() - started
        policy = self.svc.auth.current(r["kid"]).policy
        remaining = min(
            3600,
            self.svc.sessions.deadlines[cid] - self.db.clock.mono(),
            min(self.svc.cfg.limits.goal, policy.max_goal_seconds) - elapsed,
        )
        require(remaining > 0, 503, "revision_expired", "The review deadline has elapsed.")
        interaction = dict(
            id=iid,
            conversation_id=cid,
            run_id=rid,
            kind="plan_revision",
            status="pending",
            blocking=True,
            revision=1,
            plan=draft,
            review_started_at=now,
            review_expires_at=now + remaining,
            elapsed_before_review=elapsed,
            workspace_version=c["workspace_version"],
        )
        future = asyncio.get_running_loop().create_future()
        with self.db.tx():
            r["interaction_id"] = iid
            self.db.put_interaction(interaction)
            self.svc.transition(r, "awaiting_input")
            self.db.event(
                cid,
                rid,
                "plan.revision_requested",
                dict(
                    interaction_id=iid,
                    plan_id=draft["id"],
                    revision=draft["revision"],
                    revision_digest=draft["digest"],
                ),
            )
        self.live[cid] = (r, lease, lease.driver.turn_id, future)
        try:
            async with asyncio.timeout(remaining):
                await future
            require(
                self.svc.sessions.live.get(cid) is lease and lease.driver.healthy, 503, "revision_expired"
            )
            self.svc.auth.current(r["kid"]).need("runs:execute")
            if r.get("approved_by"):
                self.svc.auth.current(r["approved_by"]).need("plans:approve")
        finally:
            self.live.pop(cid, None)
            if r.pop("interaction_id", None):
                interaction.update(status="expired")
                self.db.put_interaction(interaction)
                self.db.event(cid, rid, "plan.revision_expired", {"interaction_id": iid})

    def decide(self, who, pid, data, key, approve):
        self.svc.auth.current(who.kid).need("plans:approve")
        fields(data, {"conversation_id", "revision", "revision_digest", "interaction_id"})
        cid, iid = data.get("conversation_id"), data.get("interaction_id")
        require(isinstance(cid, str) and isinstance(iid, str) and type(data.get("revision")) is int and key)
        self.db.conversation_for(who, cid)

        def submit():
            i = self.db.interaction(iid, who.owner)
            require(
                cid in self.live
                and i["conversation_id"] == cid
                and i["kind"] == "plan_revision"
                and i["status"] == "pending",
                409,
                "stale_interaction",
                "Revision is no longer pending.",
            )
            r, lease, turn, future = self.live[cid]
            plan = i["plan"]
            require(r["model"] in who.policy.allowed_routes, 403, "forbidden")
            require(
                not future.done()
                and self.db.clock.now() < i["review_expires_at"]
                and r.get("interaction_id") == iid
                and r["status"] == "awaiting_input"
                and self.svc.sessions.live.get(cid) is lease
                and not self.svc.sessions.due(cid)
                and lease.driver.healthy
                and lease.driver.turn_id == turn
                and not getattr(lease.driver, "completed", None)
                and not self.svc.sessions.locks[cid].locked(),
                409,
                "stale_interaction",
                "Original turn unavailable.",
            )
            c = self.db.conv(cid)
            require(
                plan["id"] == pid
                and data["revision"] == plan["revision"] == len(c["plans"]) + 1
                and data.get("revision_digest") == plan["digest"] == plan_digest(plan)
                and c["workspace_version"] == plan["workspace_version"],
                409,
                "stale_plan",
                "Review the current revision.",
            )
            self.svc.router.revalidate(self.svc.auth.current(r["kid"]), r)
            reconcile(self.db, cid)
            if approve:
                approve_plan(plan, who.kid, self.db.clock)
                c["plans"].append(plan)
                c["grants"] = []
                self.db.save(c)
                r.update(
                    plan_id=pid,
                    plan_revision=plan["revision"],
                    approved_by=who.kid,
                    plan_digest=plan["digest"],
                    objective=plan["text"],
                    prompt=plan["text"],
                    checks=plan["checks"],
                    criteria=plan["criteria"],
                    tasks=[dict(text=t, status="pending") for t in plan["tasks"]],
                )
                r.pop("check_descriptions", None)
                if plan.get("check_descriptions"):
                    r["check_descriptions"] = plan["check_descriptions"]
            r["granted_operations"] = []
            r.pop("interaction_id")
            r["revision_result"] = dict(
                approved=approve,
                objective=r["objective"],
                tasks=r["tasks"],
                criteria=r["criteria"],
                checks=r["checks"],
            )
            i.update(status="resolved", approved=approve, revision=2)
            self.db.put_interaction(i)
            result = dict(
                interaction_id=iid, run_id=r["id"], plan_id=pid, revision=plan["revision"], approved=approve
            )
            event = "plan.approved" if approve else "plan.revision_rejected"
            self.db.event(cid, r["id"], event, result)
            self.db.audit(who.kid, event, iid)
            self.svc.transition(r, "running")
            return result

        result, duplicate = self.db.dedup(
            who.ledger_owner, key, ["plan_review", who.kid, approve, pid, data], submit
        )
        if not duplicate:
            self.live[cid][-1].set_result(True)
        return result
