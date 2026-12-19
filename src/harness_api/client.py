"""Portable management client. Only submits requests to a configured HTTPS origin."""

import argparse
import json
import os
import ssl
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx


def client():
    base = os.environ.get("HARNESS_BASE_URL", "").rstrip("/")
    target = urlsplit(base)
    key = os.environ.get("HARNESS_API_KEY")
    if not key and base:
        import keyring

        key = keyring.get_password("Harness API", base)
    if (
        target.scheme != "https"
        or not target.hostname
        or target.path != "/v1"
        or target.query
        or target.fragment
        or target.username
        or not key
    ):
        raise SystemExit("Configure HARNESS_BASE_URL (https://host/v1) and HARNESS_API_KEY.")
    ctx = ssl.create_default_context(cafile=os.environ.get("HARNESS_CA"))
    if os.getenv("HARNESS_CERT"):
        ctx.load_cert_chain(os.environ["HARNESS_CERT"], os.environ["HARNESS_PRIVATE_KEY"])
    return httpx.Client(
        base_url=base + "/",
        headers={"Authorization": "Bearer " + key},
        verify=ctx,
        timeout=620,
        trust_env=False,
        follow_redirects=False,
    )


def main():
    p = argparse.ArgumentParser(prog="harness-client")
    sub = p.add_subparsers(dest="command", required=True)
    for cmd in ("models", "conversations", "sessions", "create"):
        sub.add_parser(cmd)
    for cmd in (
        "show",
        "session",
        "start",
        "stop",
        "restart",
        "questions",
        "files",
        "events",
        "cancel",
        "pause",
        "resume",
        "run",
        "recovery",
        "approve",
        "export",
        "download",
    ):
        q = sub.add_parser(cmd)
        q.add_argument("id")
        if cmd in ("download", "export"):
            q.add_argument("--output", required=True)
        if cmd == "approve":
            q.add_argument("plan")
        if cmd == "resume":
            q.add_argument("--side-effects-reconciled", action="store_true")
            q.add_argument("--workspace-digest")
        if cmd == "events":
            q.add_argument("--after", type=int, default=0)
    for cmd in ("chat", "plan", "goal", "answer", "decide", "attach"):
        q = sub.add_parser(cmd)
        q.add_argument("id")
        q.add_argument("input")
        if cmd in ("chat", "plan", "goal"):
            q.add_argument("--model")
        if cmd == "attach":
            q.add_argument("--extract", action="store_true")
        if cmd == "decide":
            q.add_argument("--digest", required=True)
    sub.add_parser("credentials")
    sub.add_parser("upload").add_argument("file", type=Path)
    args = p.parse_args()
    cmd = args.command
    if cmd == "credentials":
        import getpass

        import keyring

        from .security import TOKEN

        base = os.environ.get("HARNESS_BASE_URL", "").rstrip("/")
        if not base.startswith("https://") or not base.endswith("/v1"):
            p.error("Set HARNESS_BASE_URL")
        secret = getpass.getpass("Harness API key: ")
        if not TOKEN.fullmatch(secret):
            p.error("Invalid key format")
        keyring.set_password("Harness API", base, secret)
        return
    resource = getattr(args, "id", "")
    if resource and not resource.replace("_", "").replace("-", "").isalnum():
        p.error("Invalid resource ID")
    ext = "harness/conversations/" + resource
    path = {
        "models": "models",
        "conversations": "harness/conversations",
        "sessions": "harness/sessions",
        "show": "conversations/" + resource + "/items?order=asc",
        "questions": ext + "/interactions",
        "files": ext + "/files",
        "run": "harness/runs/" + resource,
        "recovery": "harness/runs/" + resource + "/recovery",
        "download": "files/" + resource + "/content",
        "session": "harness/sessions/" + resource,
    }
    with client() as api:
        api.headers["Idempotency-Key"] = str(uuid.uuid4())
        if cmd in path:
            r = api.get(path[cmd])
        elif cmd == "events":
            with api.stream("GET", ext + "/events", params={"after": args.after}) as stream:
                stream.raise_for_status()
                for line in stream.iter_lines():
                    print(line, flush=True)
            return
        elif cmd == "create":
            r = api.post("conversations", json={})
        elif cmd == "upload":
            with args.file.open("rb") as f:
                r = api.post("files", files={"file": (args.file.name, f)}, data={"purpose": "user_data"})
        elif cmd == "attach":
            r = api.post(ext + "/attachments", json={"file_id": args.input, "extract": args.extract})
        elif cmd in ("start", "stop", "restart"):
            r = api.post("harness/sessions/" + resource + "/" + cmd)
        elif cmd in ("pause", "cancel", "resume"):
            payload = {"side_effects_reconciled": args.side_effects_reconciled} if cmd == "resume" else {}
            if cmd == "resume" and args.workspace_digest:
                payload["workspace_digest"] = args.workspace_digest
            r = api.post("harness/runs/" + resource + "/" + cmd, json=payload)
        elif cmd == "export":
            r = api.post(ext + "/export")
        elif cmd == "approve":
            pid, revision = args.plan.split("@")
            r = api.post(
                "harness/plans/" + pid + "/approve",
                json=dict(conversation_id=resource, revision=int(revision)),
            )
        elif cmd == "answer":
            r = api.post(
                "harness/interactions/" + resource + "/answer", json={"answers": json.loads(args.input)}
            )
        elif cmd == "decide":
            r = api.post(
                "harness/interactions/" + resource + "/decision",
                json={"decision": args.input, "operation_digest": args.digest},
            )
        else:
            payload = {"input": args.input if cmd == "chat" else "/" + cmd + " " + args.input}
            if args.model:
                payload["model"] = args.model
            r = api.post(ext + "/runs", json=payload)
        if not r.is_success:
            raise SystemExit(f"HTTP {r.status_code}: {r.json()['error']['message']}")
        if cmd in ("download", "export"):
            with open(args.output, "xb") as stream:
                stream.write(r.content)
        else:
            print(json.dumps(r.json(), indent=2))


if __name__ == "__main__":
    main()
