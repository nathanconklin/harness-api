"""Only fetch declared, immutable public dependencies. Never run install scripts."""

import asyncio
import hashlib
import ipaddress
import re
import socket
import ssl
from urllib.parse import urlsplit

import httpx

from ..common import require


def resolve_source(source, lock, package):
    require(
        isinstance(package, str)
        and re.fullmatch(r"[@a-zA-Z0-9./_-]{1,180}", package)
        and ".." not in package
        and not package.startswith("/")
    )
    record = lock.get(source, {}).get(package)
    require(isinstance(record, dict), 403, "undeclared", "Dependency is not declared.")
    sha = record.get("sha256", "")
    require(re.fullmatch(r"[0-9a-f]{64}", sha))
    if source == "github":
        rev = record.get("revision", "")
        require(re.fullmatch(r"[\w.-]+/[\w.-]+", package) and re.fullmatch("[a-f0-9]{40}", rev))
        return f"https://codeload.github.com/{package}/tar.gz/{rev}", sha
    version = record.get("version", "")
    require(re.fullmatch(r"[0-9][a-zA-Z0-9.-]{0,80}", version))
    if source == "npm":
        require(re.fullmatch(r"(@[\w.-]+/)?[\w.-]+", package))
        return "https://registry.npmjs.org/" + package + "/-/" + package.split("/")[
            -1
        ] + "-" + version + ".tgz", sha
    path = record.get("wheel", "")
    require(
        source == "pypi"
        and re.fullmatch(r"packages/[a-f0-9]{2}/[a-f0-9]{2}/[a-f0-9]{60}/[\w.+-]+\.whl", path)
    )
    return "https://files.pythonhosted.org/" + path, sha


async def fetch(cfg, lock, source, package):
    require(source in cfg.isolation.development_sources, 403, "source_denied", "Source is disabled.")
    url, sha = resolve_source(source, lock, package)
    target = urlsplit(url)
    addresses = await asyncio.get_running_loop().getaddrinfo(target.hostname, 443, type=socket.SOCK_STREAM)
    require(
        addresses and all(ipaddress.ip_address(a[4][0]).is_global for a in addresses),
        403,
        "address_denied",
        "Private or reserved network destination.",
    )
    address = addresses[0][4][0]
    # Dial the exact validated IP while verifying the original TLS hostname.
    pinned = httpx.URL(url).copy_with(host=address)
    async with httpx.AsyncClient(
        follow_redirects=False, trust_env=False, timeout=30, verify=ssl.create_default_context()
    ) as api:
        async with api.stream(
            "GET",
            pinned,
            headers={"host": target.hostname, "accept-encoding": "identity"},
            extensions={"sni_hostname": target.hostname},
        ) as response:
            require(response.status_code == 200, 502, "download_failed", "Dependency unavailable.")
            content = bytearray()
            async for chunk in response.aiter_raw():
                content.extend(chunk)
                require(
                    len(content) <= cfg.limits.max_upload, 413, "download_limit", "Download limit exceeded."
                )
    require(
        hashlib.sha256(content).hexdigest() == sha,
        409,
        "hash_mismatch",
        "Dependency integrity check failed.",
    )
    from .parsing import isolated

    await isolated(cfg, bytes(content))
    return sha, bytes(content)
