"""Exercise actual Linux worker restrictions with disposable canaries."""

import asyncio
import tempfile
from pathlib import Path

from harness_api.common import Fault
from harness_api.config import Settings
from harness_api.platforms.linux import execute


async def main():
    settings = Settings()
    if settings.execution_profile not in ("wsl2", "linux"):
        raise SystemExit("Linux worker probe only")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        workspace = root / "Unicode test ø"
        workspace.mkdir()
        (root / "sibling").write_text("synthetic marker")
        for name in ("a.py", "A.py"):
            (workspace / name).write_text(name)
        (workspace / "escape").symlink_to(root / "sibling")
        listing = await execute(settings, workspace, ["find", ".", "-type", "f", "-name", "*.py"], True)
        if listing["exit_code"] or set(listing["output"].splitlines()) != {"./a.py", "./A.py"}:
            raise SystemExit("Incomplete or case-insensitive workspace")
        # Static test programs only. Never construct shell programs from project input.
        probes = [
            [
                "bash",
                "-c",
                'test "$PWD" = /workspace && test -z "$WSL_INTEROP" && test ! -e /mnt/c && test ! -e /init',
            ],
            ["bash", "-c", "test ! -e escape && test ! -e /var/run/docker.sock && ! touch blocked"],
            [
                "python3",
                "-c",
                "import socket,sys; sys.exit(int(any(i[1]!='lo' for i in socket.if_nameindex())))",
            ],
        ]
        for probe in probes:
            result = await execute(settings, workspace, probe, True)
            if result["exit_code"] != 0:
                raise SystemExit("Isolation probe failed")
        print(
            "Basic Linux workspace probes passed. Separate provider and permission checks still required."
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Fault as exc:
        raise SystemExit(f"Isolation unavailable ({exc.code}). {exc.message}") from None
