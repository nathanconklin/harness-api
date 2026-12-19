"""Service-side file operations. Workers must be quiescent for workspace changes."""

import base64
import io
import os
import re
import shutil
import stat
import struct
import tarfile
import unicodedata
import zipfile
import zlib
from pathlib import Path, PurePosixPath

from ..common import Fault, digest, encode, found, require, uid
from ..security import SENSITIVE
from ..storage import atomic

RESERVED = re.compile(r"^(?:aux|con|prn|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)", re.I)
BLOCKED = {".git", ".claude", ".codex", ".agents", ".gemini", ".mcp.json", ".env", ".ssh", ".aws"}


def safe(name):
    require(
        isinstance(name, str) and 0 < len(name) <= 512 and name == unicodedata.normalize("NFC", name),
        400,
        "unsafe_path",
        "Invalid or noncanonical filename.",
    )
    for part in name.split("/"):
        require(
            part
            and not part.endswith((".", " "))
            and not RESERVED.match(part)
            and not re.search(r'[<>:"\\|?*\x00-\x1f]', part)
            and len(part.encode()) <= 240
            and part.casefold() not in BLOCKED
            and not part.casefold().startswith(".env."),
            400,
            "unsafe_path",
            "Unsafe or reserved path.",
        )
    return name


def local(root, name):
    current = root
    for part in safe(name).split("/"):
        require(
            not current.is_symlink() and not current.is_junction(),
            400,
            "unsafe_path",
            "Links are forbidden.",
        )
        if current.is_dir():
            for child in current.iterdir():
                if unicodedata.normalize("NFC", child.name).casefold() == part.casefold():
                    require(
                        child.name == part, 409, "case_collision", "Filename collides with another file."
                    )
        current = current / part
    require(
        not current.is_symlink()
        and not current.is_junction()
        and current.resolve().is_relative_to(root.resolve()),
        400,
        "unsafe_path",
        "Links are forbidden.",
    )
    return current


def read_file(path, maximum):
    try:
        before = path.lstat()
        require(
            stat.S_ISREG(before.st_mode) and before.st_nlink == 1,
            409,
            "unsafe_file",
            "Expected a regular file.",
        )
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as stream:
            current = os.fstat(fd)
            require(
                os.path.samestat(before, current) and current.st_nlink == 1 and current.st_size <= maximum,
                409,
                "file_changed",
                "Unexpected file identity or size.",
            )
            result = stream.read(maximum + 1)
        require(len(result) <= maximum, 413, "file_limit", "File too large.")
        return result
    except OSError:
        raise Fault(409, "file_missing", "File unavailable. Reconcile the workspace.") from None


def clean_bytes(data):
    require(
        not SENSITIVE.search(data.decode("utf8", "ignore")),
        400,
        "secret_detected",
        "Remove credentials before submission.",
    )


def unpack(data, limits):
    entries = {}
    names = set()
    total = 0

    def check(name, size, isdir):
        nonlocal total
        total += size
        name = safe(name.rstrip("/") if isdir else name)
        require(name.casefold() not in names, 409, "collision", "Duplicate archive path.")
        names.add(name.casefold())
        require(
            len(names) <= limits.max_entries
            and total <= min(limits.max_expanded, limits.max_ratio * len(data))
            and 0 <= size <= limits.max_upload,
            413,
            "archive_limit",
            "Archive limit exceeded.",
        )
        return name

    try:
        stream = io.BytesIO(data)
        if zipfile.is_zipfile(stream):
            with zipfile.ZipFile(stream) as archive:
                for entry in archive.infolist():
                    kind = stat.S_IFMT(entry.external_attr >> 16)
                    require(
                        kind in (0, stat.S_IFREG, stat.S_IFDIR)
                        and not entry.flag_bits & 1
                        and entry.orig_filename == entry.filename,
                        400,
                        "archive_member",
                        "Unsafe archive member.",
                    )
                    name = check(entry.filename, entry.file_size, entry.is_dir())
                    if not entry.is_dir():
                        entries[name] = archive.read(entry)
        else:
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                for member in archive:
                    require(
                        (member.isfile() or member.isdir()) and not member.issparse(),
                        400,
                        "archive_member",
                        "Unsafe archive member.",
                    )
                    name = check(member.name, member.size, member.isdir())
                    if member.isfile():
                        entries[name] = archive.extractfile(member).read(member.size)
    except (OSError, ValueError, RuntimeError, tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError):
        raise Fault(400, "bad_archive", "Expected a valid ZIP or uncompressed TAR.") from None
    filenames = {key.casefold() for key in entries}
    for name, content in entries.items():
        clean_bytes(content)
        require(
            not any(str(parent).casefold() in filenames for parent in PurePosixPath(name).parents),
            400,
            "collision",
            "A file shadows a directory.",
        )
    require(entries, 400, "empty_archive", "Archive contains no files.")
    return entries


