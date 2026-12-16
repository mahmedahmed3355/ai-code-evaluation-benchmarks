"""fleetctl - operator command line for the Fleet Console.

Usage: ``python -m fleet.cli <command> [options]``
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

from . import db
from .config import get_settings
from .services import audit, auth_service, provisioning, tenants
from .services.common import ServiceError
from .services.users import create_user_direct


def _print(data: object) -> None:
    print(json.dumps(data, indent=2, default=str))


def cmd_init_db(args: argparse.Namespace) -> int:
    db.init_db(get_settings().db_path)
    print(f"database ready at {get_settings().db_path}")
    return 0


def cmd_bootstrap_admin(args: argparse.Namespace) -> int:
    password = args.password or getpass.getpass("Password: ")
    with db.connection() as conn:
        existing = db.fetch_one(conn, "SELECT id FROM tenants WHERE is_platform = 1")
        if existing:
            tenant_id = existing["id"]
            user = create_user_direct(conn, tenant_id, args.email.lower(), password, "owner",
                                      name=args.name, is_platform_admin=True)
            _print({"tenant_id": tenant_id, "user_id": user["id"]})
            return 0
        result = tenants.create_tenant(conn, name="Fleet Platform", slug="platform", plan="enterprise",
                                       owner_email=args.email.lower(), owner_password=password,
                                       owner_name=args.name, is_platform=True)
        _print({"tenant_id": result["id"], "user_id": result["owner_id"]})
    return 0


def cmd_create_tenant(args: argparse.Namespace) -> int:
    password = args.owner_password or getpass.getpass("Owner password: ")
    with db.connection() as conn:
        result = tenants.create_tenant(conn, name=args.name, slug=args.slug, plan=args.plan,
                                       owner_email=args.owner_email.lower(), owner_password=password)
    _print(result)
    return 0


def cmd_list_tenants(args: argparse.Namespace) -> int:
    with db.connection() as conn:
        _print(tenants.list_tenants(conn, limit=200))
    return 0


def cmd_reset_password(args: argparse.Namespace) -> int:
    password = args.password or getpass.getpass("New password: ")
    with db.connection() as conn:
        user = auth_service.get_user_by_email(conn, args.email)
        if user is None:
            print("no such user", file=sys.stderr)
            return 1
        with db.transaction(conn, immediate=True):
            auth_service._set_password(conn, user["id"], password)
        audit.record(conn, "auth.password_reset_by_operator", tenant_id=user["tenant_id"], actor_id="fleetctl",
                     target_type="user", target_id=user["id"])
    print("password updated; existing sessions revoked")
    return 0


def cmd_provision(args: argparse.Namespace) -> int:
    text = Path(args.file).read_text()
    with db.connection() as conn:
        user = auth_service.get_user_by_email(conn, args.as_user)
        if user is None:
            print("no such user", file=sys.stderr)
            return 1
        principal = auth_service.principal_for_user(user, via="cli")
        document = provisioning.parse_manifest(text)
        _print(provisioning.apply_manifest(conn, principal, document))
    return 0


def cmd_verify_audit(args: argparse.Namespace) -> int:
    with db.connection() as conn:
        result = audit.verify_chain(conn)
    _print(result)
    return 0 if result["ok"] else 2


def cmd_run_jobs(args: argparse.Namespace) -> int:
    from .worker.main import process_one

    processed = 0
    with db.connection() as conn:
        while processed < args.max and process_one(conn):
            processed += 1
    print(f"processed {processed} job(s)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fleetctl")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db").set_defaults(func=cmd_init_db)

    p = sub.add_parser("bootstrap-admin", help="create the platform tenant and a platform admin")
    p.add_argument("--email", required=True)
    p.add_argument("--password")
    p.add_argument("--name", default="Platform Admin")
    p.set_defaults(func=cmd_bootstrap_admin)

    p = sub.add_parser("create-tenant")
    p.add_argument("--name", required=True)
    p.add_argument("--slug", required=True)
    p.add_argument("--plan", default="starter", choices=sorted(tenants.PLANS))
    p.add_argument("--owner-email", required=True)
    p.add_argument("--owner-password")
    p.set_defaults(func=cmd_create_tenant)

    sub.add_parser("list-tenants").set_defaults(func=cmd_list_tenants)

    p = sub.add_parser("reset-password")
    p.add_argument("--email", required=True)
    p.add_argument("--password")
    p.set_defaults(func=cmd_reset_password)

    p = sub.add_parser("provision", help="provision devices from a YAML manifest")
    p.add_argument("--file", required=True)
    p.add_argument("--as-user", required=True, help="email of the operator the devices are created for")
    p.set_defaults(func=cmd_provision)

    sub.add_parser("verify-audit").set_defaults(func=cmd_verify_audit)

    p = sub.add_parser("run-jobs", help="process queued jobs in the foreground")
    p.add_argument("--max", type=int, default=100)
    p.set_defaults(func=cmd_run_jobs)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ServiceError as exc:
        print(f"error: {exc.detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
