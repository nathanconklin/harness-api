import asyncio
import json
import re
from dataclasses import asdict

from ..common import Fault, digest, encode, parse, require, uid
from ..config import CODEX, IMAGE
from ..search.evidence import Evidence, safe_answer
from ..search.models import EffectiveSearchPolicy
from ..search.policy import resolve_search, revalidate
from ..security import check_content
from .activity import Activity
from .contracts import limit_text, tokenizer, validate_result
from .files import Files, validate_image
from .observations import observe_commands
from .planning import approve_plan, make_plan, plan_digest, policy_digest
from .references import describe
from .revisions import Revisions
from .sessions import Sessions
from .steering import Steering
from .text_stream import TextStream
from .vision import prepare_images
from .workspace import inspect_recovery, reconcile


def public_run(r):
    return {
        k: v
        for k, v in r.items()
        if k
        not in {
            "kid",
            "search_policy",
            "search_sources",
            "search_turn",
            "search_generation",
            "search_bytes",
            "initiator_kid",
            "initiator_application",
            "revision_result",
            "approved_by",
            "permission_policy",
            "dispatch_id",
            "tool_result",
            "input",
            "tools",
            "instructions",
            "continuation",
            "answer",
            "prompt",
            "cursor",
            "native_request",
            "granted_operations",
            "authorized_operation",
            "dependency_lock",
            "context_files",
            "pending_context",
            "input_images",
        }
    }


def output(r, text, tool=None, activity="", calls=(), annotations=()):
    fields = dict(id=r["output_id"], model=r["model"])
    if r["endpoint"] == "responses":
        items = [
            dict(
                id="msg_" + r["output_id"].split("_", 1)[1],
                type="message",
                role="assistant",
                status="completed",
                content=[dict(type="output_text", text=text, annotations=list(annotations))],
            )
        ]
        if tool:
            if not text:
                items.clear()
            items.append(
                dict(
                    type="function_call",
                    id=uid("fc"),
                    call_id=tool["id"],
                    status="completed",
                    **tool["function"],
                )
            )
        return dict(
            **fields,
            object="response",
            created_at=int(r["created_at"]),
            status="incomplete"
            if r["status"] == "paused" or r.get("finish_reason") == "length"
            else "completed",
            output=[*calls, *items],
            parallel_tool_calls=False,
            tool_choice="auto",
            tools=(
                [dict(type="web_search", external_web_access=r["search_policy"]["mode"] == "live")]
                if r.get("search_policy", {}).get("builtin")
                else []
            )
            + [dict(type="function", **t["function"]) for t in r.get("tools", [])],
            metadata={},
            error=None,
            incomplete_details={"reason": "max_output_tokens"}
            if r.get("finish_reason") == "length"
            else None,
            instructions=None,
            conversation={"id": r["conversation_id"]},
            usage=r.get("usage"),
        )
    message = dict(role="assistant", content=text or None)
    if annotations:
        message["annotations"] = [
            dict(type="url_citation", url_citation={k: v for k, v in ann.items() if k != "type"})
            for ann in annotations
        ]
    if activity:
        message["reasoning_content"] = activity
    if tool:
        message["tool_calls"] = [tool]
    result = dict(
        **fields,
        object="chat.completion",
        created=int(r["created_at"]),
        choices=[
            dict(
                index=0,
                message=message,
                finish_reason="tool_calls" if tool else r.get("finish_reason", "stop"),
            )
        ],
    )
    if r.get("usage"):
        result["usage"] = r["usage"]
    return result


def append(c, role, text):
    c["history"].append(dict(id=uid("msg"), role=role, content=text))


