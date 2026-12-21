"""Manage one portable client credential. Never load a project's .env into os.environ."""

import hmac
import os
import re
import stat

from .common import Fault, require
from .security import APP_POLICY, TOKEN, generate_key
from .storage import atomic

NAME = "HARNESS_API_KEY"
PREFIX = r"(?:\A\ufeff)?[ \t]*(?:export[ \t]+)?HARNESS_API_KEY"
ASSIGNMENT = re.compile(r"^" + PREFIX + r"\b[^\r\n]*", re.MULTILINE)
VALUE = re.compile(PREFIX + r"""[ \t]*=[ \t]*(['"]?)([^'"\s#]*)\1[ \t]*(?:#.*)?""")
MISMATCH = "Check the application key in .env or run harness-admin key setup-env for this installation."


def read_env(path):
    """Read only a single literal assignment. Preserve comments and other settings on rotation."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None, None
    require(
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 65536,
        400,
        "unsafe_env",
        "Use a regular, unlinked .env file up to 64 KiB.",
    )
    # Windows-mounted files inherit Windows ACLs even when WSL reports mode 0777.
    if os.name == "posix" and not re.match(r"^/mnt/[a-z]/", str(path)):
        require(
            info.st_uid == os.getuid() and not info.st_mode & 0o077,
            400,
            "unsafe_env",
            "Protect .env with mode 0600.",
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as f:
        require(
            os.path.samestat(info, os.fstat(f.fileno())), 409, "env_changed", "Retry after .env changes."
        )
        raw = f.read(65537)
    require(len(raw) <= 65536, 400, "unsafe_env", "Use a smaller .env file.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Fault(400, "invalid_env", "Use UTF-8 for .env.") from None
    lines = ASSIGNMENT.findall(text)
    if not lines:
        return text, None
    value = VALUE.fullmatch(lines[0])
    require(
        len(lines) == 1 and value and (not value[2] or TOKEN.fullmatch(value[2])),
        400,
        "invalid_env",
        "Expected one literal HARNESS_API_KEY in .env.",
    )
    return text, value[2] or None


def write_env(path, original, token):
    if original is None:
        # Exclusive creation prevents clobbering a concurrent installation's key.
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(f"{NAME}={token}\n".encode())
            f.flush()
            os.fsync(f.fileno())
        return
    line = ASSIGNMENT.search(original)
    if line:
        start, end = VALUE.fullmatch(line[0]).span(2)
        text = original[: line.start() + start] + token + original[line.start() + end :]
    else:
        newline = "\r\n" if "\r\n" in original else "\n"
        text = original + (newline if original and not original.endswith("\n") else "")
        text += f"{NAME}={token}{newline}"
    require(len(text.encode()) <= 65536, 400, "unsafe_env", "Use a smaller .env file.")
    atomic(path, text.encode(), prefix=".env.")


def binding(db):
    return db.sql(
        "SELECT k.* FROM keys k JOIN instance i ON i.value=k.id WHERE i.name='app_key' AND k.policy=?",
        APP_POLICY,
    ).fetchone()


def matches(auth, row, token):
    return bool(token and hmac.compare_digest(auth.mac(token), row["verifier"]))


def reveal(auth, owner):
    row = binding(auth.db)
    require(row and row["owner"] == owner, 403, "key_unavailable", "No application key for this owner.")
    _, token = read_env(auth.db.settings.project_root / ".env")
    require(matches(auth, row, token), 409, "key_mismatch", MISMATCH)
    auth.current(row["id"])
    return token


def setup(auth, owner, confirm, *, replace=False, rotate=False):
    """Bind a new installation, or explicitly replace its managed key. Never prompt under a DB lock."""
    db = auth.db
    path = db.settings.project_root / ".env"
    original, token = read_env(path)
    old = binding(db)
    if old:
        require(owner == old["owner"], 403, "wrong_owner", "The application key belongs to another owner.")
        if matches(auth, old, token):
            if not rotate:
                auth.current(old["id"])
                return
        else:
            require(
                (rotate and token is None) or (replace and token and not rotate),
                409,
                "key_mismatch",
                MISMATCH,
            )
    else:
        require(not rotate, 409, "key_missing", "Set up the application key before rotating it.")
    generate = rotate or not token
    if generate:
        token = generate_key()
    else:
        kid = TOKEN.fullmatch(token)[1]
        require(
            not db.sql("SELECT 1 FROM keys WHERE id=?", kid).fetchone(),
            409,
            "key_reused",
            "This key ID was already used. Supply a fresh application key.",
        )
        action = "Replace the registered application key with" if old else "Register"
        prompt = f"{action} .env key hapi_{kid[:6]}… for owner {owner}? Type yes to confirm"
        require(
            confirm(prompt).strip().lower() == "yes", 403, "declined", "Application key import declined."
        )
    with db.tx():
        require(
            binding(db) == old and read_env(path)[0] == original,
            409,
            "env_changed",
            "Application key changed during setup. Retry.",
        )
        kid = auth.register(token, owner, "application", APP_POLICY)
        if old:
            db.sql("UPDATE keys SET revoked=? WHERE id=? AND revoked IS NULL", db.clock.now(), old["id"])
            db.audit(old["id"], "key.revoked")
        db.sql("INSERT OR REPLACE INTO instance VALUES('app_key',?)", kid)
        if generate:
            write_env(path, original, token)


def rotate(auth):
    old = binding(auth.db)
    require(old, 409, "key_missing", "Set up the application key before rotating it.")
    setup(auth, old["owner"], None, rotate=True)
