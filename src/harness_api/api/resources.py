import asyncio
import json
import shutil
import time

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse
from starlette.datastructures import UploadFile

from ..common import Fault, digest, encode, fields, found, parse, require
from ..search.evidence import PUBLIC_EVENTS, expanded, project
from ..security import check_content
from ..services import portable as portability
from ..services.files import info, safe
from ..services.parsing import prepare, process
from ..services.planning import approve_plan
from ..services.runs import append, public_run
from ..services.steering import public as intervention
from ..services.workspace import inspect_recovery
from .inference import body, key, version

router = APIRouter()


def context(request, *scopes):
    who = request.state.who
    who.need(*scopes)
    return request.app.state.runs, who


def listing(items, request, field="id"):
    n = request.query_params.get("limit", "20")
    require(n.isdigit() and len(n) <= 3 and 1 <= int(n) <= 100, param="limit")
    n = int(n)
    after = request.query_params.get("after")
    if after:
        offset = next((idx for idx, x in enumerate(items) if x[field] == after), None)
        require(offset is not None, 400, "unknown_cursor", "Refresh this listing.")
        items = items[offset + 1 :]
    page = items[:n]
    return dict(
        object="list",
        data=page,
        has_more=len(items) > n,
        first_id=page[0][field] if page else None,
        last_id=page[-1][field] if page else None,
        next_cursor=page[-1][field] if len(items) > n else None,
    )


def conversation(c):
    return dict(object="conversation", id=c["id"], metadata=c["metadata"], created_at=c["created_at"])


def model(name):
    return dict(object="model", id=name, owned_by="harness-api", created=0)


@router.get("/models")
async def models(request: Request):
    svc, w = context(request, "models:read")
    return dict(object="list", data=[model(k) for k in svc.router.routes(w)])


@router.get("/models/{name:path}")
async def retrieve(name: str, request: Request):
    svc, w = context(request, "models:read")
    name = svc.router.resolve_alias(name)
    require(name in svc.router.routes(w), 404, "model_not_found", "Model not found.")
    return model(name)


@router.get("/harness/capabilities")
async def capabilities(request: Request):
    svc, w = context(request, "models:read")
    return svc.router.capabilities(w)


@router.get("/harness/conversations")
async def conversations(request: Request):
    svc, w = context(request, "conversations:read")
    items = []
    for row in svc.db.sql(
        "SELECT data FROM conversations WHERE owner=? ORDER BY modified DESC,id", w.owner
    ):
        c = json.loads(row[0])
        if w.application and not c.get("application"):
            continue
        items.append(dict(**conversation(c), revision=c["rev"], model=c["model"], plans=c["plans"]))
    return listing(items, request)


def add_items(c, items, limit=100):
    require(isinstance(items, list) and len(items) <= limit)
    for item in items:
        require(isinstance(item, dict) and item.get("role") in ("user", "assistant", "system", "developer"))
        content = item.get("content")
        if isinstance(content, list):
            require(all(isinstance(v, dict) and isinstance(v.get("text"), str) for v in content))
            content = "\n".join(v["text"] for v in content)
        require(isinstance(content, str))
        append(c, item["role"], content)


def item_view(m):
    return dict(
        type="message",
        id=m["id"],
        role=m["role"],
        status="completed",
        content=[
            dict(type="output_text", text=m["content"], annotations=[])
            if m["role"] == "assistant"
            else dict(type="input_text", text=m["content"])
        ],
    )


@router.post("/conversations")
async def create(request: Request, response: Response):
    svc, w = context(request, "conversations:write")
    data = await body(request, True)
    fields(data, {"metadata", "items"})
    check_content(data)
    require(isinstance(data.get("metadata", {}), dict))

    def new():
        c = svc.db.new(w.owner, metadata=data.get("metadata"), application=w.application)
        add_items(c, data.get("items", []))
        svc.db.save(c)
        return c["id"]

    with svc.db.tx():
        cid, _ = svc.db.dedup(w.ledger_owner, key(request), ["create", data], new)
    c = svc.db.conversation_for(w, cid)
    response.headers["X-Harness-Conversation-Id"] = cid
    response.headers["ETag"] = f'"{c["rev"]}"'
    return conversation(c)


@router.get("/conversations/{cid}")
async def details(cid: str, request: Request, response: Response):
    svc, w = context(request, "conversations:read")
    c = svc.db.conversation_for(w, cid)
    response.headers["ETag"] = f'"{c["rev"]}"'
    return conversation(c)


