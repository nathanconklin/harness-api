"""Short, synchronous SQLite transactions. No lock or transaction spans an await."""

import contextlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path

from .common import Fault, digest, encode, found, require, uid

SCHEMA = """
CREATE TABLE IF NOT EXISTS instance(name TEXT PRIMARY KEY,value TEXT);
CREATE TABLE IF NOT EXISTS owners(id TEXT PRIMARY KEY,name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS keys(id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES owners(id), label TEXT,
    policy TEXT, verifier BLOB, created REAL, expires REAL, revoked REAL, certificate TEXT);
CREATE TABLE IF NOT EXISTS dashboard_browsers(
    id TEXT PRIMARY KEY, kid TEXT NOT NULL REFERENCES keys(id), public_key BLOB NOT NULL UNIQUE,
    created REAL NOT NULL, revoked REAL);
CREATE TABLE IF NOT EXISTS conversations(id TEXT PRIMARY KEY,owner TEXT REFERENCES owners(id),
    rev INTEGER,modified REAL,data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ownership ON conversations(owner,modified);
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,cid TEXT REFERENCES conversations(id) ON DELETE CASCADE,
    status TEXT,kid TEXT,created REAL,data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS run_order ON runs(cid,status,created);
CREATE TABLE IF NOT EXISTS interactions(id TEXT PRIMARY KEY,cid TEXT REFERENCES conversations(id) ON DELETE CASCADE,
    rid TEXT REFERENCES runs(id) ON DELETE CASCADE,status TEXT,data TEXT);
CREATE TABLE IF NOT EXISTS outputs(id TEXT PRIMARY KEY,cid TEXT REFERENCES conversations(id) ON DELETE CASCADE,
    rid TEXT,data TEXT);
CREATE TABLE IF NOT EXISTS events(cid TEXT REFERENCES conversations(id) ON DELETE CASCADE,seq INTEGER,
    rid TEXT,ts REAL,kind TEXT,data TEXT,PRIMARY KEY(cid,seq));
CREATE INDEX IF NOT EXISTS lifecycle ON events(cid,ts,kind);
CREATE TABLE IF NOT EXISTS standalone(id TEXT PRIMARY KEY, started REAL, stopped REAL);
CREATE TABLE IF NOT EXISTS dispatch(id TEXT PRIMARY KEY,cid TEXT REFERENCES conversations(id) ON DELETE CASCADE,
    rid TEXT,state TEXT,ts REAL);
CREATE TABLE IF NOT EXISTS ledger(owner TEXT,key TEXT,fingerprint TEXT,result TEXT,PRIMARY KEY(owner,key));
CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY,owner TEXT,cid TEXT REFERENCES conversations(id) ON DELETE CASCADE,
    path TEXT,sha TEXT,bytes INTEGER,created REAL,revision INTEGER,purpose TEXT, UNIQUE(cid,path));
CREATE TABLE IF NOT EXISTS audit(ts REAL, key_id TEXT, action TEXT, resource TEXT, outcome TEXT);
CREATE TABLE IF NOT EXISTS checkpoints(
    cid TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE, revision INTEGER, sha TEXT);
CREATE TABLE IF NOT EXISTS steering_instructions(
    id TEXT PRIMARY KEY, cid TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    rid TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    turn_token TEXT NOT NULL, native_thread_id TEXT, native_turn_id TEXT, generation INTEGER,
    initiator_kid TEXT NOT NULL, message TEXT NOT NULL, status TEXT NOT NULL,
    submitted_at REAL NOT NULL, sending_at REAL, acknowledged_at REAL, delivered_at REAL,
    received_seq INTEGER NOT NULL, last_seq INTEGER NOT NULL, evidence TEXT, error_code TEXT,
    anchor TEXT, UNIQUE(cid,received_seq));
CREATE INDEX IF NOT EXISTS steering_run ON steering_instructions(rid,received_seq);
CREATE INDEX IF NOT EXISTS steering_pending ON steering_instructions(status,turn_token);
PRAGMA user_version=3;
"""


def atomic(path: Path, data: bytes, *, prefix=None):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=prefix)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        if os.name == "posix":
            d = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(d)
            finally:
                os.close(d)
    finally:
        Path(name).unlink(missing_ok=True)


