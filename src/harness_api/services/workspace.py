"""Reconcile file identities after isolated tool execution and before recovery."""

import os
import stat
from pathlib import Path

from ..common import Fault, digest, require, uid
from .files import clean_bytes, read_file, safe


def manifest(root, limits):
    total = 0
    indexed = {}
    seen = set()
    require(
        root.is_dir() and not root.is_symlink() and not root.is_junction(),
        409,
        "missing_workspace",
        "Workspace unavailable.",
    )

    def failed(_):
        raise Fault(409, "workspace_unreadable", "Inspect workspace integrity.")

    for folder, dirs, files in os.walk(root, onerror=failed, followlinks=False):
        for part in dirs + files:
            path = Path(folder) / part
            name = safe(path.relative_to(root).as_posix())
            mode = path.lstat().st_mode
            require(
                not path.is_junction() and not stat.S_ISLNK(mode) and name.casefold() not in seen,
                409,
                "unsafe_workspace",
                "Unsafe workspace entry.",
            )
            seen.add(name.casefold())
            require(len(seen) <= limits.max_entries, 413, "workspace_limit", "Too many files.")
            if stat.S_ISDIR(mode):
                continue
            data = read_file(path, limits.max_upload)
            total += len(data)
            require(total <= limits.max_workspace, 413, "workspace_limit", "Workspace exceeds budget.")
            clean_bytes(data)
            indexed[name] = (digest(data), len(data))
    return indexed


def inspect_recovery(db, run):
    cid = run["conversation_id"]
    require(
        run["status"] in ("interrupted", "paused") and db.pending(cid)[0]["id"] == run["id"],
        409,
        "state_conflict",
        "Review only the first interrupted or paused run.",
    )
    current = manifest(db.workspace(cid), db.settings.limits)
    expected = {row["path"]: row["sha"] for row in db.sql("SELECT * FROM files WHERE cid=?", cid)}
    changes = []
    for name in sorted(set(current) | set(expected)):
        before = expected.get(name)
        after = current.get(name, (None,))[0]
        if before != after:
            changes.append({"path": name, "before": before, "after": after})
    fingerprint = digest([cid, run["id"], run["attempt"], current, expected])
    return {
        "run_id": run["id"],
        "workspace_digest": fingerprint,
        "changes": changes,
        "uncertain": run.get("uncertain", False),
    }


def reconcile(db, cid, rid=None, reviewed_digest=None):
    c = db.conv(cid)
    try:
        actual = manifest(db.workspace(cid), db.settings.limits)
        indexed = {row["path"]: row for row in db.sql("SELECT * FROM files WHERE cid=?", cid)}
        if reviewed_digest:
            expected = {name: row["sha"] for name, row in indexed.items()}
            require(
                digest([cid, rid, db.run(rid)["attempt"], actual, expected]) == reviewed_digest,
                409,
                "workspace_changed",
                "Files changed since review.",
            )
        changes = {
            name
            for name, record in actual.items()
            if name not in indexed or record[0] != indexed[name]["sha"]
        }
        removed = set(indexed) - set(actual)
        if not changes and not removed:
            return
        require(rid, 409, "uncertain_changes", "Reconcile unexpected workspace changes before dispatch.")
        with db.tx():
            for name in removed:
                db.sql("DELETE FROM files WHERE id=?", indexed[name]["id"])
                db.event(cid, rid, "file.deleted", {"file_id": indexed[name]["id"], "path": name})
            for name in sorted(changes):
                old = indexed.get(name)
                fid = old["id"] if old else uid("file")
                sha, size = actual[name]
                db.sql(
                    """INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                    sha=excluded.sha,bytes=excluded.bytes,revision=excluded.revision,purpose=excluded.purpose""",
                    fid,
                    c["owner"],
                    cid,
                    name,
                    sha,
                    size,
                    db.clock.now(),
                    old["revision"] + 1 if old else 1,
                    "assistants_output",
                )
                db.event(
                    cid,
                    rid,
                    "file.updated",
                    {"file_id": fid, "path": name, "status": "modified" if old else "created"},
                )
            c["workspace_version"] += 1
            c["grants"] = []
            db.save(c)
    except (Fault, OSError):
        c["recovery"] = "blocked"
        db.save(c)
        raise
