"""Check the backing mount as WSL can expose the same drive under several aliases."""

import re
from pathlib import Path


def filesystem(path, mountinfo=None):
    if mountinfo is None:
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    selected = None
    depth = -1
    for row in mountinfo.splitlines():
        left, right = row.split(" - ", 1)
        mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), left.split()[4]))
        if path.is_relative_to(mount) and len(mount.parts) >= depth:
            depth = len(mount.parts)
            selected = right.split()[0]
    return selected


def require_native(*paths):
    for path in paths:
        if path.is_relative_to("/mnt") or filesystem(path) not in {
            "ext4",
            "xfs",
            "btrfs",
            "tmpfs",
            "overlay",
        }:
            raise ValueError(
                "Use Linux storage outside shared or remote mounts for WSL runtime, data and secrets"
            )