def mutable(svc, w, cid, request, match=False, file_version=False):
    c = svc.db.conv(cid, w.owner)
    require(
        not svc.db.pending(cid) and cid not in svc.tasks and not svc.sessions.locks[cid].locked(),
        409,
        "workspace_busy",
        "Finish current work first.",
    )
    require(
        file_version or version(request, c["rev"] if not match else None) == c["rev"],
        409,
        "revision_conflict",
        "Reload and set If-Match.",
    )
    return c


@router.post("/conversations/{cid}")
async def update(cid: str, request: Request):
    svc, w = context(request, "conversations:write")
    data = await body(request)
    fields(data, {"metadata"})
    require(isinstance(data.get("metadata"), dict))
    check_content(data)
    c = mutable(svc, w, cid, request)
    c["metadata"] = data["metadata"]
    svc.db.save(c)
    return conversation(c)


@router.delete("/conversations/{cid}")
async def delete(cid: str, request: Request):
    svc, w = context(request, "conversations:delete")
    c = mutable(svc, w, cid, request, True)
    async with svc.sessions.locks[cid]:
        await svc.sessions.stop_locked(cid, "delete")
        require(not svc.db.pending(cid), 409, "workspace_busy", "Finish current work first.")
        svc.files.delete_conversation(c)
        svc.db.audit(w.kid, "conversation.delete", cid)
    return dict(id=cid, object="conversation.deleted", deleted=True)


@router.get("/conversations/{cid}/items")
async def items(cid: str, request: Request):
    svc, w = context(request, "conversations:read")
    rows = svc.db.conversation_for(w, cid)["history"]
    if request.query_params.get("order", "desc") == "desc":
        rows.reverse()
    return listing([item_view(x) for x in rows], request)


@router.get("/conversations/{cid}/items/{mid}")
async def item(cid: str, mid: str, request: Request):
    svc, w = context(request, "conversations:read")
    rows = svc.db.conversation_for(w, cid)["history"]
    return item_view(found(next((m for m in rows if m["id"] == mid), None)))


@router.post("/conversations/{cid}/items")
async def insert_items(cid: str, request: Request):
    svc, w = context(request, "conversations:write")
    data = await body(request)
    check_content(data)
    c = mutable(svc, w, cid, request)
    before = len(c["history"])
    add_items(c, data.get("items"))
    invalidate(c, svc)
    return listing([item_view(x) for x in c["history"][before:]], request)


def invalidate(c, svc):
    c.pop("native", None)
    if session := svc.sessions.live.get(c["id"]):
        session.driver.healthy = False
    for p in c["plans"]:
        p["approved"] = False
    c["grants"] = []
    c["workspace_version"] += 1
    svc.db.save(c)


@router.delete("/conversations/{cid}/items/{mid}")
async def delete_item(cid: str, mid: str, request: Request):
    svc, w = context(request, "conversations:delete")
    c = mutable(svc, w, cid, request, True)
    c["history"].remove(found(next((m for m in c["history"] if m["id"] == mid), None)))
    invalidate(c, svc)
    return conversation(c)


@router.post("/harness/conversations/{cid}/migrate")
async def migrate(cid: str, request: Request):
    svc, w = context(request, "conversations:write", "runs:execute")
    data = await body(request)
    c = mutable(svc, w, cid, request, True)
    require(
        cid not in svc.sessions.live, 409, "session_active", "Stop the current session before migration."
    )
    c["model"] = svc.router.settings(w, data, "chat")["model"]
    invalidate(c, svc)
    svc.db.event(cid, None, "conversation.migrated", {"model": c["model"]})
    return conversation(c)


@router.get("/harness/sessions")
async def sessions(request: Request):
    svc, w = context(request, "conversations:read")
    results = []
    for cid in list(svc.sessions.live):
        c = svc.db.conv(cid)
        if c["owner"] != w.owner:
            continue
        item = svc.sessions.snapshot(c)
        if all(request.query_params.get(f, item[f]) == item[f] for f in ("state", "model")):
            results.append(item)
    return listing(results, request, "conversation_id")


@router.get("/harness/sessions/{cid}")
async def session(cid: str, request: Request):
    svc, w = context(request, "conversations:read")
    return svc.sessions.snapshot(svc.db.conv(cid, w.owner))


