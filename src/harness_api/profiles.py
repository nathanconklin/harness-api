"""Client settings are separate from server configuration and never contain bearer keys."""

import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from .config import home
from .storage import atomic


def origin(value):
    value = value.rstrip("/")
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.path != "/v1"
        or url.query
        or url.fragment
        or url.username is not None
        or any(c.isspace() or c == "\\" for c in value)
    ):
        raise SystemExit("Use an HTTPS base URL ending in /v1 without credentials.")
    return value


def valid(label):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", label):
        raise SystemExit("Use 1–64 letters, digits, hyphens and underscores for a name.")
    return label


class Profiles:
    def __init__(self):
        self.path = home() / "client.json"
        self.data = (
            json.loads(self.path.read_text(encoding="utf-8"))
            if self.path.is_file()
            else {"profiles": {}, "bookmarks": {}}
        )

    def save(self):
        atomic(self.path, json.dumps(self.data, sort_keys=True).encode())

    def add(self, args):
        entry = {"base": origin(args.url)}
        if bool(args.cert) != bool(args.private_key):
            raise SystemExit("Provide both --cert and --private-key.")
        for field in ("ca", "cert", "private_key"):
            if value := getattr(args, field):
                entry[field] = str(Path(value).expanduser().resolve(strict=True))
        self.data["profiles"][valid(args.name)] = entry
        self.save()

    def connection(self, name):
        if name:
            item = self.data["profiles"].get(valid(name))
            if not item:
                raise SystemExit("Unknown connection profile.")
            return {**item, "base": origin(item["base"])}
        return {k: os.getenv("HARNESS_" + k.upper()) for k in ("ca", "cert", "private_key")} | {
            "base": origin(os.getenv("HARNESS_BASE_URL", ""))
        }

    def aliases(self, name):
        return self.data["bookmarks"].setdefault(account(name, self.connection(name)["base"]), {})


def account(name, base):
    return name + "@" + base if name else base
