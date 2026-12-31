"""Rootless command sandbox. The caller must also have delegated cgroup controls."""

import asyncio
import contextlib
import os
import signal
import sys
from pathlib import Path

from ..common import Fault, require, uid
from ..security import check_content
from ..services.observations import observation, result


def command(workspace, argv, readonly):
    require(
        sys.platform == "linux"
        and isinstance(argv, list)
        and 0 < len(argv) <= 128
        and all(isinstance(a, str) and "\0" not in a for a in argv),
        400,
        "invalid_command",
        "Invalid argument array.",
    )
    check_content(argv)
    require(
        workspace.is_dir()
        and not workspace.is_symlink()
        and not workspace.resolve().is_relative_to("/mnt"),
        503,
        "storage_unavailable",
        "Use native storage.",
    )
    # An empty mount namespace. No /init, /run/WSL, interop variables, home, host
    # configuration, service environment or provider login is inherited.
    args = [
        "/usr/bin/bwrap",
        "--unshare-all",
        # --unshare-all only tries a user namespace. --disable-userns requires one.
        "--unshare-user",
        "--die-with-parent",
        "--new-session",
        "--disable-userns",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/home/worker",
        "--setenv",
        "HOME",
        "/home/worker",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "TMPDIR",
        "/tmp",
    ]
    for path in ("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/share"):
        if Path(path).exists():
            args += ["--ro-bind", path, path]
    for name in ("bin", "lib", "lib64"):
        if Path("/usr", name).exists():
            args += ["--symlink", "usr/" + name, "/" + name]
    args += [
        "--ro-bind" if readonly else "--bind",
        str(workspace),
        "/workspace",
        "--chdir",
        "/workspace",
        "--",
        *argv,
    ]
    return args


_LIMIT_SEARCH_DATA = """
import os, resource, sys
limit = resource.RLIMIT_DATA
cap = min(n for n in (*resource.getrlimit(limit), int(sys.argv[1])) if n >= 0)
resource.setrlimit(limit, (cap, cap))
os.execv(sys.argv[2], sys.argv[2:])
"""


class Group:
    def __init__(self, cfg):
        relative = Path("/proc/self/cgroup").read_text().strip().split("::")[-1].lstrip("/")
        parent = Path("/sys/fs/cgroup") / relative
        # A systemd service with DelegateSubgroup runs in a leaf. Put bounded
        # children beside that leaf, never inside a populated cgroup.
        delegated = parent.name == "harness-supervisor"
        if delegated:
            parent = parent.parent
        self.root = parent / uid("harness")
        try:
            if delegated:
                (parent / "cgroup.subtree_control").write_text("+cpu +memory +pids")
            self.root.mkdir()
            for name, value in {
                "memory.max": cfg.memory_mib * 1024**2,
                "pids.max": cfg.processes,
                "cpu.max": f"{cfg.cpu_cores * 100000} 100000",
            }.items():
                path = self.root / name
                if not path.exists():
                    raise OSError("missing controller")
                path.write_text(str(value))
        except OSError:
            with contextlib.suppress(OSError):
                self.root.rmdir()
            raise Fault(
                503, "cgroup_unavailable", "Delegate memory, CPU and PID controllers to the supervisor."
            ) from None

    def memory_current(self):
        """Current cgroup charge in bytes. A worker may exit during sampling."""
        try:
            value = int((self.root / "memory.current").read_text())
            return value if value >= 0 else None
        except (ValueError, OSError):
            return None

    def confine_search(self, memory_mib, args):
        """Verify the real memory ceiling before allowing V8 address reservations."""
        try:
            swap = self.root / "memory.swap.max"
            swap.write_text("0")
            if (
                int(swap.read_text()) != 0
                or int((self.root / "memory.max").read_text()) != memory_mib * 1024**2
            ):
                raise ValueError("memory limits did not take effect")
        except (OSError, ValueError):
            raise Fault(503, "cgroup_unavailable", "Cannot confirm search worker memory limits.") from None
        return [sys.executable, "-I", "-c", _LIMIT_SEARCH_DATA, str(memory_mib * 1024**2), *args]

    def wrap(self, args):
        """Enter the bounded group before executing the controller or a project command."""
        return [
            sys.executable,
            "-I",
            "-c",
            "import sys,os,pathlib; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); os.execv(sys.argv[2],sys.argv[2:])",
            str(self.root / "cgroup.procs"),
            *args,
        ]

    def close(self):
        (self.root / "cgroup.kill").write_text("1")
        with contextlib.suppress(OSError):
            self.root.rmdir()


def sandbox_message(output):
    # A command can also print a line starting with "bwrap:". Never forward raw
    # process output or host paths through the API.
    if output.startswith("bwrap: --disable-userns requires --unshare-user"):
        return "Bubblewrap requires --unshare-user with --disable-userns. Update the installed launcher."
    if output.startswith("bwrap: loopback:"):
        return "Bubblewrap could not configure isolated loopback. Check WSL network namespace permissions."
    if output.startswith(("bwrap: Creating new namespace failed", "bwrap: No permissions to create")):
        return "Bubblewrap could not create a namespace. Check WSL user namespace support and permissions."
    if output.startswith("bwrap: Unknown option"):
        return "The installed Bubblewrap lacks a required option. Check /usr/bin/bwrap --version."
    return (
        "Bubblewrap failed to start the sandbox. Check the WSL isolation requirements in docs/isolation.md."
    )


async def execute(cfg, workspace, argv, readonly):
    with observation(argv, readonly) as observed:
        return await _execute(cfg, workspace, argv, readonly, observed)


async def _execute(cfg, workspace, argv, readonly, observed):
    args = command(workspace, argv, readonly)
    group = Group(cfg.isolation)
    proc = None
    try:
        # The helper joins the bounded group before exec. It never runs untrusted
        # input outside bwrap, even if cgroup enrollment fails.
        proc = await asyncio.create_subprocess_exec(
            *group.wrap(args),
            env={"PATH": "/usr/bin:/bin"},
            cwd="/",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        if observed:
            observed[0]()
        async with asyncio.timeout(cfg.limits.tool):
            chunks = bytearray()
            while chunk := await proc.stdout.read(65536):
                chunks.extend(chunk)
                require(len(chunks) <= 1024**2, 413, "output_limit", "Tool output limit exceeded.")
            status = await proc.wait()
            text = chunks.decode(errors="replace")
            if status and text.startswith("bwrap:"):
                raise Fault(503, "sandbox_error", sandbox_message(text))
            check_content(text)
            result(observed, status, text)
            return {"exit_code": status, "output": text}
    finally:
        group.close()
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