@router.post("/harness/sessions/{cid}/{action}")
async def lifecycle(cid: str, action: str, request: Request):
    svc, w = context(request, "sessions:control")
    conv = svc.db.conv(cid, w.owner)
    require(
        (conv["model"] or svc.cfg.defaults["chat"]) in w.policy.allowed_routes,
        403,
        "forbidden",
        "Route unavailable.",
    )
    return await svc.sessions.control(w, cid, action, key(request))


@router.get("/harness/runs/{rid}")
async def run(rid: str, request: Request):
    svc, w = context(request, "conversations:read")
    record = svc.steering.readable(w, rid)
    view = public_run(record)
    if w.application:
        view = {k: record[k] for k in ("id", "conversation_id", "status", "mode")}
        if record.get("session_mode"):
            view["session_mode"] = record["session_mode"]
        if record.get("error", {}).get("code") == "session_capacity":
            view["error"] = record["error"]
    if record.get("web_search"):
        view["web_search"] = record["web_search"]
    if "include" in request.query_params:
        require(request.query_params.getlist("include") == ["web_search.sources"], param="include")
        require(
            "search:sources:read" in w.policy.scopes,
            403,
            "search_evidence_forbidden",
            "Source access denied.",
        )
        after = request.query_params.get("after", "0")
        require(after.isascii() and after.isdigit() and len(after) <= 18, param="after")
        view["sources"] = expanded(svc.db, record, int(after))
    view["steering"] = svc.steering.snapshot(w, record)
    return view


@router.post("/harness/runs/{rid}/steer")
async def steer(rid: str, request: Request, response: Response):
    svc, who = context(request, "runs:steer", "runs:execute", "conversations:read", "conversations:write")
    data = await body(request)
    who = svc.auth.current(who.kid)
    result, duplicate = svc.steering.submit(
        who, rid, data, request.headers.get("x-harness-turn-id"), key(request)
    )
    response.status_code = 200 if duplicate else 202
    return result


@router.get("/harness/runs/{rid}/steering/{sid}")
async def steering_status(rid: str, sid: str, request: Request):
    svc, who = context(request, "conversations:read")
    run = svc.steering.readable(who, rid)
    record = intervention(svc.steering.record(rid, sid))
    if not svc.steering.authorized(who, run):
        record.pop("turn_id")
    return record


def history_filter(svc, who, cid, request):
    svc.db.conversation_for(who, cid)
    require(len(request.query_params.getlist("run_id")) <= 1, param="run_id")
    rid = request.query_params.get("run_id")
    require(not who.application or rid, param="run_id")
    if rid is not None:
        svc.steering.readable(who, rid, cid)
    return rid


@router.get("/harness/conversations/{cid}/steering")
async def steering_history(cid: str, request: Request):
    svc, who = context(request, "conversations:read")
    rid = history_filter(svc, who, cid, request)
    routes = json.dumps(sorted(who.policy.allowed_routes))
    where = """FROM steering_instructions s JOIN runs r ON r.id=s.rid
        WHERE s.cid=? AND (? IS NULL OR s.rid=?)
        AND json_extract(r.data,'$.model') IN (SELECT value FROM json_each(?))"""
    args = (cid, rid, rid, routes)
    after = request.query_params.get("after")
    offset = 0
    if after:
        cursor = svc.db.sql("SELECT s.received_seq " + where + " AND s.id=?", *args, after).fetchone()
        require(cursor, 400, "unknown_cursor", "Refresh this listing.")
        offset = cursor[0]
    rows = svc.db.sql(
        "SELECT s.* " + where + " AND s.received_seq>=? ORDER BY s.received_seq LIMIT 102", *args, offset
    )
    items, access = [], {}
    for row in rows:
        if row["rid"] not in access:
            access[row["rid"]] = svc.steering.authorized(who, svc.db.run(row["rid"]))
        item = intervention(row)
        if not access[row["rid"]]:
            item.pop("turn_id")
        items.append(item)
    return listing(items, request)


@router.get("/harness/runs/{rid}/recovery")
async def recovery(rid: str, request: Request):
    svc, w = context(request, "conversations:read", "files:read", "runs:control")
    record = svc.db.run(rid, w.owner)
    require(record["model"] in w.policy.allowed_routes, 403, "forbidden", "Route unavailable.")
    require(
        not svc.sessions.locks[record["conversation_id"]].locked(),
        409,
        "session_busy",
        "Wait for the session transition.",
    )
    return inspect_recovery(svc.db, record)


