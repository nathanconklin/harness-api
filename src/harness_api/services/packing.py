import io
import re
import stat
import tarfile
import unicodedata
import zipfile
import zlib
from pathlib import PurePosixPath

from ..common import Fault, require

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


def unpack(data, limits):
    entries = {}
    names = set()
    total = 0
    prefixes = {}

    def check(name, size, isdir):
        nonlocal total
        total += size
        name = safe(name.rstrip("/") if isdir else name)
        require(name.casefold() not in names, 409, "collision", "Duplicate archive path.")
        names.add(name.casefold())
        for parent in PurePosixPath(name).parents:
            key = str(parent).casefold()
            require(
                prefixes.setdefault(key, str(parent)) == str(parent),
                409,
                "collision",
                "Case collision in archive.",
            )
        require(
            prefixes.setdefault(name.casefold(), name) == name,
            409,
            "collision",
            "Case collision in archive.",
        )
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
            with tarfile.open(fileobj=stream, mode="r:*") as archive:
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
        raise Fault(400, "bad_archive", "Expected a valid ZIP or TAR.") from None
    filenames = {key.casefold() for key in entries}
    for name in entries:
        require(
            not any(str(parent).casefold() in filenames for parent in PurePosixPath(name).parents),
            400,
            "collision",
            "A file shadows a directory.",
        )
    require(entries, 400, "empty_archive", "Archive contains no files.")
    return entries
