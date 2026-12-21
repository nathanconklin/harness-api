"""Collect one locally generated image after the matching Codex Stop hook."""

import asyncio
import base64
import stat
from uuid import UUID

from ..common import Fault, require
from ..services.files import read_file

SETTLE_SECONDS = 10.0
POLL_SECONDS = 0.2
PNG_END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"


def image_files(home, thread):
    require(str(UUID(thread)) == thread, 502, "invalid_session", "Expected a CLI session UUID.")
    folder = home / "generated_images" / thread
    for directory in (home, folder.parent, folder):
        require(
            not directory.is_symlink() and (not directory.exists() or directory.is_dir()),
            502,
            "invalid_image",
            "Invalid image directory.",
        )
    try:
        return {p.name: p for p in folder.iterdir() if p.suffix.lower() == ".png"}
    except FileNotFoundError:
        return {}
    except OSError:
        raise Fault(502, "invalid_image", "Cannot inspect the image directory.") from None


def fingerprint(path, maximum):
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= maximum,
        502,
        "invalid_image",
        "Unsafe or oversized generated image.",
    )
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


async def collect_image(home, thread, before, maximum, trace=None):
    """Wait for a stable, complete file. The caller's turn deadline remains in effect."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + SETTLE_SECONDS
    previous = None
    inspected = None
    folder = home / "generated_images" / thread
    while True:
        paths = image_files(home, thread)
        names = paths.keys() - before
        if trace:
            trace.image.update(
                directory_present=folder.is_dir(),
                prior_pngs=len(before),
                new_pngs=len(names),
                wait_ms=round((loop.time() - started) * 1000),
            )
        require(len(names) <= 1, 502, "image_ambiguous", "Multiple new PNGs in this Codex session.")
        if names:
            name = names.pop()
            path = paths[name]
            try:
                current = name, fingerprint(path, maximum)
                require(
                    previous is None or previous[0] == name,
                    502,
                    "image_ambiguous",
                    "Generated image selection changed.",
                )
                if previous == current and current != inspected:
                    inspected = current
                    raw = read_file(path, maximum)
                    if (
                        raw.startswith(b"\x89PNG\r\n\x1a\n")
                        and raw.endswith(PNG_END)
                        and current[1] == fingerprint(path, maximum)
                    ):
                        require(
                            image_files(home, thread).keys() - before == {name},
                            502,
                            "image_ambiguous",
                            "Generated image selection changed.",
                        )
                        return base64.b64encode(raw).decode()
                previous = current
            except (OSError, Fault) as exc:
                if isinstance(exc, Fault) and exc.status == 502:
                    raise
                raise Fault(502, "invalid_image", "Generated image changed during collection.") from None
        elif previous is not None:
            raise Fault(502, "invalid_image", "Generated image disappeared during collection.")
        left = deadline - loop.time()
        if left <= 0:
            if previous is not None:
                raise Fault(502, "invalid_image", "Generated PNG was incomplete or still changing.")
            if not folder.is_dir():
                raise Fault(
                    502, "image_directory_missing", "Codex created no image directory for this session."
                )
            raise Fault(502, "image_missing", "No new PNG appeared in this Codex session.")
        await asyncio.sleep(min(POLL_SECONDS, left))
