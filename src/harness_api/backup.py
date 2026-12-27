"""Offline disaster recovery. The backup key and verifier secret are separate."""

import io
import os
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from .common import digest, encode, parse, require
from .services.files import read_file
from .storage import SCHEMA_VERSION, InstanceLock, atomic


def backup(settings, destination, key_path, restore=False):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    root = settings.data_root
    key_path = Path(key_path).resolve()
    target = Path(destination).resolve()
    require(not key_path.is_relative_to(root) and not target.is_relative_to(root))
    require(os.name == "nt" or not key_path.stat().st_mode & 0o077)
    key = key_path.read_bytes()
    require(len(key) == 32)
    aes = AESGCM(key)
    tag = b"HarnessArchive1"
    if restore:
        require(not root.exists(), 409, "already_exists", "Restore to a new data root.")
        data = target.read_bytes()
        payload = aes.decrypt(data[:12], data[12:], tag)
        root.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root.parent) as folder:
            with zipfile.ZipFile(io.BytesIO(payload)) as z:
                require("harness.sqlite3" in z.namelist() and len(z.namelist()) == len(set(z.namelist())))
                meta = parse(z.read("backup.json")) if "backup.json" in z.namelist() else None
                if meta:
                    require(
                        meta["format"] == 2 and meta["schema"] <= SCHEMA_VERSION,
                        409,
                        "backup_version",
                        "Unsupported backup format.",
                    )
                    require(
                        meta["files"].keys()
                        == {n for n in z.namelist() if n != "backup.json" and not n.endswith("/")}
                    )
                for name in z.namelist():
                    if name == "backup.json":
                        continue
                    require(name == "harness.sqlite3" or name.startswith(("staging/", "conversations/")))
                    require(
                        not name.startswith("/")
                        and "\\" not in name
                        and ".." not in name.split("/")
                        and ":" not in name
                    )
                    if name.endswith("/"):
                        (Path(folder) / name).mkdir(mode=0o700, parents=True, exist_ok=True)
                    else:
                        content = z.read(name)
                        require(not meta or meta["files"][name] == digest(content))
                        atomic(Path(folder) / name, content)
            db = sqlite3.connect(Path(folder) / "harness.sqlite3")
            try:
                require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
                require(db.execute("PRAGMA user_version").fetchone()[0] <= SCHEMA_VERSION)
                require(not db.execute("PRAGMA foreign_key_check").fetchone())
                for cid, raw in db.execute("SELECT id,data FROM conversations").fetchall():
                    record = parse(raw)
                    record["grants"] = []
                    for plan in record["plans"]:
                        plan["approved"] = False
                        plan.pop("approved_by", None)
                    record.pop("native", None)
                    db.execute("UPDATE conversations SET data=? WHERE id=?", (encode(record), cid))
                db.execute("UPDATE keys SET revoked=unixepoch() WHERE revoked IS NULL")
                db.commit()
            finally:
                db.close()
            os.replace(folder, root)
        return
    require(not target.exists() and (root / "harness.sqlite3").is_file())
    lock = InstanceLock(root / "supervisor.lock")
    try:
        stream = io.BytesIO()
        with tempfile.TemporaryDirectory(dir=root.parent) as folder, zipfile.ZipFile(stream, "w") as z:
            snapshot = Path(folder) / "harness.sqlite3"
            src = sqlite3.connect(root / "harness.sqlite3")
            dst = sqlite3.connect(snapshot)
            try:
                src.backup(dst)
                schema = dst.execute("PRAGMA user_version").fetchone()[0]
                require(
                    schema <= SCHEMA_VERSION and dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                )
            finally:
                src.close()
                dst.close()
            checksums = {"harness.sqlite3": digest(snapshot.read_bytes())}
            z.write(snapshot, "harness.sqlite3")
            for prefix in ("conversations", "staging"):
                for path in (root / prefix).rglob("*"):
                    require(not path.is_symlink() and not path.is_junction())
                    name = path.relative_to(root).as_posix()
                    if path.is_dir():
                        z.writestr(name + "/", b"")
                    else:
                        content = read_file(path, settings.limits.max_workspace)
                        checksums[name] = digest(content)
                        z.writestr(name, content)
            z.writestr(
                "backup.json",
                encode(
                    dict(
                        format=2,
                        schema=schema,
                        profile=settings.execution_profile,
                        configuration_digest=digest(settings.model_dump(mode="json")),
                        version="0.4.0",
                        files=checksums,
                    )
                ),
            )
        nonce = os.urandom(12)
        atomic(target, nonce + aes.encrypt(nonce, stream.getvalue(), tag))
    finally:
        lock.close()