@router.post("/harness/runs/{rid}/{action}")
async def run_control(rid: str, action: str, request: Request):
    svc, w = context(request, "runs:control")
    data = await body(request, True)
    fields(data, {"side_effects_reconciled", "workspace_digest"} if action == "resume" else set())
    result = await svc.control(
        w, rid, action, data.get("side_effects_reconciled") is True, data.get("workspace_digest")
    )
    if getattr(request.state, "browser_mode", None):
        return {"id": rid, "status": result["status"]}
    return result


@router.get("/harness/conversations/{cid}/interactions")
async def pending(cid: str, request: Request):
    svc, w = context(request, "conversations:read")
    svc.db.conv(cid, w.owner)
    status = request.query_params.get("status", "pending")
    return listing(
        [
            json.loads(x[0])
            for x in svc.db.sql(
                "SELECT data FROM interactions WHERE cid=? AND status=? ORDER BY rowid", cid, status
            )
        ],
        request,
    )


@router.post("/harness/interactions/{iid}/{action}")
async def interact(iid: str, action: str, request: Request):
    svc, w = context(request, "conversations:read")
    data = await body(request, True)
    item = svc.db.interaction(iid, w.owner)
    if action == "ack":
        w.need("conversations:write")
        require(item["status"] == "pending", 409, "stale_interaction", "Interaction already settled.")
        item["acknowledged"] = True
        svc.db.put_interaction(item)
        return item
    require((action, item["kind"]) in (("answer", "question"), ("decision", "permission")), param="action")
    result = svc.reply(w, iid, data, version(request), key(request))
    if result.get("cancelled"):
        await svc.sessions.finish_visual(result["cid"], result["rid"])
    return dict(
        interaction_id=iid,
        status="resolved",
        run_id=result["rid"],
        continuation="cancelled" if result.get("cancelled") else "queued",
    )


@router.post("/harness/plans/{pid}/reject")
async def reject_plan(pid: str, request: Request):
    svc, w = context(request, "plans:approve")
    return svc.revisions.decide(w, pid, await body(request), key(request), False)


@router.post("/harness/plans/{pid}/approve")
async def approve(pid: str, request: Request):
    svc, w = context(request, "plans:approve")
    data = await body(request)
    if "interaction_id" in data:
        return svc.revisions.decide(w, pid, data, key(request), True)
    require(isinstance(data.get("conversation_id"), str) and type(data.get("revision")) is int)
    c = mutable(svc, w, data.get("conversation_id"), request)
    require(c["plans"] and c["plans"][-1]["id"] == pid, 404, "not_found", "Plan not found.")
    plan = c["plans"][-1]
    require(
        plan["revision"] == data.get("revision") and plan["workspace_version"] == c["workspace_version"],
        409,
        "stale_plan",
        "Revalidate this plan.",
    )
    approve_plan(plan, w.kid, svc.db.clock)
    svc.db.save(c)
    svc.db.event(c["id"], None, "plan.approved", {"id": pid, "revision": plan["revision"]})
    return plan


@router.delete("/harness/conversations/{cid}/grants")
async def revoke_grants(cid: str, request: Request):
    svc, w = context(request, "permissions:decide")
    c = svc.db.conv(cid, w.owner)
    require(cid not in svc.tasks, 409, "workspace_busy", "Pause the run before revoking grants.")
    count = len(c["grants"])
    c["grants"] = []
    svc.db.save(c)
    svc.db.audit(w.kid, "grants.revoked", cid)
    return {"revoked": count}


