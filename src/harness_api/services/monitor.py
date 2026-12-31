"""Read-only projections of supervisor state and same-user terminal observations."""

import os
from collections import Counter
from pathlib import Path

from ..common import digest, utc

DAY = 86400
STATES = {
    "session.starting": "starting",
    "session.restoring": "starting",
    "session.ready": "idle",
    "session.stopping": "stopping",
    "session.stopped": "stopped",
    "run.queued": "queued",
    "run.running": "working",
    "run.awaiting_permission": "waiting",
    "run.awaiting_input": "waiting",
    "run.paused": "paused",
    "run.interrupted": "paused",
    "run.completed": "idle",
    "run.failed": "failed",
    "run.cancelled": "idle",
}
ORDER = (
    "working",
    "waiting",
    "paused",
    "starting",
    "idle",
    "stopping",
    "queued",
    "failed",
    "external",
    "stopped",
)


def process_table(proc=Path("/proc")):
    """Only inspect stat and executable links. Never read argv, environment, or PTY data."""
    boot = next(
        int(line.split()[1])
        for line in (proc / "stat").read_text().splitlines()
        if line.startswith("btime ")
    )
    ticks = os.sysconf("SC_CLK_TCK")
    user = os.getuid()
    parents, candidates = {}, {}
    for path in proc.iterdir():
        if not path.name.isdecimal():
            continue
        try:
            pid = int(path.name)
            fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
            parents[pid] = int(fields[1])
            if fields[0] == "Z" or int(fields[4]) == 0 or path.stat().st_uid != user:
                continue
            if (path / "exe").readlink().name != "codex":
                continue
            start = int(fields[19])
            candidates[pid] = (digest([boot, pid, start])[:16], boot + start / ticks)
        except (OSError, IndexError, UnicodeError, ValueError):
            continue
    result = {}
    for pid, (key, started) in candidates.items():
        parent = parents.get(pid)
        seen = set()
        while parent and parent not in seen:
            if parent == os.getpid() or parent in candidates:
                break
            seen.add(parent)
            parent = parents.get(parent)
        else:
            result["external_" + key] = started
    return result


def actions(who, item, run, enabled):
    scopes = who.policy.scopes
    if item.get("cleanup_failed"):
        return ["stop"] if "sessions:control" in scopes else []
    allowed = []
    if item["external"] or item["state"] in ("starting", "stopping"):
        return []
    if "sessions:control" in scopes and item["state"] != "busy" and not item["queued"]:
        if item["session_id"]:
            allowed.append("stop")
        if enabled and "runs:execute" in scopes and item["recovery_outcome"] != "blocked":
            allowed.append("restart" if item["session_id"] else "start")
    if run and "runs:control" in scopes:
        if run["status"] in ("running", "queued"):
            allowed.append("pause")
        if (
            run["status"] in ("paused", "interrupted")
            and enabled
            and {"runs:execute", "files:read"} <= scopes
            and not (run.get("uncertain") and run["mode"] == "image")
        ):
            allowed.append("resume")
        allowed.append("cancel")
    return allowed


def bars(events, now):
    """One column per minute, including the current partial minute."""
    result = []
    i, state = 0, "none"
    for column in range(30):
        end = now - (29 - column) * 60
        while i < len(events) and events[i][0] <= end:
            state = events[i][1]
            i += 1
        result.append(state)
    return result


