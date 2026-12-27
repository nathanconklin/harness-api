import argparse
import asyncio
import json
import os
import re
import ssl
import sys

from . import application_key
from .adapters import Registry
from .app import create_app
from .backup import backup
from .common import Clock, Fault, found, require, uid
from .config import home, load_config
from .security import APP_POLICY, Auth, init_secret
from .services.local_dashboard import Enrollment, local_origin
from .storage import Store


def parser():
    p = argparse.ArgumentParser(prog="harness-admin")
    p.add_argument("--config", default=os.getenv("HARNESS_CONFIG", str(home() / "harness.yaml")))
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    sub.add_parser("doctor")
    probe = sub.add_parser("probe-cli", help="Test a pinned WSL Codex CLI in a disposable workspace")
    probe.add_argument("--live", action="store_true", required=True, help="Consume live Codex capacity")
    probe.add_argument("--image", action="store_true")
    probe.add_argument("--model")
    probe.add_argument("--effort")
    search = sub.add_parser(
        "qualify-search", help="Check one isolated native source mode and a disabled control"
    )
    search.add_argument("--live", action="store_true", required=True, help="Consume provider capacity")
    search.add_argument("--mode", choices=("cached", "live"), required=True)
    search.add_argument(
        "--run-mode",
        choices=("normal", "plan", "goal", "all"),
        default="normal",
        help="One mode uses two turns. All three share one disabled control and use four turns.",
    )
    search.add_argument("--model")
    search.add_argument("--effort")
    search.add_argument(
        "--expected-version", required=True, help="Independently checked public Python release"
    )
    search.add_argument("--expected-date", required=True, help="Independently checked ISO release date")
    sub.add_parser("validate")
    sub.add_parser("start", help="Run live Codex, HTTPS and both dashboards until the terminal quits")
    server = sub.add_parser("serve")
    server.add_argument("--simulate", action="store_true")
    server.add_argument(
        "--enroll-local-browser",
        action="store_true",
        help="Allow one localhost browser enrollment with terminal confirmation",
    )
    browsers = sub.add_parser("browser", help="Manage read-only local dashboard access").add_subparsers(
        dest="operation", required=True
    )
    browsers.add_parser("list")
    browsers.add_parser("revoke").add_argument("--browser-id", required=True)
    owner = sub.add_parser("owner").add_subparsers(dest="operation", required=True)
    owner.add_parser("create").add_argument("--name", required=True)
    owner.add_parser("list")
    keys = sub.add_parser("key").add_subparsers(dest="operation", required=True)
    keys.add_parser("setup-env", help="Register or generate the project .env application key").add_argument(
        "--owner", required=True
    )
    keys.add_parser("rotate-env", help="Replace the application key in .env and revoke its predecessor")
    issue = keys.add_parser("issue")
    issue.add_argument("--owner", required=True)
    issue.add_argument("--device", required=True)
    issue.add_argument("--policy", default="personal")
    issue.add_argument("--certificate-sha256")
    issue.add_argument("--days", type=int)
    issue.add_argument("--reveal-once", required=True, action="store_true")
    keys.add_parser("list")
    keys.add_parser("revoke").add_argument("--key-id", required=True)
    rotate = keys.add_parser("rotate")
    rotate.add_argument("--key-id", required=True)
    rotate.add_argument("--reveal-once", required=True, action="store_true")
    for name in ("backup", "restore"):
        cmd = sub.add_parser(name)
        cmd.add_argument("archive")
        cmd.add_argument("--key-file", required=True)
    return p


