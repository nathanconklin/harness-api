"""Portable history never conveys credentials, active sessions, grants or execution authority."""

import json

from ..common import digest, fields, require, uid
from .planning import plan_digest, proposal, questions

RUN = {
    "id",
    "created_at",
    "mode",
    "status",
    "objective",
    "criteria",
    "tasks",
    "steps",
    "artifacts",
    "plan_revision",
    "blocker",
    "elapsed",
    "attempt",
    "image_metadata",
}
PLAN = {"revision", "text", "checks", "check_descriptions", "tasks", "criteria", "draft"}
QUESTION = {"kind", "questions", "run_id", "justification", "operation", "name"}
EVENT = {"seq", "ts", "rid", "kind"}
RESEARCH = {"rid", "turn_id", "search_id", "source_id", "seq", "observed", "relation", "url", "rank"}
INTERVENTION = {
    "id",
    "rid",
    "status",
    "message",
    "submitted_at",
    "acknowledged_at",
    "delivered_at",
    "received_seq",
    "last_seq",
}


def select(record, keys):
    return {k: record[k] for k in keys if k in record}


def snapshot(db, c, *, include_sources=False):
    cid = c["id"]
    result = select(c, {"model", "metadata", "history"})
    result.update(
        format=2,
        plans=[select(p, PLAN) for p in c["plans"]],
        files={
            r["path"]: {"sha256": r["sha"], "id": r["id"], "purpose": r["purpose"]}
            for r in db.sql("SELECT * FROM files WHERE cid=?", cid)
        },
        runs=[
            select(json.loads(row[0]), RUN)
            for row in db.sql("SELECT data FROM runs WHERE cid=? ORDER BY rowid", cid)
        ],
        events=[
            select(dict(row), EVENT)
            for row in db.sql("SELECT seq,ts,rid,kind FROM events WHERE cid=? ORDER BY seq", cid)
        ],
        pending=[
            select(json.loads(row[0]), QUESTION)
            for row in db.sql("SELECT data FROM interactions WHERE cid=? AND status='pending'", cid)
        ],
    )
    interventions = [
        *c.get("imported", {}).get("steering", []),
        *(
            select(dict(row), INTERVENTION)
            for row in db.sql("SELECT * FROM steering_instructions WHERE cid=? ORDER BY received_seq", cid)
        ),
    ]
    if interventions:
        result.update(format=3, steering=interventions)
    if include_sources:
        evidence = [
            *c.get("imported", {}).get("research", []),
            *(
                dict(row)
                for row in db.sql(
                    """SELECT t.rid,e.turn_id,e.action_id AS search_id,e.source_id,
              e.seq,e.observed,e.relation,s.url,e.rank FROM search_action_sources e
              JOIN search_turns t ON t.id=e.turn_id JOIN search_sources s ON s.id=e.source_id
              WHERE s.cid=? ORDER BY e.seq""",
                    cid,
                )
            ),
        ]
        if evidence:
            result.update(format=4, research=evidence)
    if prior := c.get("imported"):
        for key in ("runs", "events", "pending"):
            result[key] = prior[key] + result[key]
    return result


def validate(manifest, content, limits):
    fields(
        manifest,
        {
            "format",
            "history",
            "plans",
            "model",
            "metadata",
            "runs",
            "events",
            "pending",
            "files",
            "steering",
            "research",
        },
    )
    require(
        type(manifest.get("format")) is int
        and manifest.get("format") in (1, 2, 3, 4)
        and ("research" in manifest) == (manifest["format"] == 4)
        and (manifest["format"] == 4 or ("steering" in manifest) == (manifest["format"] == 3))
        and all(n.startswith("workspace/") for n in content)
    )
    if manifest["format"] == 1:
        require(not set(manifest) & {"runs", "events", "pending", "files"})
        return
    files = manifest.get("files")
    require(isinstance(files, dict) and files.keys() == {n[10:] for n in content})
    for path, record in files.items():
        fields(record, {"id", "sha256", "purpose"})
        require(
            isinstance(record.get("id"), str)
            and record.get("sha256") == digest(content["workspace/" + path]),
            409,
            "file_changed",
            "Archive member failed verification.",
        )
    require(len({r["id"] for r in files.values()}) == len(files))
    for name, keys in (("runs", RUN), ("events", EVENT), ("pending", QUESTION), ("plans", PLAN)):
        rows = manifest.get(name)
        require(isinstance(rows, list) and len(rows) <= limits.max_entries)
        for row in rows:
            fields(row, keys)
    for run in manifest["runs"]:
        require(
            isinstance(run.get("id"), str)
            and isinstance(run.get("artifacts", []), list)
            and all(isinstance(x, str) for x in run.get("artifacts", []))
        )
    steering = manifest.get("steering", [])
    require(isinstance(steering, list) and len(steering) <= limits.max_entries)
    seen = set()
    run_ids = {r["id"] for r in manifest["runs"]}
    from ..search.evidence import public_url

    research = manifest.get("research", [])
    require(isinstance(research, list) and len(research) <= limits.max_entries)
    for row in research:
        fields(row, RESEARCH)
        require(
            set(row) == RESEARCH
            and all(
                isinstance(row[k], str) and 0 < len(row[k]) <= 128 for k in ("rid", "turn_id", "source_id")
            )
            and row["rid"] in run_ids
            and (
                row["search_id"] is None
                or isinstance(row["search_id"], str)
                and len(row["search_id"]) <= 128
            )
            and row["relation"] in ("opened", "extracted", "discovered", "mentioned")
            and type(row["seq"]) is int
            and row["seq"] > 0
            and type(row["observed"]) in (int, float)
            and (row["rank"] is None or type(row["rank"]) is int)
            and isinstance(row["url"], str)
            and public_url(row["url"]) == row["url"]
        )
    for entry in steering:
        fields(entry, INTERVENTION)
        require(
            set(entry) == INTERVENTION
            and isinstance(entry["id"], str)
            and entry["id"] not in seen
            and isinstance(entry["rid"], str)
            and entry["rid"] in run_ids
            and entry["status"] in ("delivered", "failed", "rejected", "uncertain")
            and isinstance(entry["message"], str)
            and len(entry["message"]) <= limits.steering_bytes
            and all(type(entry[k]) is int and entry[k] > 0 for k in ("received_seq", "last_seq"))
            and entry["received_seq"] <= entry["last_seq"]
            and all(
                type(entry[k]) in (float, int, type(None))
                for k in ("submitted_at", "acknowledged_at", "delivered_at")
            )
        )
        seen.add(entry["id"])
    for event in manifest["events"]:
        require(isinstance(event.get("rid", ""), (str, type(None))))
    pending_runs = set()
    for pending in manifest["pending"]:
        require(isinstance(pending.get("run_id"), str) and pending["run_id"] not in pending_runs)
        pending_runs.add(pending["run_id"])
        if pending.get("kind") == "question":
            questions(pending.get("questions"))


