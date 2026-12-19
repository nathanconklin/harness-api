import argparse
import json
import os
import re
import ssl
import sys

from .adapters import Registry
from .app import create_app
from .backup import backup
from .common import Clock, Fault, found, require, uid
from .config import home, load_config
from .security import Auth, init_secret
from .storage import Store


def parser():
    p = argparse.ArgumentParser(prog="harness-admin")
    p.add_argument("--config", default=os.getenv("HARNESS_CONFIG", str(home() / "harness.yaml")))
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    sub.add_parser("doctor")
    sub.add_parser("validate")
    sub.add_parser("serve").add_argument("--simulate", action="store_true")
    owner = sub.add_parser("owner").add_subparsers(dest="operation", required=True)
    owner.add_parser("create").add_argument("--name", required=True)
    owner.add_parser("list")
    keys = sub.add_parser("key").add_subparsers(dest="operation", required=True)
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
    with db.tx():
        if args.operation == "issue":
            cert = args.certificate_sha256
            require(cert is None or re.fullmatch("[0-9a-f]{64}", cert))
            require(args.days is None or args.days > 0)
            expires = db.clock.now() + args.days * 86400 if args.days else None
            token = auth.issue(args.owner, args.device, args.policy, expires, cert)
        else:
            old = found(db.sql("SELECT * FROM keys WHERE id=? AND revoked IS NULL", args.key_id).fetchone())
            db.sql("UPDATE keys SET revoked=? WHERE id=?", db.clock.now(), args.key_id)
            db.audit(args.key_id, "key.revoked")
            if args.operation == "revoke":
                return
            token = auth.issue(
                old["owner"], old["label"], old["policy"], old["expires"], old["certificate"]
            )
    print(token)


def serve(cfg, simulation):
    import uvicorn

    from .platforms.tls import PeerProtocol

    s = cfg.server
    require(
        s.certificate and s.private_key and s.certificate.is_file() and s.private_key.is_file(),
        400,
        "tls_required",
        "Provision an HTTPS certificate and private key.",
    )
    internet = s.access == "internet"
    print(
        f"Harness API | {cfg.execution_profile} | {s.access} | idle {cfg.session_idle_timeout_seconds}s | simulation={simulation}"
    )
    uvicorn.run(
        create_app(cfg, simulation=simulation),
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


def main():
    args = parser().parse_args()
    if os.name == "posix":
        os.umask(0o077)
    try:
        cfg = load_config(args.config)
        if args.command == "validate":
            print("Valid configuration for", cfg.execution_profile)
        elif args.command == "doctor":
            registry = Registry(cfg)
            print(
                json.dumps(
                    dict(
                        profile=cfg.execution_profile,
                        root=str(cfg.data_root),
                        qualified=list(registry.reports),
                        unavailable=registry.errors,
                    ),
                    indent=2,
                )
            )
        elif args.command in ("backup", "restore"):
            backup(cfg, args.archive, args.key_file, args.command == "restore")
        elif args.command == "serve":
            serve(cfg, args.simulate)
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
    except (OSError, ValueError, Fault, RuntimeError) as e:
        raise SystemExit(
            e.message
            if isinstance(e, Fault)
            else "Operation failed. Check configuration, private paths, credentials and service state."
        ) from None


if __name__ == "__main__":
    main()
