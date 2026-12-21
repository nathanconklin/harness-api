#!/usr/bin/python3 -I
"""Trusted Linux controller launcher for a provisioned Codex profile.

The dedicated profile contains only the official login and the provider-only
HTTPS CONNECT proxy socket. Agent commands run in an unrelated namespace.
"""

import json
import os
import resource
import stat
import sys
from pathlib import Path

# Runs inside the controller's private namespaces with no external interfaces.
# The provider proxy must independently enforce provider host and port policy.
INNER = r"""
import asyncio,json,os,sys

async def copy(reader, writer):
    try:
        while chunk:=await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    finally:
        writer.close()

async def client(reader,writer):
    remote,out=await asyncio.open_unix_connection("/provider.sock")
    await asyncio.gather(copy(reader,out),copy(remote,writer),return_exceptions=True)

async def main():
    server=await asyncio.start_server(client,"127.0.0.1",8164)
    process=await asyncio.create_subprocess_exec("/bin/codex",*sys.argv[3:],stdout=asyncio.subprocess.PIPE)
    print(json.dumps(dict(sandbox_ready=True,profile=sys.argv[1],access=sys.argv[2])),flush=True)
    while chunk:=await process.stdout.read(65536):
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
    server.close()
    sys.exit(await process.wait())

asyncio.run(main())
"""


def main():
    if sys.argv[1] != "--policy" or sys.argv[3] != "--":
        raise SystemExit(2)
    config = json.loads(sys.argv[2])
    if config["provider"] != "codex" or sys.argv[5:] != ["app-server"]:
        raise SystemExit(2)
    profile = Path(config["credential_ref"])
    login = profile / "auth.json"
    proxy = profile / "provider.sock"
    if (
        not profile.is_absolute()
        or profile.stat().st_mode & 0o077
        or not login.is_file()
        or login.stat().st_mode & 0o077
        or not stat.S_ISSOCK(proxy.stat().st_mode)
    ):
        raise SystemExit(3)
    home = Path(config["session_home"])
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if home.is_symlink() or (home / "config.toml").exists():
        raise SystemExit(4)
    maximum = config["memory_mib"] * 1024**2
    resource.setrlimit(resource.RLIMIT_AS, (maximum, maximum))
    resource.setrlimit(resource.RLIMIT_FSIZE, (config["max_workspace"], config["max_workspace"]))
    # The controller gets an empty working directory. No project configuration,
    # arbitrary MCP server, credential-bearing shell, or shared user home.
    cmd = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--new-session",
        "--die-with-parent",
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
        "/workspace",
        "--chdir",
        "/workspace",
        "--dir",
        "/private",
        "--ro-bind",
        sys.argv[4],
        "/bin/codex",
        "--ro-bind",
        "/usr/bin/python3",
        "/bin/python3",
        "--ro-bind",
        "/usr/lib",
        "/usr/lib",
        "--symlink",
        "usr/lib",
        "/lib",
        "--ro-bind",
        "/etc/ssl/certs",
        "/etc/ssl/certs",
        "--bind",
        str(home),
        "/private/codex",
        "--ro-bind",
        str(login),
        "/private/codex/auth.json",
        "--ro-bind",
        str(proxy),
        "/provider.sock",
        "--setenv",
        "HOME",
        "/private",
        "--setenv",
        "CODEX_HOME",
        "/private/codex",
        "--setenv",
        "PATH",
        "/bin",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "HTTPS_PROXY",
        "http://127.0.0.1:8164",
    ]
    if Path("/usr/lib64").exists():
        cmd += ["--ro-bind", "/usr/lib64", "/usr/lib64", "--symlink", "usr/lib64", "/lib64"]
    cmd += ["--", "/bin/python3", "-I", "-c", INNER, config["profile"], config["access"]]
    for feature in ("shell_tool", "apps", "plugins", "memories", "request_permissions_tool"):
        cmd += ["--disable", feature]
    cmd += ["-c", 'web_search="disabled"', "-c", 'cli_auth_credentials_store="file"', "app-server"]
    os.execv(cmd[0], cmd)


if __name__ == "__main__":
    main()