def restore_progress(svc, who, c, manifest, written):
    for plan in manifest.get("plans", []):
        require(isinstance(plan, dict) and isinstance(plan.get("text"), str))
        details = select(plan, {"criteria", "tasks", "checks", "check_descriptions"})
        if details:
            details = proposal(details)
        item = dict(
            id=uid("plan"),
            revision=len(c["plans"]) + 1,
            text=plan["text"],
            approved=False,
            workspace_version=c["workspace_version"],
            **details,
        )
        if plan.get("draft"):
            item.update(draft=True, checks=[])
            item.pop("check_descriptions", None)
        item["digest"] = plan_digest(item)
        c["plans"].append(item)
    if manifest["format"] == 1:
        return
    files = {manifest["files"][r["path"]]["id"]: r["id"] for r in written}
    runs = {r["id"]: uid("run") for r in manifest["runs"]}
    require(len(runs) == len(manifest["runs"]))
    for record in manifest["runs"]:
        record["id"] = runs[record["id"]]
        record["artifacts"] = [files[x] for x in record.get("artifacts", []) if x in files]
    for event in manifest["events"]:
        event["rid"] = runs.get(event.get("rid"))
    progress = c["imported"] = dict(runs=manifest["runs"], events=manifest["events"], pending=[])
    if manifest.get("research"):
        identities = {}
        progress["research"] = []
        for row in manifest["research"]:
            item = dict(row, rid=runs[row["rid"]])
            for field, prefix in (
                ("turn_id", "research"),
                ("search_id", "ws_gateway"),
                ("source_id", "source"),
            ):
                if row[field]:
                    item[field] = identities.setdefault((field, row[field]), uid(prefix))
            progress["research"].append(item)
    if manifest.get("steering"):
        progress["steering"] = [
            dict(row, id=uid("steer"), rid=runs[row["rid"]]) for row in manifest["steering"]
        ]
    for pending in manifest["pending"]:
        rid = pending["run_id"] = runs.get(pending["run_id"])
        require(rid)
        record = next(x for x in progress["runs"] if x["id"] == rid)
        # Only a fresh, authorized answer can dispatch a reconstructed question.
        if (
            pending.get("kind") == "question"
            and record.get("mode") in ("plan", "normal")
            and svc.router.allowed(who, c["model"])
            and not svc.db.pending(c["id"])
        ):
            settings = svc.router.settings(who, {"model": c["model"]}, "responses")
            iid = uid("question")
            run = dict(
                id=rid,
                conversation_id=c["id"],
                kid=who.kid,
                created_at=svc.db.clock.now(),
                mode=record["mode"],
                status="awaiting_input",
                interaction_id=iid,
                endpoint="responses",
                prompt="Continue the imported conversation.",
                admitted=True,
                tools=[],
                steps=[],
                elapsed=0,
                attempt=1,
                instructions="",
                artifacts=[],
                **settings,
            )
            svc.db.put_run(run)
            svc.db.put_interaction(
                dict(
                    id=iid,
                    conversation_id=c["id"],
                    status="pending",
                    revision=1,
                    blocking=True,
                    workspace_version=c["workspace_version"],
                    kind="question",
                    run_id=rid,
                    questions=pending["questions"],
                )
            )
            svc.db.event(c["id"], rid, "question.created", {"interaction_id": iid, "blocking": True})
            progress["runs"].remove(record)
        else:
            progress["pending"].append(pending)
