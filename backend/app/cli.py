"""Operator CLI.

    python -m app.cli bootstrap                 # reference data + first admin (idempotent)
    python -m app.cli run --kind demo_seed      # run a pipeline step synchronously
    python -m app.cli run --kind incremental|full|recompute
    python -m app.cli gen-keys                  # print fresh APP_SECRET_KEY / APP_ENCRYPTION_KEY
    python -m app.cli ha-check                  # two-zone readiness checks (docs/09-HA-READINESS.md)
"""
from __future__ import annotations

import argparse
import base64
import json
import secrets

from cryptography.fernet import Fernet

from app.core.config import get_settings
from app.core.logging import configure_logging


def main() -> None:
    ap = argparse.ArgumentParser(prog="app.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("bootstrap")
    r = sub.add_parser("run")
    r.add_argument("--kind", required=True, choices=["demo_seed", "incremental", "full", "recompute"])
    sub.add_parser("gen-keys")
    hc = sub.add_parser("ha-check")
    hc.add_argument("--node", action="append", default=[],
                    help="a BE node's base URL (repeat): health on each, and a session check across the first two")
    ro = sub.add_parser("routes", help="write the API route inventory (docs/10-API-ROUTES.md) as Markdown")
    ro.add_argument("--out", help="file to write (default: print)")
    pw = sub.add_parser("set-local-password", help="pilot only: a local sign-in for a tester on a database COPY")
    pw.add_argument("--email", required=True)
    pw.add_argument("--this-is-a-copy", action="store_true", required=True,
                    help="confirms the database is a throwaway copy (e.g. the Zone B pilot), not production")
    args = ap.parse_args()

    if args.cmd == "gen-keys":
        print(f"APP_SECRET_KEY={base64.urlsafe_b64encode(secrets.token_bytes(48)).decode()}")
        print(f"APP_ENCRYPTION_KEY={Fernet.generate_key().decode()}")
        return

    configure_logging(get_settings().log_level)
    if args.cmd == "bootstrap":
        from app.core.db import session_scope
        from app.seed import bootstrap
        with session_scope() as db:
            print(json.dumps(bootstrap.run(db), indent=2))
    elif args.cmd == "run":
        from app.pipeline import runner
        rid = runner.enqueue(args.kind, "cli")
        print(f"run {rid}: {runner.execute(rid)}")
    elif args.cmd == "ha-check":
        from app import hacheck
        raise SystemExit(hacheck.run(args.node))
    elif args.cmd == "routes":
        from pathlib import Path

        from app import routes_inventory
        md = routes_inventory.markdown()
        if args.out:
            Path(args.out).write_text(md, encoding="utf-8", newline="\n")
            print(f"wrote {args.out}")
        else:
            print(md)
    elif args.cmd == "set-local-password":
        raise SystemExit(set_local_password(args.email))


def set_local_password(email: str) -> int:
    """Zone B pilot: the copied users sign in through the Hub, which only knows production redirect URLs, so
    testers need a local password. Refused while SSO is on (a real deployment); the password is read from
    PILOT_PASSWORD or prompted, never taken from the command line (shell history)."""
    import getpass
    import os

    from app.core.db import session_scope
    from app.core.errors import ApiError
    from app.services import audit
    from app.services import auth as auth_service

    s = get_settings()
    if s.sso_enabled or not s.auth_local_enabled:
        print("refused: SSO_ENABLED must be false and AUTH_LOCAL_ENABLED true (pilot settings)")
        return 2
    password = os.environ.get("PILOT_PASSWORD") or getpass.getpass(f"New local password for {email}: ")
    with session_scope() as db:
        user = auth_service.find_by_email(db, email)
        if user is None:
            print(f"no user {email}")
            return 1
        try:
            auth_service.set_password(db, user, password)   # enforces the password policy
        except ApiError as exc:
            print(f"refused: {getattr(exc, 'message', exc)}")
            return 1
        if user.auth_provider == "sso":
            user.auth_provider = "both"
        audit.record(db, "PASSWORD_RESET", actor_email="cli:set-local-password", target_type="user",
                     target_id=str(user.id), details={"reason": "pilot local sign-in"})
    print(f"local sign-in set for {email}")
    return 0


if __name__ == "__main__":
    main()