def info(row):
    return dict(
        id=row["id"],
        object="file",
        filename=Path(row["path"]).name,
        bytes=row["bytes"],
        created_at=int(row["created"]),
        purpose=row["purpose"],
        status="processed",
    )


class Files:
    def __init__(self, db):
        self.db = db
        self.limits = db.settings.limits

    def row(self, owner, fid, cid=None):
        row = found(self.db.sql("SELECT * FROM files WHERE id=? AND owner=?", fid, owner).fetchone())
        if cid is not None:
            require(row["cid"] == cid, 404, "not_found", "File not found.")
        return row

    def path(self, row):
        root = (
            self.db.workspace(row["cid"])
            if row["cid"]
            else self.db.root / "staging" / row["owner"] / row["id"]
        )
        return local(root, row["path"])

    def read(self, row):
        if row["cid"]:
            active = self.db.sql(
                "SELECT 1 FROM runs WHERE cid=? AND status='running'", row["cid"]
            ).fetchone()
            require(not active, 409, "workspace_busy", "Wait for workspace writes to settle.")
        data = read_file(self.path(row), self.limits.max_upload)
        require(digest(data) == row["sha"], 409, "file_changed", "File integrity check failed.")
        return data

    def write(self, owner, name, data, cid=None, purpose="user_data", replace=None):
        require(len(data) <= self.limits.max_upload, 413, "file_limit", "File too large.")
        safe(name)
        if not cid:
            require("/" not in name)
        if purpose != "assistants_output":
            clean_bytes(data)
        fid = replace["id"] if replace else uid("file")
        row = dict(owner=owner, id=fid, cid=cid, path=name)
        path = self.path(row)
        require(replace or not path.exists(), 409, "collision", "File already exists.")
        if cid:
            size = self.db.sql("SELECT coalesce(sum(bytes),0) FROM files WHERE cid=?", cid).fetchone()[0]
            require(
                size + len(data) - (replace["bytes"] if replace else 0) <= self.limits.max_workspace,
                413,
                "quota",
                "Workspace quota reached.",
            )
        atomic(path, data)
        self.db.sql(
            """INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            sha=excluded.sha,bytes=excluded.bytes,revision=excluded.revision""",
            fid,
            owner,
            cid,
            name,
            digest(data),
            len(data),
            self.db.clock.now(),
            replace["revision"] + 1 if replace else 1,
            purpose,
        )
        if cid:
            self.db.event(cid, None, "file.updated", {"file_id": fid, "path": name})
        return self.row(owner, fid)

    def prepare(self, who, refs):
        require(isinstance(refs, list) and len(refs) <= 64, param="attachments")
        if refs:
            who.need("files:read", "files:write")
        staged = {}
        seen = set()
        for ref in refs:
            require(
                isinstance(ref, dict)
                and not set(ref) - {"file_id", "extract"}
                and isinstance(ref.get("file_id"), str)
            )
            row = self.row(who.owner, ref["file_id"])
            data = self.read(row)
            require(type(ref.get("extract", False)) is bool)
            group = unpack(data, self.limits) if ref.get("extract") else {Path(row["path"]).name: data}
            for name, body in group.items():
                require(name.casefold() not in seen, 409, "collision", "Duplicate attachment.")
                seen.add(name.casefold())
                staged["uploads/" + name] = body
            require(
                sum(map(len, staged.values())) <= self.limits.max_expanded,
                413,
                "attachment_limit",
                "Too many attachment bytes.",
            )
        return staged

    def attach(self, c, staged):
        root = self.db.workspace(c["id"])
        for name in staged:
            target = local(root, name)
            require(
                not target.exists() and not any(p.is_file() for p in target.parents),
                409,
                "collision",
                "Attachment conflicts with existing file.",
            )
        written = []
        try:
            for name, body in staged.items():
                written.append(self.write(c["owner"], name, body, c["id"]))
        except Exception:
            for row in written:
                self.path(row).unlink(missing_ok=True)
            raise
        if written:
            c["workspace_version"] += 1
        return [dict(row) for row in written]

    def archive(self, c, portable=False):
        output = io.BytesIO()
        size = 0
        with zipfile.ZipFile(output, "w") as z:
            if portable:
                manifest = {k: c[k] for k in ("model", "metadata", "history")}
                manifest["plans"] = [{"text": p["text"], "revision": p["revision"]} for p in c["plans"]]
                manifest["format"] = 1
                records = encode(manifest).encode()
                clean_bytes(records)
                z.writestr("manifest.json", records)
            for row in self.db.sql("SELECT * FROM files WHERE cid=?", c["id"]):
                data = self.read(row)
                clean_bytes(data)
                size += len(data)
                require(size <= self.limits.max_expanded, 413, "export_limit", "Export exceeds limit.")
                z.writestr(("workspace/" if portable else "") + row["path"], data)
        return output.getvalue()

    def delete_conversation(self, c):
        cid = c["id"]
        source = self.db.workspace(cid).parent
        trash = self.db.root / ("trash-" + cid)
        with self.db.tx():
            self.db.sql("DELETE FROM conversations WHERE id=?", cid)
            if source.exists():
                os.replace(source, trash)
        if trash.exists():
            shutil.rmtree(trash)