@router.get("/harness/conversations/{cid}/events")
async def events(cid: str, request: Request):
    svc, w = context(request, "conversations:read")
    db = svc.db
    rid = history_filter(svc, w, cid, request)

    def read(offset):
        current = svc.auth.current(w.kid)
        batch = db.events(cid, offset, rid=rid)
        for event in batch:
            if event["type"].startswith("file.") and "files:read" not in current.policy.scopes:
                event["data"] = {}
                continue
            if event["type"].startswith("command."):
                if (
                    current.application
                    or "commands:read" not in current.policy.scopes
                    or db.run(event["run_id"])["model"] not in current.policy.allowed_routes
                ):
                    event["data"] = {}
                continue
            if event["type"].startswith(PUBLIC_EVENTS):
                record = db.run(event["run_id"])
                if record["model"] not in current.policy.allowed_routes:
                    event["data"] = {}
                else:
                    project(db, current, event)
                continue
            if w.application and not event["type"].startswith(
                ("run.", "turn.steering_", "steering.", "activity.", "text.")
            ):
                # Keep the stream cursor and public progress without exposing plans or files.
                event["data"] = {
                    k: v for k, v in event["data"].items() if k in {"status", "kind", "index", "blocking"}
                }
            if event["type"].startswith(("turn.steering_", "steering.")):
                if not svc.steering.authorized(w, db.run(event["run_id"])):
                    event["data"].pop("turn_id", None)
        return batch

    cursors = {
        s
        for s in (request.headers.get("last-event-id"), request.query_params.get("after"))
        if s is not None
    }
    require(len(cursors) <= 1)
    cursor = next(iter(cursors), "0")
    require(cursor.isascii() and cursor.isdigit() and len(cursor) <= 18)
    start = int(cursor)
    first = db.sql("SELECT min(seq) FROM events WHERE cid=?", cid).fetchone()[0]
    require(
        not first or start >= first - 1,
        410,
        "replay_gap",
        "Reload the conversation and outstanding interactions.",
    )
    if request.query_params.get("poll") == "true":
        return {"data": read(start)}
    subscribers = request.app.state.subscribers
    require(subscribers.get(cid, 0) < svc.cfg.limits.subscribers, 429, "capacity", "Too many subscribers.")

    async def generate():
        subscribers[cid] = subscribers.get(cid, 0) + 1
        offset = start
        last = time.monotonic()
        try:
            while True:
                try:
                    current = svc.auth.current(w.kid)
                    current.need("conversations:read")
                    history_filter(svc, current, cid, request)
                except Fault:
                    return
                batch = read(offset)
                for event in batch:
                    offset = event["id"]
                    yield f"id: {offset}\nevent: {event['type']}\ndata: {encode(event)}\n\n"
                if not batch:
                    if time.monotonic() - last >= svc.cfg.heartbeat_seconds:
                        yield ": keepalive\n\n"
                        last = time.monotonic()
                    await asyncio.sleep(0.15)
        finally:
            subscribers[cid] -= 1

    return StreamingResponse(generate(), media_type="text/event-stream")


@router.post("/files")
async def upload(request: Request):
    svc, w = context(request, "files:write")
    async with request.form(max_files=1, max_fields=2, max_part_size=4096) as form:
        f = form.get("file")
        require(isinstance(f, UploadFile) and form.get("purpose") == "user_data", param="purpose")
        data = await f.read(svc.cfg.limits.max_upload + 1)
        return info(svc.files.write(w.owner, f.filename, data))


@router.get("/files")
async def files(request: Request):
    svc, w = context(request, "files:read")
    return listing(
        [
            info(row)
            for row in svc.db.sql("SELECT * FROM files WHERE owner=? ORDER BY created DESC", w.owner)
        ],
        request,
    )


@router.get("/files/{fid}")
async def metadata(fid: str, request: Request, response: Response):
    svc, w = context(request, "files:read")
    row = svc.files.row(w.owner, fid)
    response.headers["ETag"] = f'"{row["revision"]}"'
    return info(row)


@router.post("/harness/files/{fid}/inspect")
async def inspect_document(fid: str, request: Request):
    svc, w = context(request, "files:read")
    row = svc.files.row(w.owner, fid)
    name = info(row)["filename"]
    result = await process(svc, svc.files.read(row), name)
    svc.auth.current(w.kid).need("files:read")
    return dict(file_id=fid, filename=name, sha256=row["sha"], text=result[name + ".txt"].decode())


@router.get("/files/{fid}/content")
async def download(fid: str, request: Request):
    svc, w = context(request, "files:read")
    return Response(
        svc.files.read(svc.files.row(w.owner, fid)),
        media_type="application/octet-stream",
        headers={"Content-Disposition": "attachment"},
    )


@router.delete("/files/{fid}")
async def remove_file(fid: str, request: Request, cid: str | None = None):
    svc, w = context(request, "files:write")
    row = svc.files.row(w.owner, fid, cid)
    if row["cid"]:
        c = mutable(svc, w, row["cid"], request, file_version=True)
        require(
            version(request) == row["revision"],
            409,
            "revision_conflict",
            "Set the file revision in If-Match.",
        )
        invalidate(c, svc)
    svc.files.path(row).unlink(missing_ok=True)
    svc.db.sql("DELETE FROM files WHERE id=?", fid)
    return dict(id=fid, object="file", deleted=True)