class Monitor:
    def __init__(self, svc):
        self.svc = svc
        self.db = svc.db
        self.external_available = False
        self.scan = process_table

    def observe(self):
        if self.svc.cfg.execution_profile != "wsl2" or not any(
            "dashboard:host" in p.scopes for p in self.svc.cfg.key_policies.values()
        ):
            return
        try:
            seen = self.scan()
        except (OSError, ValueError, StopIteration):
            self.external_available = False
            return
        self.external_available = True
        now = self.db.clock.now()
        with self.db.tx():
            for row in self.db.sql("SELECT id FROM standalone WHERE stopped IS NULL").fetchall():
                if row[0] not in seen:
                    self.db.sql("UPDATE standalone SET stopped=? WHERE id=?", now, row[0])
            for key, ts in seen.items():
                self.db.sql(
                    "INSERT INTO standalone VALUES(?,?,NULL) ON CONFLICT(id) DO UPDATE SET stopped=NULL WHERE stopped IS NOT NULL",
                    key,
                    ts,
                )
            self.db.sql("DELETE FROM standalone WHERE stopped<?", now - DAY)

    def snapshot(self, who, page, limit, history=False):
        who.need("dashboard:read", "conversations:read")
        now = self.db.clock.now()
        rows, log = [], []
        host = "dashboard:host" in who.policy.scopes
        sessions = self.svc.sessions
        capacity = None
        memory = {}
        if host and not history:
            capacity = sessions.capacity()
            memory = {cid: lease.memory_bytes() for cid, lease in sessions.live.items()}
            measured = [value for value in memory.values() if value is not None]
            capacity.update(
                executing=sum(lease.state == "busy" for lease in sessions.live.values()),
                concurrent_limit=self.svc.cfg.limits.concurrent,
                memory_bytes=sum(measured) if measured or not memory else None,
                memory_sample_count=len(measured),
            )

        def record(cid, ts, kind, reason=None):
            if ts >= now - DAY:
                log.append(dict(id=cid, at=utc(ts), event=kind, reason=reason))

        # Filter in SQLite so an old installation does not load archived message bodies.
        ids = self.db.sql(
            """SELECT c.id FROM conversations c WHERE c.owner=? AND
          (EXISTS (SELECT 1 FROM events e WHERE e.cid=c.id AND e.ts>=? AND
           (e.kind LIKE 'session.%' OR e.kind LIKE 'run.%'))
           OR EXISTS (SELECT 1 FROM runs r WHERE r.cid=c.id AND r.status NOT IN ('completed','failed','cancelled')))""",
            who.owner,
            now - DAY,
        ).fetchall()
        cids = {x[0] for x in ids}
        for cid in self.svc.sessions.live:
            if self.db.sql("SELECT 1 FROM conversations WHERE id=? AND owner=?", cid, who.owner).fetchone():
                cids.add(cid)
        for cid in sorted(cids):
            c = self.db.conv(cid, who.owner)
            model = c["model"] or self.svc.cfg.defaults["chat"]
            if model not in who.policy.allowed_routes:
                continue
            item = self.svc.sessions.snapshot(c)
            lease = sessions.live.get(cid)
            item["memory_bytes"] = memory.get(cid) if host else lease.memory_bytes() if lease else None
            item["reclaimable"] = bool(
                lease
                and c["recovery"] != "blocked"
                and not sessions.locks[cid].locked()
                and sessions.reclaimable(cid, lease)
            )
            pending = self.db.pending(cid)
            run = pending[0] if pending else None
            status = item["run_status"]
            if status in ("awaiting_input", "awaiting_permission") and run.get("interaction_id"):
                interaction = self.db.interaction(run["interaction_id"], who.owner)
                item["waiting_for"] = {
                    "client_tool": "tool",
                    "question": "answer",
                    "permission": "approval",
                    "plan_revision": "approval",
                }.get(interaction["kind"])
                item["wait_expires_at"] = utc(
                    run.get("tool_result_due") or interaction.get("review_expires_at")
                )
            state = item["state"]
            display = {"busy": "working", "restoring": "starting"}.get(state, state)
            if state not in ("starting", "restoring", "stopping"):
                display = {
                    "paused": "paused",
                    "interrupted": "paused",
                    "awaiting_input": "waiting",
                    "awaiting_permission": "waiting",
                    "queued": "queued",
                    "running": "working",
                }.get(status, display)
            points = []
            started = c.get("session_started")
            stopped = c.get("session_stopped") if not item["session_id"] else None
            last = 0
            work = None
            terminal = "idle" if started and started < now - DAY else "stopped"
            for ev in self.db.sql(
                """SELECT ts,kind,json_extract(data,'$.reason') FROM events
               WHERE cid=? AND ts>=? AND (kind LIKE 'session.%' OR kind LIKE 'run.%') ORDER BY seq""",
                cid,
                now - DAY,
            ):
                ts, kind, reason = ev
                if kind not in STATES:
                    if kind in ("session.cleanup_failed", "session.capacity_refused"):
                        record(cid, ts, kind, reason)
                    continue
                last = ts
                if kind == "session.starting":
                    started = ts
                    stopped = None
                elif kind == "session.stopped":
                    stopped = ts
                if kind.startswith("session."):
                    terminal = STATES[kind]
                elif kind in ("run.completed", "run.cancelled"):
                    work = None
                elif kind != "run.queued" or work != "working":
                    work = STATES[kind]
                points.append((ts, work or terminal))
                record(cid, ts, kind, reason)
            if (
                state == "stopped"
                and not run
                and item["last_shutdown_reason"] in ("unhealthy", "startup_failed")
            ):
                display = "failed"
            if not points and started:
                points.append((started, display))
            if stopped and stopped < now - DAY and not run:
                continue
            if state == "stopped" and not stopped and not run and not last:
                continue
            points.append((now, display))
            item.update(
                id=cid,
                model=model,
                external=False,
                status=display,
                run_id=run and run["id"],
                mode=run and run["mode"],
                search_mode=run and run.get("web_search", {}).get("mode"),
                search_status=run and run.get("web_search", {}).get("status"),
                queued=sum(x["status"] == "queued" for x in pending),
                started_at=utc(started),
                stopped_at=utc(stopped),
                updated_at=utc(last or started or now),
                elapsed_seconds=max(0, int((stopped or now) - started)) if started else None,
                timeline=bars(points, now),
            )
            item["actions"] = actions(who, item, run, self.svc.router.registry.available(model))
            rows.append(item)
        if host and self.external_available:
            for key, started, stopped in self.db.sql(
                "SELECT * FROM standalone WHERE stopped IS NULL OR stopped>=?", now - DAY
            ):
                points = [(started, "external")]
                record(key, started, "terminal.started")
                if stopped:
                    record(key, stopped, "terminal.stopped")
                    points.append((stopped, "stopped"))
                rows.append(
                    dict(
                        id=key,
                        external=True,
                        status="stopped" if stopped else "external",
                        state="stopped" if stopped else "running",
                        model="codex",
                        run_status=None,
                        started_at=utc(started),
                        stopped_at=utc(stopped),
                        updated_at=utc(stopped or started),
                        elapsed_seconds=max(0, int((stopped or now) - started)),
                        idle_remaining_seconds=None,
                        actions=[],
                        timeline=bars(points, now),
                    )
                )
        log.sort(key=lambda x: x["at"], reverse=True)
        offset = (page - 1) * limit
        if history:
            return dict(as_of=utc(now), total=len(log), data=log[offset : offset + limit])
        rows.sort(key=lambda x: x["updated_at"], reverse=True)
        rows.sort(key=lambda x: ORDER.index(x["status"]))
        counts = Counter(x["status"] for x in rows)
        totals = {name: counts[name] for name in ORDER}
        totals["running"] = sum(bool(x.get("session_id")) for x in rows)
        return dict(
            as_of=utc(now),
            profile=self.svc.cfg.execution_profile,
            simulation=self.svc.router.registry.simulation,
            host_monitoring=self.external_available if host else None,
            counts=totals,
            capacity=capacity,
            total=len(rows),
            page=page,
            limit=limit,
            data=rows[offset : offset + limit],
            recent=log[:5],
        )
