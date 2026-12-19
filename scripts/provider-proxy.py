#!/usr/bin/python3 -I
"""Standalone local CONNECT relay for one private Codex credential profile."""

import argparse
import asyncio
import ipaddress
import os
import socket
from pathlib import Path

ALLOWED = {"chatgpt.com", "api.openai.com", "auth.openai.com"}


async def pump(reader, writer):
    try:
        while block := await reader.read(65536):
            writer.write(block)
            await writer.drain()
    finally:
        writer.close()


async def relay(reader, writer):
    try:
        async with asyncio.timeout(15):
            first = (await reader.readline()).decode("ascii").strip().split()
            if (
                len(first) != 3
                or first[0] != "CONNECT"
                or first[1] not in {host + ":443" for host in ALLOWED}
            ):
                return
            host = first[1][:-4]
            for _ in range(40):
                if await reader.readline() == b"\r\n":
                    break
            else:
                return
            records = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            if not records or not all(ipaddress.ip_address(a[4][0]).is_global for a in records):
                return
            remote, out = await asyncio.open_connection(records[0][4][0], 443)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
        async with asyncio.timeout(7200):
            await asyncio.gather(pump(reader, out), pump(remote, writer), return_exceptions=True)
    except (OSError, TimeoutError, ValueError):
        pass
    finally:
        writer.close()


async def main(path):
    os.umask(0o077)
    if not path.is_absolute() or path.stat().st_mode & 0o077:
        raise SystemExit("Use a private absolute directory")
    server = await asyncio.start_unix_server(relay, path=path / "provider.sock", limit=8192)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("profile", type=Path)
    asyncio.run(main(parser.parse_args().profile))