class InstanceLock:
    def __init__(self, path):
        self.fd = path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self.fd.seek(0)
                msvcrt.locking(self.fd.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fd.close()
            raise RuntimeError("Another supervisor owns this data root.") from None

    def close(self):
        self.fd.close()


class Store:
    def __init__(self, settings, clock, supervisor=False):
        self.settings = settings
        self.clock = clock
        self.root = settings.data_root
        if settings.execution_profile == "wsl2":
            from .platforms.wsl import require_native

            require_native(self.root, settings.verifier_secret, settings.runtime_root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix" and self.root.stat().st_mode & 0o077:
            raise ValueError("Data root must be private (0700)")
        self.lock = InstanceLock(self.root / "supervisor.lock") if supervisor else None
        self.db = sqlite3.connect(
            self.root / "harness.sqlite3", timeout=5, isolation_level=None, check_same_thread=False
        )
        self.db.row_factory = sqlite3.Row
        self.sql("PRAGMA foreign_keys=ON")
        self.sql("PRAGMA synchronous=EXTRA")
        if self.sql("PRAGMA user_version").fetchone()[0] > 3:
            raise ValueError("Database is newer than this service")
        self.db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")

    def close(self):
        self.db.close()
        if self.lock:
            self.lock.close()

    def sql(self, query, *args):
        return self.db.execute(query, args)

    @contextlib.contextmanager
    def tx(self):
        if self.db.in_transaction:
            yield
            return
        self.sql("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def audit(self, kid, action, resource="", outcome="ok"):
        self.sql("INSERT INTO audit VALUES(?,?,?,?,?)", self.clock.now(), kid, action, resource, outcome)

    def new(self, owner, model=None, metadata=None, *, application=False):
        cid = uid("conv")
        c = dict(
            id=cid,
            owner=owner,
            created_at=int(self.clock.now()),
            rev=0,
            model=model,
            metadata=metadata or {},
            history=[],
            plans=[],
            grants=[],
            generation=0,
            last_invocation=None,
            shutdown=None,
            recovery=None,
            workspace_version=0,
        )
        if application:
            # Server-only marker, separate from editable metadata and portable history.
            c["application"] = True
        for sub in ("workspace/uploads", "workspace/artifacts", "context", "sessions", "state", "events"):
            (self.root / "conversations" / cid / sub).mkdir(parents=True, mode=0o700)
        self.sql("INSERT INTO conversations VALUES(?,?,?,?,?)", cid, owner, 0, self.clock.now(), encode(c))
        self.event(cid, None, "conversation.created", {"model": model})
        return c

    def conv(self, cid, owner=None):
        row = self.sql(
            "SELECT data FROM conversations WHERE id=? AND (? IS NULL OR owner=?)", cid, owner, owner
        ).fetchone()
        return json.loads(found(row)[0])

    def conversation_for(self, who, cid):
        c = self.conv(cid, who.owner)
        require(
            not who.application or c.get("application") is True, 404, "not_found", "Resource not found."
        )
        return c

    def save(self, c, touch=True):
        old = c["rev"]
        c["rev"] += 1
        changed = self.sql(
            """UPDATE conversations SET rev=?, data=?, modified=CASE WHEN ? THEN ? ELSE modified END
                WHERE id=? AND rev=?""",
            c["rev"],
            encode(c),
            touch,
            self.clock.now(),
            c["id"],
            old,
        )
        require(changed.rowcount == 1, 409, "revision_conflict", "Conversation changed. Reload it first.")

    def run(self, rid, owner=None):
        row = self.sql(
            """SELECT r.data FROM runs r JOIN conversations c ON r.cid=c.id
           WHERE r.id=? AND (? IS NULL OR c.owner=?)""",
            rid,
            owner,
            owner,
        ).fetchone()
        return json.loads(found(row)[0])

    def put_run(self, r):
        self.sql(
            """INSERT INTO runs VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            status=excluded.status,kid=excluded.kid,data=excluded.data""",
            r["id"],
            r["conversation_id"],
            r["status"],
            r["kid"],
            r["created_at"],
            encode(r),
        )

    def pending(self, cid):
        return [
            json.loads(x[0])
            for x in self.sql(
                """SELECT data FROM runs WHERE cid=?
          AND status NOT IN ('completed','failed','cancelled') ORDER BY rowid""",
                cid,
            )
        ]

    def interaction(self, iid, owner):
        row = self.sql(
            """SELECT i.data FROM interactions i JOIN conversations c ON i.cid=c.id
            WHERE i.id=? AND c.owner=?""",
            iid,
            owner,
        ).fetchone()
        return json.loads(found(row)[0])

    def put_interaction(self, i):
        self.sql(
            """INSERT INTO interactions VALUES(?,?,?,?,?) ON CONFLICT(id)
          DO UPDATE SET status=excluded.status,data=excluded.data""",
            i["id"],
            i["conversation_id"],
            i["run_id"],
            i["status"],
            encode(i),
        )

    def event(self, cid, rid, kind, data=None):
        return self.sql(
            """INSERT INTO events SELECT ?,coalesce(max(seq),0)+1,?,?,?,? FROM events WHERE cid=? RETURNING seq""",
            cid,
            rid,
            self.clock.now(),
            kind,
            encode(data or {}),
            cid,
        ).fetchone()[0]

    def events(self, cid, after, limit=100, rid=None):
        return [
            dict(
                id=row["seq"],
                type=row["kind"],
                conversation_id=cid,
                run_id=row["rid"],
                created_at=row["ts"],
                data=json.loads(row["data"]),
            )
            for row in self.sql(
                "SELECT * FROM events WHERE cid=? AND seq>? AND (? IS NULL OR rid=?) ORDER BY seq LIMIT ?",
                cid,
                after,
                rid,
                rid,
                limit,
            )
        ]

    def output(self, oid, owner):
        row = found(
            self.sql(
                """SELECT o.* FROM outputs o JOIN conversations c ON o.cid=c.id
         WHERE o.id=? AND c.owner=?""",
                oid,
                owner,
            ).fetchone()
        )
        return row["cid"], json.loads(row["data"])

    def dedup(self, owner, key, value, operation):
        if not key:
            return operation(), False
        require(0 < len(key) <= 200 and key.isprintable(), param="Idempotency-Key")
        ident = digest(key)
        fingerprint = digest(value)
        with self.tx():
            cached = self.sql("SELECT * FROM ledger WHERE owner=? AND key=?", owner, ident).fetchone()
            if cached:
                require(
                    cached["fingerprint"] == fingerprint,
                    409,
                    "idempotency_conflict",
                    "Use a new idempotency key for a different request.",
                )
                return json.loads(cached["result"]), True
            result = operation()
            self.sql("INSERT INTO ledger VALUES(?,?,?,?)", owner, ident, fingerprint, encode(result))
            return result, False

    def workspace(self, cid):
        return self.root / "conversations" / cid / "workspace"

    def delivered(self, cid):
        return [
            dict(row)
            for row in self.sql(
                """SELECT id,anchor,message FROM steering_instructions
            WHERE cid=? AND status='delivered' ORDER BY received_seq""",
                cid,
            )
        ]

    def verify_checkpoint(self, cid):
        """SQLite is authoritative. A checkpoint may predate a later committed edit."""
        c = self.conv(cid)
        entry = self.sql("SELECT * FROM checkpoints WHERE cid=?", cid).fetchone()
        path = self.workspace(cid).parent / "state" / "checkpoint.json"
        if not entry and not path.exists():
            return  # New or pre-v2 conversation.
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
                raise ValueError
            raw = path.read_bytes()
            record = json.loads(raw)
            valid = (
                not path.is_symlink()
                and (not entry or (entry["sha"] == digest(raw) and entry["revision"] == record["revision"]))
                and 0 <= record["revision"] <= c["rev"]
                and record["generation"] <= c["generation"]
                and record["workspace"] <= c["workspace_version"]
                and (record["revision"] < c["rev"] or record["history_hash"] == digest(c["history"]))
                and (
                    record["revision"] < c["rev"]
                    or "steering_hash" not in record
                    or record["steering_hash"] == digest(self.delivered(cid))
                )
            )
        except (OSError, ValueError, KeyError, TypeError):
            valid = False
        require(
            valid,
            409,
            "checkpoint_invalid",
            "Restore or reconcile the conversation checkpoint before dispatch.",
        )

    def checkpoint(self, cid):
        c = self.conv(cid)
        record = {
            "revision": c["rev"],
            "history_hash": digest(c["history"]),
            "steering_hash": digest(self.delivered(cid)),
            "workspace": c["workspace_version"],
            "pending": [r["id"] for r in self.pending(cid)],
            "generation": c["generation"],
        }
        try:
            raw = encode(record).encode()
            atomic(self.workspace(cid).parent / "state" / "checkpoint.json", raw)
            self.sql("INSERT OR REPLACE INTO checkpoints VALUES(?,?,?)", cid, c["rev"], digest(raw))
        except OSError as e:
            c["recovery"] = "blocked"
            self.save(c)
            raise Fault(
                503, "checkpoint_failed", "Checkpoint failed. Inspect storage before continuing."
            ) from e