def provision(db, args):
    auth = Auth(db)
    if args.command == "browser":
        if args.operation == "list":
            rows = db.sql("""SELECT b.id,b.kid,k.owner,k.label,b.created,b.revoked
                      FROM dashboard_browsers b JOIN keys k ON k.id=b.kid ORDER BY b.created""")
            print(json.dumps([dict(row) for row in rows], indent=2))
        else:
            with db.tx():
                row = found(
                    db.sql(
                        "SELECT kid FROM dashboard_browsers WHERE id=? AND revoked IS NULL", args.browser_id
                    ).fetchone()
                )
                db.sql(
                    "UPDATE dashboard_browsers SET revoked=? WHERE id=?", db.clock.now(), args.browser_id
                )
                db.audit(row["kid"], "dashboard.revoke", args.browser_id)
            print("Local browser revoked.")
        return
    if args.command == "owner":
        if args.operation == "create":
            owner = uid("owner")
            db.sql("INSERT INTO owners VALUES(?,?)", owner, args.name)
            print(owner)
        else:
            print(json.dumps([dict(r) for r in db.sql("SELECT * FROM owners")]))
        return
    if args.operation == "list":
        print(
            json.dumps([dict(r) for r in db.sql("SELECT id,owner,label,policy,expires,revoked FROM keys")])
        )
        return
    if args.operation != "revoke":
        require(sys.stdout.isatty(), 400, "private_terminal", "Use an interactive private terminal.")
    if args.operation in ("setup-env", "rotate-env"):
        require(sys.stdin.isatty(), 400, "private_terminal", "Use an interactive private terminal.")
        if args.operation == "setup-env":
            application_key.setup(auth, args.owner, lambda prompt: input(prompt + " > "), replace=True)
            print("Application key registered for this installation.")
        else:
            application_key.rotate(auth)
            print(
                "Application key rotated in .env. Update clients and revoke the old key on other installations."
            )
        return
    with db.tx():
        if args.operation == "issue":
            cert = args.certificate_sha256
            require(cert is None or re.fullmatch("[0-9a-f]{64}", cert))
            require(args.days is None or args.days > 0)
            expires = db.clock.now() + args.days * 86400 if args.days else None
            token = auth.issue(args.owner, args.device, args.policy, expires, cert)
        else:
            old = found(db.sql("SELECT * FROM keys WHERE id=? AND revoked IS NULL", args.key_id).fetchone())
            require(
                args.operation == "revoke" or old["policy"] != APP_POLICY,
                400,
                "managed_key",
                "Use harness-admin key rotate-env for the application key.",
            )
            db.sql("UPDATE keys SET revoked=? WHERE id=?", db.clock.now(), args.key_id)
            db.audit(args.key_id, "key.revoked")
            if args.operation == "revoke":
                return
            token = auth.issue(
                old["owner"], old["label"], old["policy"], old["expires"], old["certificate"]
            )
    print(token)


async def confirm_browser(phrase):
    """Wait for the console without blocking request handling or shutdown."""
    print(f"\nBrowser verification phrase  {phrase}")
    print("Only approve if the phrase matches the one on your local dashboard.")
    print("Type yes within two minutes to grant read-only access. Press Enter to decline.", flush=True)
    try:
        if os.name == "nt":
            import msvcrt

            answer = ""
            while True:
                if msvcrt.kbhit():
                    char = msvcrt.getwche()
                    if char in ("\r", "\n"):
                        break
                    answer = answer[:-1] if char == "\b" else answer + char
                await asyncio.sleep(0.05)
        else:
            ready = asyncio.Event()
            loop = asyncio.get_running_loop()
            loop.add_reader(sys.stdin, ready.set)
            try:
                await ready.wait()
                answer = sys.stdin.readline()
            finally:
                loop.remove_reader(sys.stdin)
    except asyncio.CancelledError:
        print("Browser confirmation expired or cancelled.", flush=True)
        raise
    approved = answer.strip().lower() == "yes"
    print("Browser approved." if approved else "Browser declined.", flush=True)
    return approved


def prepare_enrollment(cfg):
    require(
        cfg.server.access != "internet" and "localhost" in cfg.server.trusted_hosts,
        400,
        "private_only",
        "Enrollment requires private access with localhost in trusted_hosts.",
    )
    require(
        sys.stdin.isatty() and sys.stdout.isatty(),
        400,
        "private_terminal",
        "Use an interactive private terminal.",
    )
    db = Store(cfg, Clock())
    try:
        authorized = []
        for row in db.sql(
            """SELECT k.id, o.name, k.label, k.policy FROM keys k JOIN owners o ON o.id=k.owner
                          WHERE k.revoked IS NULL AND (k.expires IS NULL OR k.expires>?) AND k.certificate IS NULL
                          ORDER BY o.name,k.created""",
            db.clock.now(),
        ):
            policy = cfg.key_policies.get(row["policy"])
            if policy and {"dashboard:read", "conversations:read"} <= policy.scopes:
                authorized.append(row)
        require(
            authorized,
            400,
            "no_dashboard_key",
            "Issue an active private key with dashboard:read and conversations:read before enrollment.",
        )
        print("Choose the account and device key that will determine dashboard visibility.")
        for index, row in enumerate(authorized, 1):
            print(f"{index}. {json.dumps(row['name'])} / {json.dumps(row['label'])} ({row['id']})")
        choice = "1" if len(authorized) == 1 else input("Device number > ").strip()
        require(
            choice.isascii()
            and choice.isdecimal()
            and len(choice) <= 8
            and 1 <= int(choice) <= len(authorized),
            400,
            "invalid_choice",
            "Choose a listed device number.",
        )
        kid = authorized[int(choice) - 1]["id"]
        Auth(db).current(kid).need("dashboard:read", "conversations:read")
        print(
            f"Read-only enrollment for device {kid}. Click Trust this browser within five minutes.",
            flush=True,
        )
        return Enrollment(kid, confirm_browser)
    finally:
        db.close()


