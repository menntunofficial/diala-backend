"""Create a super admin.

    python -m app.cli.create_super_admin
        First super admin from SUPER_ADMIN_EMAIL / SUPER_ADMIN_INITIAL_PASSWORD.
        Forced password change + 2FA setup on first login. Idempotent.

    python -m app.cli.create_super_admin --email ops2@menntun.in --name "Ops Two" [--support]
        Additional super admin with a generated temporary password printed once
        (``--support`` creates the read-only support sub-role).
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from datetime import timedelta

from sqlalchemy import func, select

from app.config import get_settings
from app.database import admin_session, dispose_engine
from app.enums import Role, UserStatus
from app.logging_config import configure_logging
from app.models_tenancy import User
from app.services import audit as A
from app.utils.passwords import WeakPassword, generate_temp_password, hash_password, validate_policy
from app.utils.time import utcnow


async def create(email: str, name: str, password: str | None, sub_role: str | None) -> tuple[bool, str | None]:
    async with admin_session() as db:
        existing = (await db.execute(select(User).where(func.lower(User.email) == email.lower()))).scalars().first()
        if existing is not None:
            return False, None
        temp = None
        if password is None:
            temp = password = generate_temp_password()
        u = User(id=uuid.uuid4(), tenant_id=None, name=name, email=email.lower(), role=Role.super_admin,
                 sub_role=sub_role, status=UserStatus.active, password_hash=hash_password(password),
                 must_change_password=True, temp_password_expires_at=utcnow() + timedelta(days=7))
        db.add(u)
        await db.flush()
        await A.audit(db, A.USER_CREATED, tenant_id=None, actor_role="cli", target_type="user", target_id=u.id,
                      meta={"role": "super_admin", "sub_role": sub_role})
        return True, temp


async def main(argv: list[str]) -> int:
    configure_logging()
    ap = argparse.ArgumentParser()
    ap.add_argument("--email")
    ap.add_argument("--name", default="Menntun Admin")
    ap.add_argument("--support", action="store_true", help="read-only support sub-role")
    args = ap.parse_args(argv)
    s = get_settings()
    try:
        if args.email:
            created, temp = await create(args.email, args.name, None, "support" if args.support else None)
            if not created:
                print(f"super admin {args.email} already exists; nothing changed")
                return 0
            print(f"created super admin {args.email}")
            print(f"TEMPORARY PASSWORD (shown once, expires in 7 days): {temp}")
            return 0
        if not (s.SUPER_ADMIN_EMAIL and s.SUPER_ADMIN_INITIAL_PASSWORD):
            print("SUPER_ADMIN_EMAIL and SUPER_ADMIN_INITIAL_PASSWORD must be set (not FILL_ME)", file=sys.stderr)
            return 2
        try:
            validate_policy(s.SUPER_ADMIN_INITIAL_PASSWORD)
        except WeakPassword as exc:
            print(f"SUPER_ADMIN_INITIAL_PASSWORD rejected: {exc}", file=sys.stderr)
            return 2
        created, _ = await create(s.SUPER_ADMIN_EMAIL, "Menntun Admin", s.SUPER_ADMIN_INITIAL_PASSWORD, None)
        print(("created" if created else "already exists:") + f" super admin {s.SUPER_ADMIN_EMAIL}; "
              "password change and 2FA setup are required at first login")
        return 0
    finally:
        await dispose_engine()


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
