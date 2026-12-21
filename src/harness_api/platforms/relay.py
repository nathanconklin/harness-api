"""Manage only the CONNECT listener created for this foreground session."""

import asyncio
import contextlib
import os
import socket
import stat
import sys
from pathlib import Path

from ..common import Fault, require
from .wsl import require_native


def credential_profile(cfg):
    profile = Path(cfg.harnesses["codex"].credential_ref)
    login = profile / "auth.json"
    require_native(profile.resolve())
    require(
        not profile.resolve().is_relative_to(cfg.data_root),
        503,
        "unsafe_login",
        "Keep the provider login outside the server data root.",
    )
    message = "Use an authorized Codex login in a private WSL profile (0700) with auth.json (0600)."
    require(profile.is_absolute() and profile.is_dir() and login.is_file(), 503, "login_required", message)
    for path in (profile, login):
        info = path.lstat()
        require(
            not path.is_symlink() and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            503,
            "unsafe_login",
            message,
        )
    require(login.stat().st_size > 0, 503, "login_required", message)
    return profile


def unlink_owned(path, original):
    with contextlib.suppress(FileNotFoundError):
        if os.path.samestat(path.lstat(), original):
            path.unlink()


async def running(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    require(
        stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
        503,
        "unsafe_relay",
        "Inspect the existing provider.sock in the private Codex profile.",
    )
    try:
        async with asyncio.timeout(3):
            _, writer = await asyncio.open_unix_connection(str(path))
    except TimeoutError:
        raise Fault(
            504, "relay_timeout", "The private Codex relay did not accept a connection within 3s."
        ) from None
    except ConnectionRefusedError:
        # An interrupted prior launch may have left a dead socket.
        unlink_owned(path, info)
        return False
    writer.close()
    await writer.wait_closed()
    return True


@contextlib.asynccontextmanager
async def provider_relay(profile):
    path = profile / "provider.sock"
    if await running(path):
        yield None
        return
    script = Path(sys.prefix) / "share/harness-api/provider-proxy.py"
    require(script.is_file(), 503, "missing_relay", "Reinstall Harness API to restore the provider relay.")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(path))
        original = path.lstat()
        try:
            sock.listen()
            fd = sock.fileno()
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                str(script),
                str(profile),
                "--listen-fd",
                str(fd),
                pass_fds=(fd,),
                env={"PATH": "/usr/bin:/bin"},
                start_new_session=True,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            sock.close()
            try:
                yield process
                if process.returncode is not None:
                    raise Fault(503, "relay_stopped", "The Codex provider relay stopped unexpectedly.")
            finally:
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), 3)
                    except TimeoutError:
                        with contextlib.suppress(ProcessLookupError):
                            process.kill()
                        await process.wait()
        finally:
            unlink_owned(path, original)
