"""Portable management client. Only submits requests to a configured HTTPS origin."""

import argparse
import json
import os
import ssl
import sys
import uuid
from pathlib import Path

import httpx

from .profiles import Profiles, account, valid


def client(profile=None):
    profile = profile or os.getenv("HARNESS_PROFILE")
    connection = Profiles().connection(profile)
    base = connection["base"]
    key = None if profile else os.getenv("HARNESS_API_KEY")
    if not key:
        import keyring

        key = keyring.get_password("Harness API", account(profile, base))
    if not key:
        raise SystemExit("Run harness-client credentials for this connection.")
    ctx = ssl.create_default_context(cafile=connection.get("ca"))
    if connection.get("cert"):
        ctx.load_cert_chain(connection["cert"], connection["private_key"])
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
    p.add_argument("--profile", default=os.getenv("HARNESS_PROFILE"))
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
        "steering",
        "cancel",
        "pause",
        "resume",
        "run",
        "recovery",
        "approve",
        "reject",
        "export",
        "archive",
        "inspect",
        "watch",
        "ack",
        "revoke-grants",
        "imported",
        "download",
    ):
        q = sub.add_parser(cmd)
        q.add_argument("id")
        if cmd in ("download", "export", "archive"):
            q.add_argument("--output", required=True)
        if cmd in ("approve", "reject"):
            q.add_argument("plan")
            q.add_argument("--interaction", required=cmd == "reject")
            q.add_argument("--digest", required=cmd == "reject")
            q.add_argument("--key", required=cmd == "reject")
        if cmd in ("events", "steering"):
            q.add_argument("--run-id")
        if cmd == "resume":
            q.add_argument("--side-effects-reconciled", action="store_true")
            q.add_argument("--workspace-digest")
        if cmd == "events":
            q.add_argument("--after", type=int, default=0)
    for cmd in ("chat", "plan", "goal", "answer", "decide", "attach", "steer"):
        q = sub.add_parser(cmd)
        q.add_argument("id")
        q.add_argument("input")
        if cmd == "steer":
            q.add_argument("--turn", required=True)
            q.add_argument("--key", required=True)
        if cmd in ("chat", "plan", "goal"):
            q.add_argument("--model")
        if cmd == "attach":
            fmt = q.add_mutually_exclusive_group()
            fmt.add_argument("--extract", action="store_true")
            fmt.add_argument("--text", action="store_true")
        if cmd == "decide":
            q.add_argument("--digest", required=True)
    sub.add_parser("dashboard").add_argument("operation", nargs="?", choices=["pair"])
    sub.add_parser("credentials")
    sub.add_parser("upload").add_argument("file", type=Path)
    sub.add_parser("import").add_argument("file", type=Path)
    sub.add_parser("profiles")
    sub.add_parser("bookmarks")
    profile = sub.add_parser("profile")
    profile.add_argument("name")
    profile.add_argument("url")
    for field in ("ca", "cert", "private-key"):
        profile.add_argument("--" + field)
    bookmark = sub.add_parser("bookmark")
    bookmark.add_argument("name")
    bookmark.add_argument("id")
    args = p.parse_args()
    cmd = args.command
    saved = Profiles()
    if cmd == "profile":
        return saved.add(args)
    if cmd in ("profiles", "bookmarks"):
        print(
            json.dumps(
                saved.data["profiles"] if cmd == "profiles" else saved.aliases(args.profile), indent=2
            )
        )
        return
    if cmd == "dashboard":
        with client(args.profile) as api:
            if args.operation == "pair":
                if not sys.stdout.isatty():
                    raise SystemExit("Use a private interactive terminal for pairing.")
                r = api.post("harness/dashboard/pair")
                if not r.is_success:
                    raise SystemExit(r.json()["error"]["message"])
                print(
                    f"Open {api.base_url.copy_with(path='/dashboard')} and enter {r.json()['code']} within five minutes."
                )
            else:
                from .terminal import Dashboard

                Dashboard(api, show_pairing=sys.stdin.isatty() and sys.stdout.isatty()).run()
        return
    if cmd == "credentials":
        import getpass

        import keyring

        from .security import TOKEN

        base = saved.connection(args.profile)["base"]
        secret = getpass.getpass("Harness API key: ")
        if not TOKEN.fullmatch(secret):
            p.error("Invalid key format")
        keyring.set_password("Harness API", account(args.profile, base), secret)
        return
    resource = getattr(args, "id", "")
    if resource.startswith("@"):
        resource = saved.aliases(args.profile).get(resource[1:])
        if not resource:
            p.error("Unknown bookmark for this connection")
    if resource and not resource.replace("_", "").replace("-", "").isalnum():
        p.error("Invalid resource ID")
    if cmd == "bookmark":
        saved.aliases(args.profile)[valid(args.name)] = resource
        return saved.save()
    ext = "harness/conversations/" + resource
    path = {
        "models": "models",
        "imported": ext + "/imported",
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
    with client(args.profile) as api:
        api.headers["Idempotency-Key"] = str(uuid.uuid4())
        if cmd in path:
            r = api.get(path[cmd])
        elif cmd == "watch":
            import time

            previous = None
            while True:
                r = api.get("harness/runs/" + resource)
                if not r.is_success:
                    break
                state = r.json()
                if state != previous:
                    print(json.dumps(state, indent=2), flush=True)
                    previous = state
                if state["status"] not in ("queued", "running"):
                    return
                time.sleep(1)
        elif cmd == "import":
            with args.file.open("rb") as stream:
                r = api.post(
                    "harness/conversations/import",
                    content=stream,
                    headers={"content-type": "application/zip"},
                )
        elif cmd == "inspect":
            r = api.post("harness/files/" + resource + "/inspect")
        elif cmd == "ack":
            r = api.post("harness/interactions/" + resource + "/ack")
        elif cmd == "revoke-grants":
            r = api.delete(ext + "/grants")
        elif cmd == "steer":
            r = api.post(
                "harness/runs/" + resource + "/steer",
                json={"message": args.input},
                headers={"X-Harness-Turn-Id": args.turn, "Idempotency-Key": args.key},
            )
        elif cmd == "steering":
            r = api.get(ext + "/steering", params={"run_id": args.run_id} if args.run_id else {})
        elif cmd == "events":
            params = {"after": args.after}
            if args.run_id:
                params["run_id"] = args.run_id
            with api.stream("GET", ext + "/events", params=params) as stream:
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
            r = api.post(
                ext + "/attachments",
                json={"file_id": args.input, "extract": args.extract, "text": args.text},
            )
        elif cmd in ("start", "stop", "restart"):
            r = api.post("harness/sessions/" + resource + "/" + cmd)
        elif cmd in ("pause", "cancel", "resume"):
            payload = {"side_effects_reconciled": args.side_effects_reconciled} if cmd == "resume" else {}
            if cmd == "resume" and args.workspace_digest:
                payload["workspace_digest"] = args.workspace_digest
            r = api.post("harness/runs/" + resource + "/" + cmd, json=payload)
        elif cmd in ("export", "archive"):
            r = api.post(ext + "/" + cmd)
        elif cmd in ("approve", "reject"):
            pid, revision = args.plan.split("@")
            valid(pid)
            payload = dict(conversation_id=resource, revision=int(revision))
            if args.interaction or args.digest or args.key:
                if not (args.interaction and args.digest and args.key):
                    p.error("Provide --interaction, --digest and --key together for a revision decision")
                payload.update(interaction_id=args.interaction, revision_digest=args.digest)
                api.headers["Idempotency-Key"] = args.key
            r = api.post("harness/plans/" + pid + "/" + cmd, json=payload)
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
        if cmd in ("download", "export", "archive"):
            with open(args.output, "xb") as stream:
                stream.write(r.content)
        else:
            print(json.dumps(r.json(), indent=2))


if __name__ == "__main__":
    main()