def fixture_png():
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", 1024, 1024, 8, 2, 0, 0, 0)
    pixels = (b"\0" + b"\x38\x78\xa0" * 1024) * 1024
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(pixels))
        + chunk(b"IEND", b"")
    )


def validate_image(encoded, size, limits, fixture=False):
    try:
        require(
            isinstance(encoded, str) and len(encoded) <= 4 * ((limits.max_image + 2) // 3),
            502,
            "invalid_image",
            "Invalid image length.",
        )
        raw = base64.b64decode(encoded, validate=True)
        if fixture and raw == fixture_png():
            return raw, {"source": [1024, 1024], "normalized": False}
        from PIL import Image

        if len(raw) > limits.max_image:
            raise ValueError
        with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP"]) as test:
            w, h = test.size
            if w * h > limits.max_pixels or getattr(test, "n_frames", 1) != 1:
                raise ValueError
            test.verify()
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            resize = size == "1024x1024" and img.size != (1024, 1024)
            # Normalize to a fresh opaque PNG. Strip untrusted profiles and metadata.
            if resize or img.format != "PNG" or img.mode != "RGB" or img.info:
                canvas = Image.new("RGB", (1024, 1024) if resize else (w, h), "white")
                img = img.convert("RGBA")
                if resize:
                    ratio = min(1024 / w, 1024 / h)
                    img = img.resize(
                        (max(1, round(w * ratio)), max(1, round(h * ratio))), Image.Resampling.LANCZOS
                    )
                canvas.paste(img, ((canvas.width - img.width) // 2, (canvas.height - img.height) // 2), img)
                out = io.BytesIO()
                canvas.save(out, format="PNG")
                raw = out.getvalue()
            if len(raw) > limits.max_image:
                raise ValueError
        return raw, {"source": [w, h], "normalized": resize}
    except Fault:
        raise
    except Exception:
        raise Fault(502, "invalid_image", "No valid image from this run.") from None