def server_options(cfg):
    from .platforms.tls import PeerProtocol

    s = cfg.server
    require(
        s.certificate and s.private_key and s.certificate.is_file() and s.private_key.is_file(),
        400,
        "tls_required",
        "Provision an HTTPS certificate and private key.",
    )
    internet = s.access == "internet"
    return dict(
        host=s.bind,
        port=s.port,
        ssl_certfile=str(s.certificate),
        ssl_keyfile=str(s.private_key),
        ssl_ca_certs=str(s.client_ca) if internet else None,
        ssl_cert_reqs=ssl.CERT_REQUIRED if internet else ssl.CERT_NONE,
        http=PeerProtocol,
        ws="none",
        proxy_headers=False,
        timeout_graceful_shutdown=cfg.limits.shutdown,
        access_log=False,
        log_level=cfg.log_level.lower(),
    )


def serve(cfg, simulation, enroll_local_browser=False):
    import uvicorn

    require(
        cfg.server.access != "internet" and not cfg.internet.enabled,
        400,
        "launcher_required",
        "Use the reviewed internet section with ./start.sh or .\\start.ps1 and a private server.access.",
    )
    options = server_options(cfg)
    s = cfg.server
    enrollment = prepare_enrollment(cfg) if enroll_local_browser else None
    if s.access != "internet" and "localhost" in s.trusted_hosts:
        print(f"Dashboard  {local_origin(s)}/dashboard", flush=True)
    print(
        f"Harness API | {cfg.execution_profile} | {s.access} | idle {cfg.session_idle_timeout_seconds}s | simulation={simulation}"
    )
    uvicorn.run(create_app(cfg, simulation=simulation, enrollment=enrollment), **options)


def main():
    args = parser().parse_args()
    if os.name == "posix":
        os.umask(0o077)
    try:
        if args.command == "start":
            from .startup import start

            start(args.config)
            return
        cfg = load_config(args.config)
        if args.command == "validate":
            print("Valid configuration for", cfg.execution_profile)
        elif args.command == "qualify-search":
            from .search.qualification import qualify

            try:
                print(json.dumps(asyncio.run(qualify(cfg, args)), indent=2))
            except (TimeoutError, KeyError, TypeError, AttributeError) as exc:
                raise SystemExit(
                    "Search qualification failed. Check the pinned transport and provider."
                ) from exc
        elif args.command == "probe-cli":
            from .adapters.probe import probe

            try:
                print(json.dumps(asyncio.run(probe(cfg, args)), indent=2))
            except (KeyError, TypeError, AttributeError, ValueError) as exc:
                raise SystemExit("Check the private qualification report and pins before probing.") from exc
        elif args.command == "doctor":
            registry = Registry(cfg)
            from .search.native import NativeSearch

            search = NativeSearch(registry)
            print(
                json.dumps(
                    dict(
                        profile=cfg.execution_profile,
                        root=str(cfg.data_root),
                        qualified=list(registry.reports),
                        search=dict(
                            default=cfg.web_search.mode,
                            qualified=[
                                dict(
                                    model=name,
                                    effort=effort,
                                    mode=mode,
                                    run_mode=kind,
                                    evidence=vars(cap.evidence),
                                )
                                for name, model in (
                                    cfg.harnesses["codex"].models.items()
                                    if "codex" in cfg.harnesses
                                    else []
                                )
                                for effort in model.efforts
                                for mode in sorted(cfg.web_search.allowed_modes - {"disabled"})
                                for kind in sorted(cfg.web_search.allowed_run_modes)
                                if (
                                    cap := search.capabilities(
                                        "harness-api-codex", name, effort, kind, mode
                                    )
                                )
                            ],
                        ),
                        unavailable=registry.errors,
                    ),
                    indent=2,
                )
            )
        elif args.command in ("backup", "restore"):
            backup(cfg, args.archive, args.key_file, args.command == "restore")
        elif args.command == "serve":
            serve(cfg, args.simulate, args.enroll_local_browser)
        else:
            if args.command == "init":
                cfg.runtime_root.mkdir(parents=True, mode=0o700, exist_ok=True)
                init_secret(cfg.verifier_secret)
            db = Store(cfg, Clock())
            try:
                if args.command != "init":
                    provision(db, args)
                else:
                    print("Initialized protected storage.")
            finally:
                db.close()
    except (OSError, ValueError, Fault, RuntimeError, EOFError) as e:
        raise SystemExit(
            e.message
            if isinstance(e, Fault)
            else "Operation failed. Check configuration, private paths, credentials and service state."
        ) from None


if __name__ == "__main__":
    main()
