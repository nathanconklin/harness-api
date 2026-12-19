"""Expose a single registered public text reference only after an exact approval."""

import re
import stat

from ..common import Fault, digest, require
from ..security import check_content
from .files import read_file, safe


def describe(cfg, label):
    registered = cfg.isolation.approved_read_mounts
    require(
        isinstance(label, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", label) and label in registered,
        403,
        "reference_denied",
        "Unknown reference.",
    )
    path = registered[label]
    forbidden = [
        cfg.data_root,
        cfg.runtime_root,
        cfg.project_root,
        cfg.verifier_secret,
        cfg.server.private_key,
        cfg.server.certificate,
        cfg.server.client_ca,
        cfg.internet.private_key,
        cfg.internet.certificate,
        cfg.internet.client_ca,
        cfg.internet.client_crl,
    ]
    forbidden.extend(h.credential_ref for h in cfg.harnesses.values() if h.credential_ref.startswith("/"))
    require(
        path.is_absolute()
        and path.resolve() == path
        and not any(path.is_relative_to(p) for p in forbidden if p)
        and path.suffix.lower() in (".txt", ".md", ".json", ".csv"),
        403,
        "reference_denied",
        "Reference outside public data policy.",
    )
    safe(path.name)
    try:
        entry = path.lstat()
    except OSError:
        raise Fault(409, "unavailable_reference", "Reference is unavailable.") from None
    require(
        stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1 and entry.st_size <= 65536,
        403,
        "reference_denied",
        "Require a single small public text file.",
    )
    identity = digest(
        [str(path), entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns]
    )
    return dict(
        type="read_reference", target=label, scope="read_only", version=identity, bytes=entry.st_size
    )


def read_approved(cfg, operation):
    def verify():
        require(
            describe(cfg, operation["target"]) == operation,
            409,
            "operation_changed",
            "Reference changed. Obtain a new approval.",
        )

    verify()
    raw = read_file(cfg.isolation.approved_read_mounts[operation["target"]], 65536)
    verify()
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise Fault(400, "invalid_reference", "Expected UTF-8 text.") from None
    check_content(text)
    return text