@router.delete("/harness/conversations/{cid}/files/{fid}")
async def remove_working(cid: str, fid: str, request: Request):
    return await remove_file(fid, request, cid)


@router.put("/harness/conversations/{cid}/files/{fid}")
async def replace(cid: str, fid: str, request: Request):
    svc, w = context(request, "files:write")
    data = await request.body()
    row = svc.files.row(w.owner, fid, cid)
    c = mutable(svc, w, cid, request, file_version=True)
    require(version(request) == row["revision"], 409, "revision_conflict", "Set file revision in If-Match.")
    result = svc.files.write(w.owner, row["path"], data, cid, replace=row)
    invalidate(c, svc)
    return info(result)


@router.post("/harness/conversations/{cid}/attachments")
async def attach(cid: str, request: Request):
    svc, w = context(request, "files:write", "conversations:write")
    data = await body(request)
    refs = data.get("attachments", [data])
    prepared = await prepare(svc, w, refs)
    c = mutable(svc, w, cid, request)
    group = svc.files.prepare(w, refs, prepared)
    with svc.db.tx():
        files = svc.files.attach(c, group)
        invalidate(c, svc)
    return {"data": [info(x) for x in files]}


@router.get("/harness/conversations/{cid}/files")
async def workspace(cid: str, request: Request):
    svc, w = context(request, "files:read")
    svc.db.conv(cid, w.owner)
    return listing(
        [
            dict(info(r), path=r["path"], sha256=r["sha"], revision=r["revision"])
            for r in svc.db.sql("SELECT * FROM files WHERE cid=? ORDER BY path", cid)
        ],
        request,
    )


@router.post("/harness/conversations/{cid}/archive")
@router.post("/harness/conversations/{cid}/export")
async def export(cid: str, request: Request):
    portable = request.url.path.endswith("/export")
    svc, w = context(request, "files:read", "conversations:export" if portable else "conversations:read")
    w.need("conversations:read")
    c = svc.db.conv(cid, w.owner)
    require(
        cid not in svc.tasks
        and not svc.sessions.locks[cid].locked()
        and not any(r["status"] in ("running", "queued") for r in svc.db.pending(cid)),
        409,
        "workspace_busy",
        "Wait for active work to settle.",
    )
    require(version(request, c["rev"]) == c["rev"], 409, "revision_conflict", "Reload conversation.")
    svc.db.verify_checkpoint(cid)
    return Response(
        svc.files.archive(c, portable, include_sources="search:sources:read" in w.policy.scopes),
        media_type="application/zip",
        headers={"Content-Disposition": "attachment"},
    )


@router.post("/harness/conversations/import")
async def restore(request: Request):
    svc, w = context(request, "conversations:import", "files:write")
    content = await process(svc, await request.body())
    svc.auth.current(w.kid).need("conversations:import", "files:write")
    manifest = parse(content.pop("manifest.json", b""))
    portability.validate(manifest, content, svc.cfg.limits)
    route = manifest.get("model")
    require(
        route is None or (isinstance(route, str) and route in w.policy.allowed_routes),
        403,
        "forbidden",
        "Route not permitted.",
    )
    require(isinstance(manifest.get("metadata", {}), dict) and isinstance(manifest.get("plans", []), list))
    check_content(manifest)
    c = None
    try:
        with svc.db.tx():
            c = svc.db.new(w.owner, route, manifest.get("metadata"))
            add_items(c, manifest.get("history", []), svc.cfg.limits.max_entries)
            written = svc.files.attach(c, {safe(n[10:]): b for n, b in content.items()})
            for row in written:
                # Imported files cannot silently enroll a dependency broker manifest.
                svc.db.sql(
                    "UPDATE files SET purpose=? WHERE id=?",
                    "assistants_output"
                    if manifest.get("files", {}).get(row["path"], {}).get("purpose") == "assistants_output"
                    else "imported",
                    row["id"],
                )
            portability.restore_progress(svc, w, c, manifest, written)
            svc.db.save(c)
            svc.db.event(c["id"], None, "conversation.imported", {"format": manifest["format"]})
    except Exception:
        if c:
            shutil.rmtree(svc.db.workspace(c["id"]).parent, ignore_errors=True)
        raise
    return conversation(c)


