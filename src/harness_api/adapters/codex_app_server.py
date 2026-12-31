"""Qualified App Server transport using the same managed tools as the terminal."""

import asyncio
import hashlib
from uuid import UUID

from ..common import Fault, require
from ..search.evidence import native_results
from .cli import CodexCLI
from .diagnostics import rejection, search_turn_failure
from .public_reasoning import DELTA, PART, PublicReasoning
from .rpc import Rpc
from .steering import ActiveTurn, SteeringCapabilities, SteeringResult
from .tools import client_functions, managed_tools


def prompt_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


class CodexAppServer(CodexCLI):
    transport = "codex-app-server"
    observer = None
    on_generation = None
    rpc = None
    current = None
    scope_pending = False
    public = None

    @staticmethod
    def capabilities(route):
        return CodexCLI.capabilities(route) | {"steering"}

    @staticmethod
    def steering_capabilities():
        return SteeringCapabilities()

    def active_turn(self):
        return self.current

    def finish_window(self, reason):
        if self.observer and self.current:
            self.observer.closed(reason)
        self.current = None

    def fail_reader(self, error):
        if self.public:
            self.public.discard()
        self.alive = False
        self.finish_window("connection_lost")
        self.ready.set()
        # Force a blocked exchange to wake even when the notification queue overflowed.
        while not self.events.empty():
            self.events.get_nowait()
        self.events.put_nowait(error)

    async def start(self, c, r):
        self.stage("codex_start_timeout", "Starting the isolated Codex App Server")
        h = self.cfg.harnesses["codex"]
        self.ready = asyncio.Event()
        self.hook_session = None
        self.expected_session = None
        self.steers = {}
        self.initial = None
        self.early_activity = []
        self.started = None
        self.confirmed_turn = None
        self.stop = None
        self.completed = None
        self.mode = r["mode"]
        self.search_probe = bool(r.get("search_probe"))
        self.effort = r["effective"]["reasoning_effort"]
        self.managed = managed_tools(self.cfg, r, self.features)
        self.clients = client_functions(self.cfg, r, self.features)
        self.allowed = self.managed.keys() | self.clients.keys()
        tools = [tool.schema(name, self.cfg, r) for name, tool in self.managed.items()]
        tools.extend(self.clients.values())
        argv = [h.executable[self.cfg.execution_profile], "app-server", "--listen", "stdio://"]
        policy = r.get("search_policy", {})
        self.search_mode = r.get("search_mode", "disabled")
        self.keep_query = policy.get("retain_queries", False)
        self.search_evidence = policy.get("evidence") or {}
        await self.channel.launch(
            self.cfg,
            self.workspace,
            "codex",
            r["mode"],
            argv,
            mcp_tools=sorted(self.allowed),
            **({"search_mode": self.search_mode} if self.search_mode != "disabled" else {}),
        )
        await self.channel.send(dict(op="configure", tools=tools))
        require((await self.channel.receive()).get("event") == "configured", 502, "not_ready")
        self.rpc = Rpc(self.channel, self.observe, self.fail_reader)
        self.stage("codex_connection", "Checking App Server login and thread settings")
        await self.rpc.request("initialize", dict(clientInfo=dict(name="harness-api", version="0.4.0")))
        await self.rpc.send({"method": "initialized"})
        self.confirmed("App Server initialized")
        account = await self.rpc.request("account/read", dict(refreshToken=False))
        require(
            (account.get("account") or {}).get("type") == "chatgpt",
            503,
            "codex_login",
            "Dedicated Codex login required.",
        )
        self.confirmed("dedicated login verified")
        if self.search_mode != "disabled" or r.get("search_probe"):
            read = await self.rpc.request("config/read", {"cwd": "/workspace", "includeLayers": False})
            limits = await self.rpc.request("configRequirements/read", None)
            allowed = limits.get("allowed")
            expected = set() if self.search_mode == "disabled" else {self.search_mode}
            require(
                read.get("mode") == self.search_mode
                and isinstance(allowed, list)
                and all(isinstance(item, str) for item in allowed)
                and set(allowed) - {"disabled"} == expected,
                503,
                "search_attestation_failed",
                "Unexpected native search restrictions.",
            )
        options = dict(
            model=r["effective"]["underlying_model"],
            cwd="/workspace",
            sandbox="read-only",
            approvalPolicy="never",
        )
        previous = c.get("native", {}).get("id") if "resume" in self.features else None
        self.fresh = not previous
        response = None
        if previous:
            try:
                response = await self.rpc.request(
                    "thread/resume", dict(options, threadId=previous, excludeTurns=True)
                )
            except Fault as error:
                # A confirmed missing rollout before any submission is recoverable.
                # Timeouts, mismatched identities and ambiguous failures are not.
                if error.code != "missing_rollout" or self.hook_session:
                    raise
                previous = None
                self.fresh = True
        if not previous:
            response = await self.rpc.request("thread/start", options)
        thread = response["thread"]
        require(
            response["cwd"] == "/workspace"
            and response["model"] == options["model"]
            and response["sandbox"]["type"] == "readOnly"
            and not response["sandbox"].get("networkAccess")
            and response["approvalPolicy"] == "never",
            503,
            "isolation_failed",
            "Unexpected Codex execution settings.",
        )
        self.native_id = thread["id"]
        self.expected_session = thread["sessionId"]
        require(
            all(str(UUID(x)) == x for x in (self.native_id, self.expected_session))
            and (not previous or self.native_id == previous)
            and self.hook_session in (None, self.expected_session),
            502,
            "session_mismatch",
        )
        self.confirmed("thread ready")
        return "native_resumed" if previous else "reconstructed" if c["history"] else "started"

    async def close(self):
        if self.public:
            self.public.discard()
        self.finish_window("session_closed")
        if self.rpc:
            await self.rpc.close()
        await super().close()

    def observe(self, ev):
        kind = ev["event"]
        if kind == "relay_error":
            raise Fault(503, "codex_connection", "Codex cannot reach the private provider relay.")
        if self.trace and kind in {
            "SessionStart",
            "UserPromptSubmit",
            "rejected",
            "tool_rejected",
            "secondary_start_blocked",
        }:
            self.trace.observe(ev, self.expected_session, self.turn_id)
        if kind == "rpc":
            self.notification(ev["packet"])
        elif kind == "SessionStart":
            session = ev.get("session_id")
            require(
                session
                and self.expected_session in (None, session)
                and (
                    not self.hook_session or session == self.hook_session and ev.get("source") == "compact"
                ),
                502,
                "session_mismatch",
            )
            self.hook_session = session
        elif kind == "UserPromptSubmit":
            require(
                self.initial
                and ev.get("digest") == self.initial
                and ev.get("session_id") == self.hook_session == self.expected_session
                and ev["turn_id"] not in self.seen,
                502,
                "dispatch_mismatch",
            )
            self.initial = None
            self.confirmed_turn = ev["turn_id"]
            self.seen.add(self.confirmed_turn)
            self.check_start()
        elif kind == "steer_hook":
            record = self.steers.get(ev["id"])
            require(
                record
                and record["target"].turn == ev["turn_id"]
                and ev["session_id"] == self.expected_session
                and ev["digest"] == record["digest"]
                and not record["hook"],
                502,
                "dispatch_mismatch",
            )
            record["hook"] = True
            # A late human input can reopen sampling after a provisional Stop.
            self.stop = None
            self.confirm_delivery(ev["id"])
        elif kind in ("Stop", "Interrupt"):
            require(
                ev["session_id"] == self.expected_session and ev["turn_id"] == self.confirmed_turn,
                502,
                "turn_mismatch",
            )
            if kind == "Interrupt":
                raise Fault(502, "codex_interrupted", "Codex interrupted the turn.")
            self.stop = ev
        elif kind == "tool":
            require(self.confirmed_turn and not self.completed, 502, "turn_mismatch")
            if self.public:
                self.public.barrier()
            self.events.put_nowait(ev)
        elif kind == "rejected":
            raise rejection(ev.get("hook"), ev.get("reason"))
        elif kind not in ("secondary_start_blocked", "tool_rejected"):
            raise Fault(502, "protocol_error", "Unexpected controller event.")

    def check_start(self):
        # Early notifications stay private until correlated. The exchange cannot
        # consume any queued activity until both confirmations and the RPC match.
        if self.early_activity:
            early, self.early_activity = self.early_activity, []
            for packet in early:
                self.notification(packet)
        if self.started and self.confirmed_turn:
            require(self.started == self.confirmed_turn, 502, "turn_mismatch")
            self.ready.set()

    def notification(self, packet):
        method = packet["method"]
        p = packet.get("params")
        if method == "harness/generation":
            if (
                self.on_generation
                and not self.completed
                and self.started
                and self.started == self.confirmed_turn == self.turn_id
                and isinstance(p, dict)
                and p.get("threadId") == self.native_id
                and p.get("turnId") == self.turn_id
            ):
                self.on_generation()
            return
        if method in (DELTA, PART, "item/started", "item/completed"):
            if not isinstance(p, dict):
                return
            item = p.get("item", {})
            if not isinstance(item, dict):
                return
            if method in (DELTA, PART) or item.get("type") in ("reasoning", "agentMessage"):
                turn = self.started or self.confirmed_turn
                if self.public and self.initial and not turn and p.get("threadId") == self.native_id:
                    if len(self.early_activity) < 32 and len(str(packet)) <= 8192:
                        self.early_activity.append(packet)
                    else:
                        self.public.stats["truncated"] = True
                    return
                if (
                    self.public
                    and not self.completed
                    and turn
                    and p.get("turnId") == turn
                    and p.get("threadId") == self.native_id
                ):
                    # The public projection can finish its bounded display budget
                    # while the same confirmed turn still produces summary deltas.
                    if (
                        method == DELTA
                        and self.on_generation
                        and self.turn_id == turn == self.confirmed_turn
                        and self.public.level != "none"
                        and isinstance(p.get("delta"), str)
                        and p["delta"].strip()
                        and isinstance(p.get("itemId"), str)
                        and 0 < len(p["itemId"]) <= 256
                        and p["itemId"] not in self.public.closed
                        and type(p.get("summaryIndex")) is int
                        and 0 <= p["summaryIndex"] < 1024
                    ):
                        self.on_generation()
                    self.public.observe(method, p)
                return
            if item.get("type") not in ("webSearch", "userMessage"):
                return
        if method not in ("turn/started", "turn/completed", "item/started", "item/completed"):
            return
        p = packet["params"]
        require(self.native_id and p["threadId"] == self.native_id, 502, "session_mismatch")
        if method == "turn/started":
            require(not self.started and (self.initial or self.confirmed_turn), 502, "turn_mismatch")
            self.started = p["turn"]["id"]
            self.check_start()
        elif method == "turn/completed":
            turn = p["turn"]
            require(
                self.started and turn["id"] == self.started == self.confirmed_turn and not self.completed,
                502,
                "turn_mismatch",
            )
            self.completed = turn["id"]
            self.finish_window("turn_ended")
            if self.search_probe and (turn.get("status") != "completed" or not self.stop):
                raise Fault(502, "turn_failed", search_turn_failure(turn))
            require(
                turn["status"] == "completed" and self.stop,
                502,
                "turn_failed",
                "Missing confirmed final answer.",
            )
            if self.public:
                self.public.finish()
            self.events.put_nowait(self.stop)
            self.steers.clear()
        else:
            item = p["item"]
            if item["type"] == "webSearch":
                require(
                    self.search_mode != "disabled"
                    and self.started
                    and self.started == p["turnId"] == self.confirmed_turn
                    and not self.completed,
                    502,
                    "unexpected_search",
                    "Search outside the authorized turn.",
                )
                if self.mode == "goal":
                    self.scope_pending = True
                action = item.get("action") or {}
                event = dict(
                    event="web_search",
                    turn_id=p["turnId"],
                    provider_id=item["id"],
                    action=action.get("type", "other"),
                    phase="started" if method == "item/started" else "ended",
                    provider_time=p.get("startedAtMs" if method == "item/started" else "completedAtMs"),
                )
                if self.keep_query and event["action"] == "search":
                    event["queries"] = item.get("queries", [item.get("query")])
                if action.get("url"):
                    event["url"] = action["url"]
                if method == "item/completed":
                    if self.search_probe:
                        # Only these aggregate facts leave the disposable probe.
                        event["array_present"] = isinstance(item.get("results"), list)
                        event["reported_count"] = item.get("result_count")
                    if event["action"] == "search":
                        proof = (
                            dict(structured_results=True, result_titles=True, result_snippets=True)
                            if self.search_probe
                            else self.search_evidence
                        )
                        event.update(native_results(item, proof))
                if self.public:
                    self.public.barrier()
                self.events.put_nowait(event)
                return
            if item["type"] != "userMessage":
                return
            sid = item.get("clientId")
            if sid in self.steers:
                record = self.steers[sid]
                content = item["content"]
                require(
                    p["turnId"] == record["target"].turn
                    and len(content) == 1
                    and content[0]["type"] == "text"
                    and prompt_hash(content[0]["text"]) == record["digest"],
                    502,
                    "dispatch_mismatch",
                )
                record["item"] = True
                self.confirm_delivery(sid)

    def confirm_delivery(self, sid):
        record = self.steers[sid]
        if self.mode == "goal":
            self.scope_pending = True
        if record["hook"] and record["item"]:
            self.observer.evidence(record["target"], sid, "delivered")
            self.steers.pop(sid)

    async def exchange(self, c, r):
        if not self.pending:
            # A persistent worker can serve different turn settings.
            self.effort = r["effective"]["reasoning_effort"]
            level = r["effective"].get("reasoning_summary")
            self.public = (
                PublicReasoning(
                    self.cfg.codex_reasoning, level, self.events, r.setdefault("public_activity", {})
                )
                if level
                else None
            )
        elif self.public:
            self.public.stats = r.setdefault("public_activity", {})
        async for event in super().exchange(c, r):
            yield event

    async def submit(self, line):
        self.stage("codex_hook_timeout", "Confirming Codex turn and submission hook")
        self.ready.clear()
        self.early_activity.clear()
        self.initial = prompt_hash(line)
        self.started = self.confirmed_turn = self.completed = self.stop = None
        params = dict(threadId=self.native_id, input=[dict(type="text", text=line)])
        if self.public:
            params["summary"] = self.public.level
        if self.effort != "provider_default":
            params["effort"] = self.effort
        async with asyncio.timeout(self.cfg.limits.startup):
            result = await self.rpc.request("turn/start", params)
            await self.ready.wait()
        require(
            self.healthy and result["turn"]["id"] == self.confirmed_turn == self.started,
            502,
            "turn_mismatch",
        )
        self.turn_id = self.confirmed_turn
        self.confirmed("UserPromptSubmit")
        self.stage("codex_reply_timeout", "Waiting for the Codex model response")
        self.fresh = False
        self.open_window()

    def open_window(self):
        if self.observer and self.turn_id and not self.completed:
            self.current = ActiveTurn(self.native_id, self.turn_id)
            self.observer.opened(self.current)

    def finish_turn(self, event):
        require(
            self.completed == self.turn_id == event["turn_id"]
            and event["session_id"] == self.expected_session,
            502,
            "turn_mismatch",
        )
        self.turn_id = None

    async def steer(self, instruction, expected_turn):
        if not self.observer or self.current != expected_turn:
            return SteeringResult("rejected", "turn_mismatch")
        sid = instruction.id
        self.steers[sid] = dict(
            target=expected_turn, digest=prompt_hash(instruction.message), hook=False, item=False
        )
        params = dict(
            threadId=expected_turn.thread,
            expectedTurnId=expected_turn.turn,
            clientUserMessageId=sid,
            input=[dict(type="text", text=instruction.message)],
        )

        def on_reply(packet):
            if packet.get("result", {}).get("turnId") == expected_turn.turn:
                self.observer.evidence(expected_turn, sid, "acknowledged")
            elif packet.get("error", {}).get("code") in (-32600, -32601, -32602):
                self.steers.pop(sid, None)
                self.observer.evidence(expected_turn, sid, "rejected")

        try:
            result = await self.rpc.request("turn/steer", params, on_reply)
        except Fault:
            if sid not in self.steers:
                return SteeringResult("rejected", "native_rejected")
            return SteeringResult("uncertain", "rpc_failure")
        if result.get("turnId") != expected_turn.turn:
            return SteeringResult("uncertain", "mismatched_ack")
        return SteeringResult("acknowledged")
