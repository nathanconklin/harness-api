import asyncio
import json
import re

from ..common import Fault, digest, encode, parse, require, uid
from ..security import SENSITIVE, check_content
from .files import Files, validate_image
from .references import describe
from .sessions import Sessions
from .workspace import inspect_recovery, reconcile


def public_run(r):
    return {
        k: v
        for k, v in r.items()
        if k
        not in {
            "kid",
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
        }
    }


def output(r, text, tool=None):
    fields = dict(id=r["output_id"], model=r["model"])
    if r["endpoint"] == "responses":
        items = [
            dict(
                id="msg_" + r["output_id"].split("_", 1)[1],
                type="message",
                role="assistant",
                status="completed",
                content=[dict(type="output_text", text=text, annotations=[])],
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
            status="incomplete" if r["status"] == "paused" else "completed",
            output=items,
            parallel_tool_calls=False,
            tool_choice="auto",
            tools=[dict(type="function", **t["function"]) for t in r.get("tools", [])],
            metadata={},
            error=None,
            incomplete_details=None,
            instructions=None,
            conversation={"id": r["conversation_id"]},
            usage=r.get("usage"),
        )
    message = dict(role="assistant", content=text or None)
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
        self.files = Files(db)
        self.tasks = {}
        self.key_slots = {}
        self.controls = {}
        self.slots = asyncio.Semaphore(self.cfg.limits.concurrent)
        self.shutting_down = False

    def reconcile(self):
        with self.db.tx():
            for row in self.db.sql("SELECT data FROM runs WHERE status IN ('queued','running')").fetchall():
                r = json.loads(row[0])
                r["uncertain"] = r["status"] == "running"
                if r["uncertain"]:
                    c = self.db.conv(r["conversation_id"])
                    c.pop("native", None)
                    c["grants"] = []
                    self.db.save(c, False)
                self.transition(r, "interrupted")
            for row in self.db.sql("SELECT data FROM conversations").fetchall():
                c = json.loads(row[0])
                if c.pop("active_generation", None) is not None:
                    c["shutdown"] = "process_exit"
                if not self.db.workspace(c["id"]).is_dir():
                    c["recovery"] = "blocked"
                self.db.save(c, False)

    def transition(self, r, status):
        r["status"] = status
        self.db.put_run(r)
        self.db.event(r["conversation_id"], r["id"], "run." + status)

    def kick(self, cid):
        if self.shutting_down or cid in self.tasks:
            return
        pending = self.db.pending(cid)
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

    def admit(self, who, body, endpoint, cid, key, header, history, prompt, refs, version):
        who.need("runs:execute", "conversations:write")
        bound = self.db.conv(cid, who.owner) if cid else None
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
        if mode == "plan":
            require(
                not body.get("tools"),
                400,
                "read_only",
                "Client tools are disabled during read-only planning.",
            )
        if mode == "goal":
            require(who.policy.max_goal_seconds > 0, 403, "forbidden", "Goals disabled.")

        def create():
            c = bound
            if c:
                require(c["recovery"] != "blocked", 409, "recovery_blocked", "Check recovery status.")
                require(version in (None, c["rev"]), 409, "revision_conflict", "Reload conversation.")
                pending = self.db.pending(cid)
                require(
                    len(pending) < self.cfg.limits.queue, 429, "queue_full", "Conversation queue is full."
                )
                require(
                    not refs or not pending,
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
                    "SELECT count(*) FROM runs WHERE kid=? AND created>=? AND json_extract(data,'$.mode')='image'",
                    who.kid,
                    int(self.db.clock.now() // 86400) * 86400,
                ).fetchone()[0]
                require(
                    count < who.policy.max_daily_images, 429, "image_budget", "Daily image budget reached."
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
                expected = p["id"] + "@" + str(p["revision"])
                explicit = (prompt.strip().split() or [""])[0] == expected or (
                    body.get("plan_id") == p["id"] and body.get("plan_revision") == p["revision"]
                )
                require(
                    (explicit or p["approved"])
                    and p["workspace_version"] == c["workspace_version"]
                    and not refs
                    and not pending,
                    409,
                    "approval_required",
                    "Approve the current plan revision first.",
                )
                if explicit:
                    who.need("plans:approve")
                    p["approved"] = True
                    p["approved_by"] = who.kid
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
                    self.auth.current(p["approved_by"]).need("plans:approve")
            staged = self.files.prepare(who, refs)
            if not c:
                c = self.db.new(who.owner, settings["model"])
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
                created_at=self.db.clock.now(),
                endpoint=endpoint,
                prompt=prompt,
                mode=mode,
                **settings,
                instructions=body.get("instructions", ""),
                tools=body.get("tools", []),
                size=body.get("size", "auto"),
                max_tokens=body.get("max_tokens"),
                steps=[],
                attempt=0,
                elapsed=0,
                artifacts=[],
            )
            if mode == "goal" and c["plans"]:
                r["plan_id"] = c["plans"][-1]["id"]
                r["plan_revision"] = c["plans"][-1]["revision"]
            if mode == "goal":
                r["criteria"] = c["plans"][-1]["text"] if c["plans"] else prompt
            return self.enqueue(c, r)

        with self.db.tx():
            ticket, duplicate = self.db.dedup(
                who.owner, key, [endpoint, cid, body, header, version], create
            )
        self.db.conv(ticket["cid"], who.owner)
        if not duplicate:
            self.kick(ticket["cid"])
        return ticket

    def enqueue(self, c, r):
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
        self.db.audit(r["kid"], "run.accept", r["id"])
        return dict(cid=c["id"], rid=r["id"], oid=r["output_id"], cursor=r["cursor"], revision=c["rev"])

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
                reconcile(self.db, cid)
                lease = await self.sessions.ensure(cid, r)
                if self.db.run(rid)["status"] != "queued":
                    return
                self.auth.current(r["kid"])
                c = self.db.conv(cid)
                r["granted_operations"] = []
                for grant in c["grants"]:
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
                lease.state = "busy"
                started = self.db.clock.mono()
                budget = getattr(self.cfg.limits, r["mode"])
                if r["mode"] == "goal":
                    budget = min(budget, who.policy.max_goal_seconds)
                require(budget > r["elapsed"], 409, "budget_exhausted", "Execution budget exhausted.")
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
                    self.transition(r, "running")
                async with asyncio.timeout(budget - r["elapsed"]):
                    await self.consume(c, r, lease, started)
        except asyncio.CancelledError:
            control = self.controls.pop(rid, "interrupted")
            if lease:
                lease.driver.healthy = False
            self.fail(r, Fault(409, control, "Execution " + control + "."), control)
        except TimeoutError:
            self.fail(r, Fault(504, "timeout", "Execution exceeded its deadline."), "interrupted")
        except Fault as error:
            self.fail(r, error, "interrupted" if r.get("dispatch_id") and error.status >= 500 else "failed")
        except Exception:
            self.fail(
                r,
                Fault(502, "adapter_error", "Adapter or storage failed. Check recovery state."),
                "interrupted",
            )
        finally:
            if lease:
                lease.state = "idle"
                async with self.sessions.locks[cid]:
                    if self.sessions.live.get(cid) is lease and not lease.driver.healthy:
                        await self.sessions.stop_locked(
                            cid, "unhealthy", keep_deadline=self.sessions.protected(cid)
                        )
                if self.sessions.due(cid):
                    await self.sessions.expire(cid, self.sessions.epoch[cid])

    def fail(self, r, error, status):
        cid = r["conversation_id"]
        if self.db.run(r["id"])["status"] in ("cancelled", "completed", "failed"):
            return
        if lease := self.sessions.live.get(cid):
            lease.driver.healthy = False
        with self.db.tx():
            r["uncertain"] = bool(r.get("dispatch_id")) and status in ("interrupted", "paused")
            if r.get("dispatch_id"):
                c = self.db.conv(cid)
                c.pop("native", None)
                self.db.save(c, False)
            r["error"] = {"status": error.status, "code": error.code, "message": error.message}
            self.transition(r, status)

    async def consume(self, c, r, lease, started):
        cid = c["id"]
        rid = r["id"]
        text = ""
        buffered = ""
        image = None
        pending = None
        tool = None
        verified = False
        async for event in lease.driver.turn(c, r):
            self.auth.current(r["kid"])
            kind = event["type"]
            if kind == "text" and r["mode"] != "image":
                text += event["text"]
                require(len(text) <= 4_000_000, 502, "oversize", "Adapter output too long.")
                # Hold a suffix across packets to screen split credential signatures.
                buffered += event["text"]
                if SENSITIVE.search(buffered):
                    raise Fault(502, "secret_detected", "Sensitive output blocked.")
                if len(buffered) > 128:
                    if not r.get("max_tokens"):
                        self.db.event(
                            cid, rid, "text.delta", {"text": buffered[:-128], "output_id": r["output_id"]}
                        )
                    buffered = buffered[-128:]
            elif kind == "image":
                require(image is None and r["mode"] == "image", 502, "image_count", "Unexpected image.")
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
            elif kind in ("question", "permission", "client_tool"):
                require(
                    r["mode"] != "image", 502, "unexpected_interaction", "Image task cannot request access."
                )
                check_content(event)
                pending = event
                break
            elif kind in ("progress", "task", "tool"):
                check_content(event)
                if kind == "tool":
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
                self.db.event(cid, rid, kind + ".updated", event)
                self.db.put_run(r)
        r["elapsed"] += self.db.clock.mono() - started
        self.auth.current(r["kid"])
        if not self.router.registry.simulation:
            reconcile(self.db, cid, rid if r["mode"] in ("normal", "goal") else None)
        c = self.db.conv(cid)
        if c.get("native") and lease.driver.native_id:
            c["native"]["id"] = lease.driver.native_id
        with self.db.tx():
            if buffered and not r.get("max_tokens"):
                self.db.event(cid, rid, "text.delta", {"text": buffered, "output_id": r["output_id"]})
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
                    interaction["operation_digest"] = digest(
                        [c["owner"], rid, pending["operation"], c["workspace_version"]]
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
                    require(
                        any(x["function"]["name"] == pending["name"] for x in r["tools"]),
                        502,
                        "invalid_tool",
                        "Unrecognized client tool.",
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
                plan = dict(
                    id=c["plans"][-1]["id"] if c["plans"] else uid("plan"),
                    revision=len(c["plans"]) + 1,
                    text=text,
                    digest=digest(text),
                    approved=False,
                    workspace_version=c["workspace_version"],
                )
                c["plans"].append(plan)
                text += f"\n\nTo authorize implementation, submit /goal {plan['id']}@{plan['revision']}"
                self.db.event(cid, rid, "plan.created", plan)
            if not pending and r["mode"] == "goal" and not verified:
                r["blocker"] = "Goal requires independent verification."
                text += "\n\nPaused. " + r["blocker"]
            require(
                text.strip() or tool or r["mode"] == "image",
                502,
                "empty_output",
                "Adapter produced no visible result.",
            )
            if r.get("max_tokens"):
                # Conservative upper bound for byte-level BPE. Never truncate a tool call.
                raw = text.encode()
                if len(raw) > r["max_tokens"]:
                    text = raw[: r["max_tokens"]].decode(errors="ignore")
                    r["finish_reason"] = "length"
                if text:
                    self.db.event(cid, rid, "text.delta", {"text": text, "output_id": r["output_id"]})
            if text:
                append(c, "assistant", text)
            if r.get("artifacts"):
                c["workspace_version"] += 1
            self.db.save(c)
            if not pending:
                if r["mode"] == "goal" and not verified:
                    self.transition(r, "paused")
                else:
                    self.transition(r, "completed")
            self.db.sql("UPDATE dispatch SET state='settled' WHERE id=?", r["dispatch_id"])
            result = (
                output(r, text, tool)
                if r["mode"] != "image"
                else dict(file_id=r["artifacts"][0], created=int(self.db.clock.now()))
            )
            self.db.sql("INSERT INTO outputs VALUES(?,?,?,?)", r["output_id"], cid, rid, encode(result))
            self.db.event(cid, rid, "exchange.completed", {"output_id": r["output_id"]})
        self.db.checkpoint(cid)

    def reply(self, who, iid, data, version, key):
        who.need("runs:execute")
        i = self.db.interaction(iid, who.owner)
        kind = i["kind"]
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
                r["decision"] = decision
                if decision.startswith("allow") and i["operation"]["type"] == "read_reference":
                    require(
                        describe(self.cfg, i["operation"]["target"]) == i["operation"],
                        409,
                        "operation_changed",
                        "Reference changed. Reconfirm the operation.",
                    )
                    r["authorized_operation"] = i["operation"]
                if decision in ("allow_run", "allow_conversation"):
                    c["grants"].append(
                        dict(
                            kid=who.kid,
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
                    )
                    if q.get("options") and not q.get("allow_free_text"):
                        require(set(values) <= {v["id"] for v in q["options"]}, param="answers")
                r["answer"] = answers
                append(c, "user", encode(data))
            i.update(status="resolved", response=data, revision=i["revision"] + 1)
            self.db.put_interaction(i)
            self.db.event(c["id"], r["id"], kind + ".resolved", {"interaction_id": iid})
            r.pop("interaction_id")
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
            ticket, duplicate = self.db.dedup(who.owner, key, ["answer", iid, data, version], submit)
        if not duplicate:
            self.kick(ticket["cid"])
        return ticket

    async def control(self, who, rid, action, reviewed=False, workspace_digest=None):
        who.need("runs:control")
        r = self.db.run(rid, who.owner)
        cid = r["conversation_id"]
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
            if r["status"] == "running":
                self.controls[rid] = status
                task = self.tasks[cid]
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            else:
                if r.get("interaction_id"):
                    i = self.db.interaction(r["interaction_id"], who.owner)
                    i["status"] = "cancelled"
                    self.db.put_interaction(i)
                    if cid in self.sessions.live:
                        self.sessions.live[cid].driver.healthy = False
                self.transition(r, status)
        self.kick(cid)
        return public_run(self.db.run(rid))

    async def shutdown(self):
        self.shutting_down = True
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.sessions.shutdown()