class Runs:
    def __init__(self, db, router, auth):
        self.db = db
        self.router = router
        self.auth = auth
        self.cfg = db.settings
        self.sessions = Sessions(db, router)
        self.steering = Steering(self)
        self.revisions = Revisions(self)
        self.sessions.on_stop = self.revisions.lost
        self.files = Files(db)
        self.parsers = asyncio.Semaphore(db.settings.limits.concurrent)
        self.tasks = {}
        self.key_slots = {}
        self.controls = {}
        self.streams: dict[str, TextStream] = {}
        self.slots = asyncio.Semaphore(self.cfg.limits.concurrent)
        self.shutting_down = False

    def evidence(self, r):
        policy = r.get("search_policy")
        if policy and policy.get("execution"):
            return Evidence(self.db, r, self.router.search.get(policy["execution"]))

    def reconcile(self):
        with self.db.tx():
            self.steering.recover()
            self.revisions.recover()
            for row in self.db.sql("SELECT data FROM runs WHERE status IN ('queued','running')").fetchall():
                r = json.loads(row[0])
                r["uncertain"] = r["status"] == "running"
                if r["uncertain"]:
                    if evidence := self.evidence(r):
                        evidence.settle(interrupted=True)
                    c = self.db.conv(r["conversation_id"])
                    c.pop("native", None)
                    c["grants"] = []
                    self.db.save(c, False)
                self.transition(r, "interrupted")
            for row in self.db.sql("SELECT data FROM conversations").fetchall():
                c = json.loads(row[0])
                if c.pop("active_generation", None) is not None:
                    c["shutdown"] = "process_exit"
                    c["session_stopped"] = self.db.clock.now()
                    self.db.event(c["id"], None, "session.stopped", {"reason": "process_exit"})
                if not self.db.workspace(c["id"]).is_dir():
                    c["recovery"] = "blocked"
                self.db.save(c, False)

    def transition(self, r, status, *, reason=None):
        r["status"] = status
        self.db.put_run(r)
        self.db.event(
            r["conversation_id"], r["id"], "run." + status, {"reason": reason} if reason else None
        )

    def kick(self, cid):
        if self.shutting_down or cid in self.tasks:
            return
        pending = self.db.pending(cid)
        if not pending and cid not in self.sessions.live:
            # Admission arms the timer before a worker is allocated. A capacity
            # refusal or queued cancellation can finish without ever getting one.
            self.sessions.clear_deadline(cid)
        if not pending or pending[0]["status"] != "queued":
            return
        task = asyncio.create_task(self.worker(cid, pending[0]["id"]))
        self.tasks[cid] = task

        def done(task):
            self.tasks.pop(cid, None)
            if not task.cancelled() and task.exception():
                self.db.audit(None, "dispatcher", cid, "failed")
                return
            self.kick(cid)

        task.add_done_callback(done)

    def admit(
        self,
        who,
        body,
        endpoint,
        cid,
        key,
        header,
        history,
        prompt,
        refs,
        version,
        prepared=None,
        search=None,
        session_mode=None,
        interaction_mode=None,
    ):
        who.need("runs:execute", "conversations:write")
        bound = self.db.conversation_for(who, cid) if cid else None
        settings = self.router.settings(who, body, endpoint, bound and bound["model"], header)
        ext = body.get("harness", {})
        check_content(body)
        mode = ext.get("mode", body.get("mode"))
        require(mode is None or mode in ("plan", "normal", "goal"), param="mode")
        match = (
            None
            if endpoint == "images" or who.policy.chatbot
            else re.match(r"^/(plan|goal)(?:\s+|$)", prompt)
        )
        if match:
            require(not mode or mode == match[1], param="mode")
            mode = match[1]
            prompt = prompt[match.end() :]
        mode = "image" if endpoint == "images" else mode or "normal"
        if interaction_mode:
            require(
                interaction_mode == "stateless"
                and endpoint == "chat"
                and mode == "normal"
                and settings["model"] == CODEX
                and not cid
                and not session_mode,
                400,
                "invalid_interaction_mode",
                "Use stateless for a fresh normal Codex Chat request.",
                "X-Harness-Interaction-Mode",
            )
        if session_mode:
            require(
                session_mode == "visual-once"
                and not cid
                and mode in ("normal", "image")
                and settings["model"] in (CODEX, IMAGE)
                and (endpoint != "images" or not ext.get("mode")),
                400,
                "invalid_session_mode",
                "Use visual-once for a fresh normal Codex request or image generation.",
                "X-Harness-Session-Mode",
            )
        if (
            mode == "goal"
            and not (bound and bound["plans"])
            and not self.cfg.goal_checks
            and not self.router.registry.simulation
            and not body.get("plan_id")
            and not prompt.startswith("plan_")
        ):
            require(
                who.policy.max_goal_seconds > 0 and prompt.strip(),
                403,
                "forbidden",
                "Goals disabled or missing an objective.",
            )
            mode = "plan"
        if mode == "plan":
            require(
                not body.get("tools"),
                400,
                "read_only",
                "Client tools are disabled during read-only planning.",
            )
        if mode == "goal":
            require(who.policy.max_goal_seconds > 0, 403, "forbidden", "Goals disabled.")

        require(
            body.get("_schema") is None or mode == "normal",
            400,
            "structured_mode",
            "Use structured output in normal mode.",
        )
        if body.get("_images"):
            require(
                "image_input" in self.router.registry.features(settings["model"]),
                400,
                "vision_unavailable",
                "Qualify image input for this model.",
            )
        policy = (
            resolve_search(
                self.router,
                who,
                search,
                settings,
                mode,
                bound["plans"][-1] if mode == "goal" and bound and bound["plans"] else None,
            )
            if search
            else None
        )
        model_name = settings["effective"]["underlying_model"]
        encoding = (
            "fixture"
            if self.router.registry.simulation
            else self.router.registry.reports[settings["model"]].get("tokenizers", {}).get(model_name)
        )
        if body.get("max_tokens") and not self.router.registry.simulation:
            tokenizer(encoding)

        def create():
            c = bound
            if c:
                self.db.verify_checkpoint(cid)
                require(c["recovery"] != "blocked", 409, "recovery_blocked", "Check recovery status.")
                require(version in (None, c["rev"]), 409, "revision_conflict", "Reload conversation.")
                pending = self.db.pending(cid)
                require(
                    not any(item.get("session_mode") == "visual-once" for item in pending),
                    409,
                    "run_waiting",
                    "Finish or cancel the single-use run before starting another.",
                )
                require(
                    len(pending) < self.cfg.limits.queue, 429, "queue_full", "Conversation queue is full."
                )
                require(
                    not (refs or body.get("_images")) or not pending,
                    409,
                    "workspace_busy",
                    "Finish pending work before attaching files.",
                )
                require(
                    not pending
                    or pending[0]["status"]
                    not in ("awaiting_permission", "awaiting_input", "interrupted", "paused"),
                    409,
                    "run_waiting",
                    "Resolve or cancel the pending run first.",
                )
                if history:
                    old = [(m["role"], m["content"]) for m in c["history"]]
                    require(
                        old == [(m["role"], m["content"]) for m in history],
                        409,
                        "history_conflict",
                        "History does not match.",
                    )
            if mode == "image":
                count = self.db.sql(
                    """SELECT count(*) FROM runs r WHERE kid=? AND created>=?
                       AND json_extract(data,'$.mode')='image'
                       AND NOT (status='failed'
                         AND coalesce(json_extract(data,'$.error.code'),'')='session_capacity'
                         AND NOT EXISTS (SELECT 1 FROM dispatch d WHERE d.rid=r.id))""",
                    who.kid,
                    int(self.db.clock.now() // 86400) * 86400,
                ).fetchone()[0]
                require(
                    count < who.policy.max_daily_images, 429, "image_budget", "Daily image budget reached."
                )
            if "goal_confirmation" in body:
                require(
                    mode == "goal"
                    and c
                    and not c["plans"]
                    and self.cfg.goal_checks
                    and body["goal_confirmation"]
                    == digest(
                        [who.kid, cid, c["rev"], c["workspace_version"], prompt, self.cfg.goal_checks]
                    ),
                    409,
                    "goal_changed",
                    "Review the current objective, workspace and checks.",
                )
            if mode == "goal" and not (c and c["plans"]):
                require(
                    not body.get("plan_id") and not prompt.startswith("plan_") and bool(prompt.strip()),
                    409,
                    "unknown_plan",
                    "Provide an objective or an existing plan.",
                )
            if mode == "goal" and c and c["plans"]:
                p = c["plans"][-1]
                require(
                    not p.get("draft"), 409, "plan_revision_required", "Request a corrected plan first."
                )
                expected = p["id"] + "@" + str(p["revision"])
                explicit = (prompt.strip().split() or [""])[0] == expected or (
                    body.get("plan_id") == p["id"] and body.get("plan_revision") == p["revision"]
                )
                require(
                    (explicit or p["approved"])
                    and p["workspace_version"] == c["workspace_version"]
                    and not refs
                    and not body.get("_images")
                    and not pending,
                    409,
                    "approval_required",
                    "Approve the current plan revision first.",
                )
                if explicit:
                    who.need("plans:approve")
                    approve_plan(p, who.kid, self.db.clock)
                    self.db.event(
                        cid, None, "plan.approved", {"plan_id": p["id"], "revision": p["revision"]}
                    )
                else:
                    require(
                        not prompt.strip().startswith("plan_"),
                        409,
                        "stale_plan",
                        "Use the latest plan revision.",
                    )
                    require(
                        p.get("approved_by") and p.get("digest"),
                        409,
                        "approval_required",
                        "Review this plan under the current version.",
                    )
                    self.auth.current(p["approved_by"]).need("plans:approve")
            staged = self.files.prepare(who, refs, prepared)
            input_images = prepare_images(self.files, who, body.get("_images"))
            require(
                not staged.keys() & input_images.keys(),
                409,
                "collision",
                "Image filename conflicts with another attachment.",
            )
            for name, png in input_images.items():
                previous = self.db.sql("SELECT * FROM files WHERE cid=? AND path=?", cid, name).fetchone()
                if previous:
                    require(previous["sha"] == digest(png), 409, "image_changed", "Image path has changed.")
                else:
                    staged[name] = png
            if not c:
                c = self.db.new(who.owner, settings["model"], application=who.application)
                for msg in history:
                    append(c, msg["role"], msg["content"])
            c["model"] = settings["model"]
            if staged:
                self.files.attach(c, staged)
            self.sessions.before_admission(c["id"])
            rid = uid("run")
            r = dict(
                id=rid,
                conversation_id=c["id"],
                kid=who.kid,
                initiator_kid=who.kid,
                initiator_application=who.application,
                created_at=self.db.clock.now(),
                endpoint=endpoint,
                prompt=prompt,
                mode=mode,
                **settings,
                instructions=body.get("instructions", ""),
                tools=body.get("tools", []),
                size=body.get("size", "auto"),
                max_tokens=body.get("max_tokens"),
                tokenizer=encoding,
                include_usage=body.get("stream_options", {}).get("include_usage", False),
                response_schema=body.get("_schema"),
                input_images=list(input_images),
                image_hashes={k: digest(v) for k, v in input_images.items()},
                steps=[],
                attempt=0,
                elapsed=0,
                artifacts=[],
            )
            if "client_turn" in body:
                require(
                    isinstance(body["client_turn"], str)
                    and re.fullmatch("[a-zA-Z0-9_-]{1,128}", body["client_turn"])
                )
                r["client_turn"] = body["client_turn"]
            if session_mode:
                r["session_mode"] = session_mode
            if interaction_mode:
                r["interaction_mode"] = interaction_mode
            if policy:
                r["search_policy"] = asdict(policy)
                r["web_search"] = dict(
                    policy.public(),
                    status="enabled" if policy.execution else "disabled",
                    retrieval="unknown" if policy.execution else "disabled",
                )
            if mode == "goal" and c["plans"]:
                r["plan_id"] = c["plans"][-1]["id"]
                r["plan_revision"] = c["plans"][-1]["revision"]
            if mode == "goal":
                plan = c["plans"][-1] if c["plans"] else {}
                r["criteria"] = plan.get("criteria", [plan.get("text", prompt)])
                r["objective"] = plan.get("text", prompt)
                if plan:
                    r["prompt"] = r["objective"]
                r["tasks"] = [dict(text=t, status="pending") for t in plan.get("tasks", [prompt])]
                r["checks"] = plan.get("checks", self.cfg.goal_checks)
                if plan.get("check_descriptions"):
                    r["check_descriptions"] = plan["check_descriptions"]
                r["plan_digest"] = plan.get("digest")
                r["approved_by"] = plan.get("approved_by")
                r["step_budget"] = self.cfg.limits.max_steps
            return self.enqueue(c, r)

        with self.db.tx():
            ticket, duplicate = self.db.dedup(
                who.ledger_owner, key, [endpoint, cid, body, header, version], create
            )
        self.db.conversation_for(who, ticket["cid"])
        if not duplicate:
            self.kick(ticket["cid"])
        return ticket

    def enqueue(self, c, r):
        r.pop("text_idle_seconds", None)  # Each new HTTP exchange opts in independently.
        self.sessions.before_admission(c["id"])
        self.sessions.renew(c)
        self.db.save(c)
        r["output_id"] = uid("resp" if r["endpoint"] == "responses" else "chatcmpl")
        r["attempt"] += 1
        for name in ("error", "dispatch_id", "blocker", "finish_reason"):
            r.pop(name, None)
        r["cursor"] = self.db.sql(
            "SELECT coalesce(max(seq),0) FROM events WHERE cid=?", c["id"]
        ).fetchone()[0]
        self.transition(r, "queued")
        if "web_search" in r and not r["web_search"]["execution"]:
            self.db.event(
                c["id"], r["id"], "web_search.policy", dict(r["web_search"], output_id=r["output_id"])
            )
        self.db.audit(r["kid"], "run.accept", r["id"])
        return dict(
            cid=c["id"],
            rid=r["id"],
            oid=r["output_id"],
            cursor=r["cursor"],
            revision=c["rev"],
            session_mode=r.get("session_mode"),
            web_search=r.get("web_search"),
            builtin=r.get("search_policy", {}).get("builtin", False),
            include_sources=r.get("search_policy", {}).get("include_sources", False),
        )

    async def worker(self, cid, rid):
        r = self.db.run(rid)
        started = None
        lease = None
        try:
            who = self.auth.current(r["kid"])
            slot = self.key_slots.setdefault(who.kid, asyncio.Semaphore(who.policy.max_concurrent_runs))
            async with slot, self.slots:
                if self.db.run(rid)["status"] != "queued":
                    return
                who = self.auth.current(r["kid"])
                self.router.revalidate(who, r)
                revalidate(self.router, who, r)
                reconcile(self.db, cid)
                if r.get("approved_by"):
                    self.auth.current(r["approved_by"]).need("plans:approve")
                    plan = self.db.conv(cid)["plans"][-1]
                    require(
                        plan["approved"]
                        and plan_digest(plan) == plan["digest"] == r["plan_digest"]
                        and plan["approved_by"] == r["approved_by"]
                        and plan["revision"] == r["plan_revision"]
                        and (
                            r.get("admitted")
                            or plan["workspace_version"] == self.db.conv(cid)["workspace_version"]
                        ),
                        409,
                        "stale_plan",
                        "Approve the current plan before starting.",
                    )
                lease = await self.sessions.ensure(who, cid, r)
                if self.db.run(rid)["status"] != "queued":
                    return
                revalidate(self.router, self.auth.current(r["kid"]), r)
                if r.get("authorized_operation"):
                    require(
                        r.get("permission_policy") == policy_digest(who, self.cfg),
                        409,
                        "stale_permission",
                        "Reauthorize under current policy.",
                    )
                c = self.db.conv(cid)
                r["granted_operations"] = []
                for grant in c["grants"]:
                    if grant.get("policy") != policy_digest(who, self.cfg):
                        continue
                    if grant["workspace_version"] != c["workspace_version"] or grant["kid"] != who.kid:
                        continue
                    if grant["decision"] == "allow_conversation" or (
                        grant["decision"] == "allow_run" and grant["run_id"] == rid
                    ):
                        who.need("permissions:decide")
                        r["granted_operations"].append(grant["operation"])
                # Only a file explicitly attached by the owner can declare broker inputs.
                if not r.get("admitted") and self.cfg.isolation.development_sources:
                    row = self.db.sql(
                        "SELECT * FROM files WHERE cid=? AND path=? AND purpose='user_data'",
                        cid,
                        "uploads/harness-dependencies.json",
                    ).fetchone()
                    if row:
                        require(
                            row["bytes"] <= 1024**2, 413, "lock_limit", "Dependency declaration too large."
                        )
                        lock = parse(self.files.read(row))
                        require(isinstance(lock, dict), param="harness-dependencies.json")
                        r["dependency_lock"] = lock
                if c.get("recovery") == "reconstructed":
                    r["context_files"] = [
                        dict(row)
                        for row in self.db.sql(
                            "SELECT path,sha,bytes FROM files WHERE cid=? ORDER BY path LIMIT 200", cid
                        )
                    ]
                lease.state = "busy"
                started = self.db.clock.mono()
                budget = getattr(self.cfg.limits, r["mode"])
                if r["mode"] == "goal":
                    budget = min(budget, who.policy.max_goal_seconds)
                idle = r.get("text_idle_seconds")
                progress = self.streams.setdefault(r["output_id"], TextStream()) if idle else None
                require(
                    idle or budget > r["elapsed"], 409, "budget_exhausted", "Execution budget exhausted."
                )
                with self.db.tx():
                    if not r.get("admitted"):
                        if r["mode"] != "image":
                            append(c, "user", r["prompt"])
                        r["admitted"] = True
                        self.db.save(c)
                    r["dispatch_id"] = uid("dispatch")
                    self.db.sql(
                        "INSERT INTO dispatch VALUES(?,?,?,?,?)",
                        r["dispatch_id"],
                        cid,
                        rid,
                        "sending",
                        self.db.clock.now(),
                    )
                    evidence = self.evidence(r)
                    if evidence:
                        evidence.begin(lease.generation, bool(getattr(lease.driver, "pending", None)))
                    self.transition(r, "running")
                guard = progress.monitor(idle) if progress else asyncio.timeout(budget - r["elapsed"])
                async with guard:
                    c = dict(c, interventions=self.db.delivered(cid))
                    self.steering.bind(r, lease)
                    previous_elapsed = r["elapsed"]
                    try:
                        if progress and hasattr(lease.driver, "on_generation"):
                            lease.driver.on_generation = progress.advance
                        await self.consume(c, r, lease, started, evidence, progress)
                    except BaseException:
                        r["elapsed"] = previous_elapsed + self.db.clock.mono() - started
                        raise
                    finally:
                        if progress and hasattr(lease.driver, "on_generation"):
                            lease.driver.on_generation = None
                        self.steering.close(rid, "turn_ended")
                # Give the next queued request the released slot before it
                # considers reclaiming an unrelated idle worker.
                if lease.visual_run and r["status"] == "completed":
                    await self.sessions.finish_visual(cid, rid)
        except asyncio.CancelledError:
            control = self.controls.pop(rid, "interrupted")
            if lease:
                lease.driver.healthy = False
            self.fail(r, Fault(409, control, "Execution " + control + "."), control)
        except TimeoutError:
            code = "search_timeout" if r.get("search_policy", {}).get("execution") else "timeout"
            self.fail(r, Fault(504, code, "Execution exceeded its deadline."), "interrupted")
        except Fault as error:
            if r["mode"] == "goal" and error.code in {"step_limit", "tool_limit", "budget_exhausted"}:
                r["blocker"] = error.message
                self.fail(r, error, "paused")
            else:
                self.fail(
                    r, error, "interrupted" if r.get("dispatch_id") and error.status >= 500 else "failed"
                )
        except Exception:
            self.fail(
                r,
                Fault(502, "adapter_error", "Adapter or storage failed. Check recovery state."),
                "interrupted",
            )
        finally:
            self.streams.pop(r["output_id"], None)
            await self.sessions.finish_visual(cid, rid)
            if lease and self.sessions.live.get(cid) is lease and not lease.cleanup_failed:
                self.sessions.mark_idle(lease)
                async with self.sessions.locks[cid]:
                    if self.sessions.live.get(cid) is lease and not lease.driver.healthy:
                        await self.sessions.stop_locked(
                            cid, "unhealthy", keep_deadline=self.sessions.protected(cid)
                        )
                if self.sessions.due(cid):
                    await self.sessions.expire(cid, self.sessions.epoch[cid])

    def fail(self, r, error, status):
        cid = r["conversation_id"]
        current = self.db.run(r["id"])["status"]
        if current in ("cancelled", "completed", "failed", "paused", "interrupted"):
            return
        if lease := self.sessions.live.get(cid):
            lease.driver.healthy = False
        with self.db.tx():
            r["uncertain"] = bool(r.get("dispatch_id")) and status in ("interrupted", "paused")
            if r.get("dispatch_id"):
                if evidence := self.evidence(r):
                    evidence.settle(interrupted=True)
                c = self.db.conv(cid)
                c.pop("native", None)
                self.db.save(c, False)
            r["error"] = {"status": error.status, "code": error.code, "message": error.message}
            if error.capacity:
                r["error"]["capacity"] = error.capacity
            self.transition(r, status)

    @observe_commands
    async def consume(self, c, r, lease, started, evidence, progress=None):
        cid = c["id"]
        rid = r["id"]
        text = ""
        activity = Activity(self.cfg, self.db, r, evidence)

        image = None
        pending = None
        tool = None
        verified = False
        async for event in lease.driver.turn(c, r):
            who = self.auth.current(r["kid"])
            kind = event["type"]
            if evidence:
                revalidate(self.router, who, r)
            if kind in ("search_turn", "search", "citation"):
                require(evidence, 502, "unexpected_search", "Search outside authorized turn.")
                if kind == "search_turn":
                    evidence.bind(event["native"])
                elif kind == "search":
                    if evidence.observe(event) and progress:
                        progress.advance()
                    activity.search()
                elif len(evidence.citations) < 100:
                    evidence.citations.append(event)
                continue
            if kind == "text" and r["mode"] != "image":
                if progress and event["text"].strip():
                    progress.advance()
                text += event["text"]
                require(len(text) <= 4_000_000, 502, "oversize", "Adapter output too long.")
            elif kind == "activity" and r["mode"] != "image":
                if activity.observe(event) and progress:
                    progress.advance()
            elif kind == "summary_done" and activity.standard:
                if event["item_id"] in activity.items:
                    self.db.event(
                        cid,
                        rid,
                        "activity.summary_done",
                        dict(output_id=r["output_id"], item_id=event["item_id"]),
                    )
            elif kind == "image":
                require(r["mode"] == "image", 502, "unexpected_image", "Unexpected image in a text run.")
                require(image is None, 502, "image_ambiguous", "More than one image returned for this run.")
                image = validate_image(
                    event["data"], r["size"], self.cfg.limits, self.router.registry.simulation
                )
            elif kind == "artifact":
                require(r["mode"] in ("goal", "normal"), 403, "read_only", "Files are read only.")
                row = self.files.write(
                    c["owner"],
                    "artifacts/" + rid + "/" + event["name"],
                    event["bytes"],
                    cid,
                    "assistants_output",
                )
                r["artifacts"].append(row["id"])
                self.db.event(cid, rid, "artifact.created", {"file_id": row["id"]})
            elif kind == "plan_revision":
                check_content(event)
                await self.revisions.wait(r, lease, event, started)
            elif kind in ("question", "permission", "client_tool"):
                self.steering.close(rid, "interaction_pending")
                require(
                    r["mode"] != "image", 502, "unexpected_interaction", "Image task cannot request access."
                )
                check_content(event)
                pending = event
                break
            elif kind in ("proposal", "proposal_error") and r["mode"] == "plan":
                r["proposal"] = event["value"]
                if kind == "proposal_error" or "plan_validation" in r:
                    r["plan_validation"] = event.get("validation", {"status": "corrected"})
                    self.db.event(cid, rid, "plan.validation", r["plan_validation"])
                self.db.put_run(r)
            elif kind in ("progress", "task", "tool"):
                if kind == "progress" and "index" in event:
                    index = event["index"]
                    require(
                        type(index) is int
                        and 1 <= index <= len(r.get("tasks", []))
                        and event.get("status") in ("working", "done", "blocked")
                    )
                    r["tasks"][index - 1]["status"] = event["status"]
                check_content(event)
                if kind == "tool":
                    if activity.enhanced and event.get("kind") == "verification":
                        activity.observe(
                            dict(source="tool", text="Running an approved verification check.")
                        )
                    r["tool_calls"] = r.get("tool_calls", 0) + 1
                    require(
                        r["tool_calls"] <= self.cfg.limits.max_tool_calls,
                        409,
                        "tool_limit",
                        "Tool budget exceeded.",
                    )
                if kind == "task":
                    require(
                        len(r["steps"]) < self.cfg.limits.max_steps,
                        409,
                        "step_limit",
                        "Goal step budget exceeded.",
                    )
                    r["steps"].append(event)
                    verified = event.get("status") == "verified"
                if progress and kind == "tool":
                    progress.advance()
                self.db.event(cid, rid, kind + ".updated", event)
                self.db.put_run(r)
        self.steering.close(rid, "turn_ended")
        if evidence and not r.get("response_schema"):
            text = safe_answer(text)
            if not pending and any(
                row[0] == "failed"
                for row in self.db.sql(
                    "SELECT status FROM search_actions WHERE turn_id=?", r["search_turn"]
                )
            ):
                text += "\n\nWeb research failed. Current information could not be verified."
        r["elapsed"] += self.db.clock.mono() - started
        self.auth.current(r["kid"])
        if not self.router.registry.simulation:
            reconcile(self.db, cid, rid if r["mode"] in ("normal", "goal") else None)
        c = self.db.conv(cid)
        if lease.driver.native_id:
            c["native"] = {"id": lease.driver.native_id, "signature": lease.signature}
            if c.get("recovery") == "resume_pending":
                c["recovery"] = "native_resumed"
        with self.db.tx():
            if r["mode"] == "image":
                require(image, 502, "missing_image", "No completed image result.")
                data, meta = image
                row = self.files.write(
                    c["owner"], f"artifacts/{rid}/image-1.png", data, cid, "assistants_output"
                )
                r["artifacts"].append(row["id"])
                r["image_metadata"] = meta
                self.db.event(cid, rid, "artifact.created", {"file_id": row["id"]})
            if pending:
                kind = pending.pop("type")
                r["native_request"] = pending.pop("native_request", None)
                iid = uid("call" if kind == "client_tool" else kind)
                interaction = dict(
                    id=iid,
                    conversation_id=cid,
                    run_id=rid,
                    kind=kind,
                    status="pending",
                    blocking=True,
                    revision=1,
                    **pending,
                )
                if kind == "permission":
                    interaction["policy"] = policy_digest(self.auth.current(r["kid"]), self.cfg)
                    interaction["operation_digest"] = digest(
                        [
                            c["owner"],
                            rid,
                            pending["operation"],
                            c["workspace_version"],
                            interaction["policy"],
                        ]
                    )
                    interaction["decisions"] = [
                        "allow_once",
                        "allow_run",
                        "allow_conversation",
                        "deny",
                        "cancel",
                    ]
                    text += "\nPermission required. Review " + iid + " in the Harness client."
                elif kind == "question":
                    text += "\n" + "\n".join(q["text"] for q in pending["questions"])
                else:
                    if r.get("interaction_mode") == "stateless":
                        r["tool_result_due"] = self.db.clock.now() + self.cfg.session_idle_timeout_seconds
                    require(
                        any(x["function"]["name"] == pending["name"] for x in r["tools"]),
                        502,
                        "invalid_tool",
                        "Unrecognized client tool.",
                    )
                    from jsonschema import Draft202012Validator

                    schema = next(
                        x["function"]["parameters"]
                        for x in r["tools"]
                        if x["function"]["name"] == pending["name"]
                    )
                    require(
                        Draft202012Validator(schema).is_valid(pending["arguments"]),
                        502,
                        "invalid_tool",
                        "Invalid client tool arguments.",
                    )
                    tool = dict(
                        id=iid,
                        type="function",
                        function=dict(name=pending["name"], arguments=encode(pending["arguments"])),
                    )
                interaction["workspace_version"] = c["workspace_version"]
                r["interaction_id"] = iid
                self.db.put_interaction(interaction)
                self.db.event(cid, rid, kind + ".created", {"interaction_id": iid, "blocking": True})
                self.transition(r, "awaiting_permission" if kind == "permission" else "awaiting_input")
            elif r["mode"] == "plan":
                require(text.strip(), 502, "empty_plan", "Plan was empty.")
                plan = make_plan(c, r, text, self.cfg.goal_checks)
                if r.get("proposal"):
                    text += "\n\nProposed tasks and acceptance criteria\n" + encode(
                        {"tasks": plan["tasks"], "criteria": plan["criteria"]}
                    )
                if plan.get("draft"):
                    r["plan_validation"]["status"] = "draft"
                    text += (
                        "\n\nRead-only draft. Request changes before approval. "
                        + r["plan_validation"]["reason"]
                    )
                elif plan["checks"]:
                    text += "\n\nVerification commands included in this approval (argv)\n" + encode(
                        plan["checks"]
                    )
                elif not self.router.registry.simulation:
                    text += "\n\nNo independent checks are available. A goal will pause until the plan includes checks."
                c["plans"].append(plan)
                if not plan.get("draft"):
                    text += f"\n\nTo authorize implementation, submit /goal {plan['id']}@{plan['revision']}"
            if not pending and r["mode"] == "goal" and not verified:
                r["blocker"] = (
                    "Verification did not pass. Review the recorded attempts."
                    if r.get("steps")
                    else "Goal requires independent verification."
                )
                text += "\n\nPaused. " + r["blocker"]
            require(
                text.strip() or tool or r["mode"] == "image",
                502,
                "empty_output",
                "Adapter produced no visible result.",
            )
            if r.get("max_tokens"):
                budget = r["max_tokens"]
                if tool:
                    call = tool["function"]["name"] + tool["function"]["arguments"]
                    _, overflow = limit_text(call, budget, r["tokenizer"])
                    require(
                        not overflow,
                        422,
                        "tool_output_limit",
                        "The output limit cannot contain a complete tool call.",
                    )
                    budget -= (
                        len(tokenizer(r["tokenizer"]).encode_ordinary(call))
                        if r["tokenizer"] != "fixture"
                        else len(call.split())
                    )
                text, truncated = limit_text(text, budget, r["tokenizer"]) if budget else ("", bool(text))
                if truncated:
                    r["finish_reason"] = "length"
            if r.get("response_schema") is not None and not pending and not r.get("finish_reason"):
                validate_result(r["response_schema"], text)
            annotations = evidence.finish(text, pending) if evidence else []
            if r["mode"] == "plan" and not pending:
                plan["search_sources"] = r.get("search_sources", [])
                plan["digest"] = plan_digest(plan)
                self.db.event(cid, rid, "plan.created", plan)
            if text:
                check_content(text)
                if not evidence and not activity.enhanced:
                    activity.publish(("\n" if activity.parts else "") + text, answer_echo=True)
                self.db.event(cid, rid, "text.delta", {"text": text, "output_id": r["output_id"]})
                append(c, "assistant", text)
            if r.get("artifacts"):
                c["workspace_version"] += 1
            self.db.save(c)
            if not pending:
                if r["mode"] == "goal" and not verified:
                    self.transition(r, "paused")
                else:
                    if verified:
                        for task in r.get("tasks", []):
                            task["status"] = "verified"
                    self.transition(r, "completed")
            self.db.sql("UPDATE dispatch SET state='settled' WHERE id=?", r["dispatch_id"])
            result = (
                output(
                    r,
                    text,
                    tool,
                    "".join(activity.parts),
                    activity.output_items(),
                    annotations,
                )
                if r["mode"] != "image"
                else dict(file_id=r["artifacts"][0], created=int(self.db.clock.now()))
            )
            self.db.sql("INSERT INTO outputs VALUES(?,?,?,?)", r["output_id"], cid, rid, encode(result))
            self.db.event(cid, rid, "exchange.completed", {"output_id": r["output_id"]})
        self.db.checkpoint(cid)

    def check_tool_deadline(self, run):
        if "tool_result_due" in run:
            require(
                self.db.clock.now() < run["tool_result_due"],
                409,
                "tool_result_expired",
                "The tool result deadline has passed. Start a new request.",
            )

    def cancel_interaction(self, r, interaction):
        if evidence := self.evidence(r):
            evidence.settle(interrupted=True)
        interaction["status"] = "cancelled"
        self.db.put_interaction(interaction)
        if lease := self.sessions.live.get(r["conversation_id"]):
            lease.driver.healthy = False

    async def expire_tool_waits(self):
        # The call outlives its worker. Recheck the current call after any
        # worker shutdown that yielded to a continuation or a manual cancel.
        due = self.db.sql(
            """SELECT cid,id FROM runs WHERE status='awaiting_input'
               AND json_extract(data,'$.tool_result_due')<=?""",
            self.db.clock.now(),
        ).fetchall()
        for cid, rid in due:
            lock = self.sessions.locks[cid]
            if lock.locked():
                continue
            async with lock:
                with self.db.tx():
                    run = next((r for r in self.db.pending(cid) if r["id"] == rid), None)
                    if (
                        not run
                        or run["status"] != "awaiting_input"
                        or run.get("interaction_mode") != "stateless"
                        or "tool_result_due" not in run
                        or run["tool_result_due"] > self.db.clock.now()
                    ):
                        continue
                    c = self.db.conv(cid)
                    call = self.db.interaction(run["interaction_id"], c["owner"])
                    if (
                        call["kind"] != "client_tool"
                        or call["status"] != "pending"
                        or call["run_id"] != rid
                    ):
                        continue
                    self.cancel_interaction(run, call)
                    c.pop("native", None)
                    self.db.save(c, False)
                    self.transition(run, "cancelled", reason="tool_result_expired")
                if lease := self.sessions.live.get(cid):
                    try:
                        await self.sessions.stop_locked(cid, "tool_result_expired")
                    except Exception:
                        # A failed close stays charged and can be retried with Stop.
                        # Keep maintenance running for the other conversations.
                        if not lease.cleanup_failed:
                            raise
            self.kick(cid)

    def reply(self, who, iid, data, version, key, *, disable_search=False):
        who.need("runs:execute")
        i = self.db.interaction(iid, who.owner)
        self.db.conversation_for(who, i["conversation_id"])
        kind = i["kind"]
        require(kind in ("question", "permission", "client_tool"), 409, "stale_interaction")
        who.need(
            "permissions:decide"
            if kind == "permission"
            else "interactions:answer"
            if kind == "question"
            else "runs:execute"
        )

        def submit():
            r = self.db.run(i["run_id"], who.owner)
            c = self.db.conv(i["conversation_id"], who.owner)
            self.router.revalidate(who, r)
            revalidate(self.router, who, r)
            self.db.verify_checkpoint(c["id"])
            self.check_tool_deadline(r)
            require(
                i["status"] == "pending"
                and r.get("interaction_id") == iid
                and r["status"] in ("awaiting_input", "awaiting_permission")
                and version in (None, i["revision"])
                and i["workspace_version"] == c["workspace_version"],
                409,
                "stale_interaction",
                "Interaction is no longer current.",
            )
            check_content(data)
            for field in ("decision", "answer", "tool_result", "continuation", "authorized_operation"):
                r.pop(field, None)
            if kind == "permission":
                decision = data.get("decision")
                require(
                    decision in i["decisions"] and data.get("operation_digest") == i["operation_digest"],
                    409,
                    "operation_changed",
                    "Check the operation digest.",
                )
                if decision.startswith("allow"):
                    require(
                        i.get("policy") == policy_digest(who, self.cfg),
                        409,
                        "policy_changed",
                        "Reconfirm under the current policy.",
                    )
                r["decision"] = decision
                if decision.startswith("allow") and i["operation"]["type"] == "read_reference":
                    require(
                        describe(self.cfg, i["operation"]["target"]) == i["operation"],
                        409,
                        "operation_changed",
                        "Reference changed. Reconfirm the operation.",
                    )
                    r["authorized_operation"] = i["operation"]
                    r["permission_policy"] = i["policy"]
                if decision in ("allow_run", "allow_conversation"):
                    c["grants"].append(
                        dict(
                            kid=who.kid,
                            policy=i["policy"],
                            decision=decision,
                            operation=i["operation"],
                            run_id=r["id"],
                            digest=i["operation_digest"],
                            workspace_version=c["workspace_version"],
                        )
                    )
            elif kind == "client_tool":
                require(isinstance(data.get("result"), str))
                r["tool_result"] = data["result"]
                if data.get("finish_tools"):
                    r["tools"] = []
                    if disable_search and r.get("search_policy", {}).get("execution"):
                        self.evidence(r).settle()
                        policy = EffectiveSearchPolicy("disabled", "opt_out", requested_mode="disabled")
                        r["search_policy"] = asdict(policy)
                        r["web_search"] = dict(policy.public(), status="disabled", retrieval="disabled")
                        r.pop("search_turn", None)
            else:
                answers = data.get("answers")
                require(
                    isinstance(answers, dict) and set(answers) == {q["id"] for q in i["questions"]},
                    param="answers",
                )
                for q in i["questions"]:
                    value = answers[q["id"]]
                    values = value if q["type"] == "multiple_select" else [value]
                    require(
                        isinstance(values, list)
                        and values
                        and all(isinstance(v, str) and v.strip() for v in values)
                        and len(set(values)) == len(values)
                    )
                    if q.get("options") and not q.get("allow_free_text"):
                        require(set(values) <= {v["id"] for v in q["options"]}, param="answers")
                r["answer"] = answers
                append(c, "user", encode(data))
            r["pending_context"] = {
                k: i[k] for k in ("kind", "operation", "name", "arguments", "questions") if k in i
            }
            i.update(status="resolved", response=data, revision=i["revision"] + 1)
            self.db.put_interaction(i)
            self.db.event(c["id"], r["id"], kind + ".resolved", {"interaction_id": iid})
            r.pop("interaction_id")
            r.pop("tool_result_due", None)
            r["kid"] = who.kid
            if r.get("decision") == "cancel":
                if lease := self.sessions.live.get(c["id"]):
                    lease.driver.healthy = False
                c.pop("native", None)
                self.db.save(c)
                self.transition(r, "cancelled")
                return dict(cid=c["id"], rid=r["id"], cancelled=True)
            return self.enqueue(c, r)

        with self.db.tx():
            ticket, duplicate = self.db.dedup(who.ledger_owner, key, ["answer", iid, data, version], submit)
        if not duplicate:
            self.kick(ticket["cid"])
        return ticket

    async def control(self, who, rid, action, reviewed=False, workspace_digest=None):
        who.need("runs:control")
        r = self.db.run(rid, who.owner)
        cid = r["conversation_id"]
        require(r["model"] in who.policy.allowed_routes, 403, "forbidden", "Route unavailable.")
        require(action in ("cancel", "pause", "resume"))
        if action == "resume":
            who.need("runs:execute")
            require(
                r["status"] in ("interrupted", "paused"), 409, "state_conflict", "Run cannot be resumed."
            )
            require(
                not r.get("uncertain") or reviewed,
                409,
                "outcome_uncertain",
                "Reconcile side effects before explicit resume.",
            )
            self.router.revalidate(who, r)
            revalidate(self.router, who, r)
            self.db.verify_checkpoint(cid)
            require(
                not r.get("uncertain") or r["mode"] != "image",
                409,
                "uncertain_image",
                "Check the original image task before authorizing a new generation.",
            )
            require(
                not self.sessions.locks[cid].locked(),
                409,
                "session_busy",
                "Wait for the session transition.",
            )
            review = inspect_recovery(self.db, r)
            if workspace_digest is not None:
                require(
                    workspace_digest == review["workspace_digest"],
                    409,
                    "workspace_changed",
                    "Workspace changed since review. Review again.",
                )
            if review["changes"]:
                who.need("files:read", "files:write")
                require(
                    reviewed
                    and workspace_digest == review["workspace_digest"]
                    and r["mode"] in ("normal", "goal"),
                    409,
                    "workspace_changed",
                    "Review the latest workspace changes and supply workspace_digest.",
                )
                reconcile(self.db, cid, rid, workspace_digest)
                self.db.audit(who.kid, "workspace.reconciled", rid)
            r["kid"] = who.kid
            if r.get("admitted"):
                for field in ("answer", "decision", "tool_result", "authorized_operation"):
                    r.pop(field, None)
                r["continuation"] = True
            r["uncertain"] = False
            with self.db.tx():
                self.enqueue(self.db.conv(cid), r)
        else:
            status = "paused" if action == "pause" else "cancelled"
            if r["status"] == status:
                return public_run(r)
            require(
                r["status"] not in ("cancelled", "failed", "completed")
                and (action == "cancel" or r["status"] in ("running", "queued")),
                409,
                "state_conflict",
                "Run cannot transition.",
            )
            if r["status"] == "running" or (
                cid in self.revisions.live and self.revisions.live[cid][0]["id"] == rid
            ):
                self.steering.close(rid, status)
                self.controls[rid] = status
                task = self.tasks[cid]
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            else:
                with self.db.tx():
                    if r.get("interaction_id"):
                        self.cancel_interaction(r, self.db.interaction(r["interaction_id"], who.owner))
                        r.pop("tool_result_due", None)
                    self.transition(r, status)
                if status == "cancelled":
                    await self.sessions.finish_visual(cid, rid)
        self.kick(cid)
        return public_run(self.db.run(rid))

    async def shutdown(self):
        self.shutting_down = True
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*self.steering.tasks, return_exceptions=True)
        await self.sessions.shutdown()