@router.get("/harness/conversations/{cid}/imported")
async def imported(cid: str, request: Request):
    svc, w = context(request, "conversations:read")
    result = svc.db.conversation_for(w, cid).get("imported", {"runs": [], "events": [], "pending": []})
    if "search:sources:read" not in w.policy.scopes:
        result.pop("research", None)
    return result


@router.get("/harness/conversations/{cid}/snapshot")
async def conversation_snapshot(cid: str, request: Request):
    """One consistent read. The cursor covers exactly the resource versions returned here."""
    svc, w = context(request, "conversations:read")
    require(not w.application, 403, "forbidden")
    db = svc.db
    with db.tx():
        c = db.conversation_for(w, cid)
        require(not c["model"] or c["model"] in w.policy.allowed_routes, 403, "forbidden")
        cursor = db.sql("SELECT coalesce(max(seq),0) FROM events WHERE cid=?", cid).fetchone()[0]
        row = db.sql("SELECT id FROM runs WHERE cid=? ORDER BY rowid DESC LIMIT 1", cid).fetchone()
        rid = request.query_params.get("run_id") or (row[0] if row else None)
        run = None
        answer = None
        interactions = []
        if rid:
            r = svc.steering.readable(w, rid)
            require(r["conversation_id"] == cid, 404, "not_found")
            run = public_run(r)
            run["steering"] = svc.steering.snapshot(w, r)
            interactions = [
                json.loads(x[0])
                for x in db.sql(
                    "SELECT data FROM interactions WHERE cid=? AND rid=? ORDER BY rowid", cid, rid
                )
            ]
            if r["status"] == "completed" and r["endpoint"] == "responses":
                output = db.sql(
                    "SELECT data FROM outputs WHERE cid=? AND rid=? AND id=?", cid, rid, r["output_id"]
                ).fetchone()
                if output:
                    answer = "".join(
                        part["text"]
                        for item in json.loads(output[0])["output"]
                        if item["type"] == "message"
                        for part in item["content"]
                        if part["type"] == "output_text"
                    )
        return dict(
            conversation_id=cid,
            revision=c["rev"],
            workspace_version=c["workspace_version"],
            cursor=cursor,
            run=run,
            answer=answer,
            plan=c["plans"][-1] if c["plans"] else None,
            interactions=interactions,
        )


@router.post("/harness/conversations/{cid}/goal-preview")
async def goal_preview(cid: str, request: Request):
    svc, w = context(request, "conversations:read", "runs:execute", "conversations:write")
    data = await body(request)
    require(not w.application, 403, "forbidden")
    fields(data, {"objective"})
    objective = data.get("objective")
    require(isinstance(objective, str) and objective.strip() and not objective.startswith("plan_"))
    check_content(data)
    c = mutable(svc, w, cid, request, True)
    require(
        w.policy.max_goal_seconds and (not c["model"] or c["model"] in w.policy.allowed_routes),
        403,
        "forbidden",
    )
    # A bound plan always wins in existing goal admission. Never reuse it for a different objective.
    checks = svc.cfg.goal_checks
    direct = bool(checks and not c["plans"])
    return dict(
        direct=direct,
        objective=objective,
        checks=checks,
        workspace_version=c["workspace_version"],
        revision=c["rev"],
        confirmation=digest([w.kid, cid, c["rev"], c["workspace_version"], objective, checks])
        if direct
        else None,
    )


@router.put("/harness/conversations/{cid}/context")
async def synchronize_context(cid: str, request: Request):
    svc, w = context(request, "conversations:read", "conversations:write")
    data = await body(request)
    require(not w.application, 403, "forbidden")
    fields(data, {"items", "replace"})
    check_content(data)
    require(type(data.get("replace")) is bool and key(request) and isinstance(data.get("items"), list))
    require(all(isinstance(x, dict) and x.get("role") in ("user", "assistant") for x in data["items"]))

    if data["replace"] and "conversations:delete" not in w.policy.scopes:
        w.need("conversations:sync")

    def sync():
        c = mutable(svc, w, cid, request, True)
        require(not c["model"] or c["model"] in w.policy.allowed_routes, 403, "forbidden")
        if data["replace"]:
            c["history"] = []
        add_items(c, data["items"], limit=1000)
        invalidate(c, svc)
        svc.db.event(cid, None, "context.synchronized", dict(revision=c["rev"]))
        return dict(revision=c["rev"], workspace_version=c["workspace_version"])

    with svc.db.tx():
        result, _ = svc.db.dedup(w.ledger_owner, key(request), ["sync", cid, version(request), data], sync)
    return result
