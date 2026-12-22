"""Authentication: login, lockout, 2FA (TOTP + backup codes), refresh-token
rotation with reuse detection, password change/reset, device binding."""
from __future__ import annotations

import base64
import hashlib
import io
import uuid
from datetime import timedelta
from typing import Any

import pyotp
import segno
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import admin_session
from app.enums import DeviceStatus, RequestStatus, Role, TenantStatus, UserStatus
from app.errors import ApiError
from app.models_tenancy import Device, DeviceChangeRequest, RefreshToken, Tenant, User
from app.services import audit as A
from app.services import inbox
from app.utils import crypto
from app.utils.jwt_handler import create_access_token
from app.utils.passwords import (WeakPassword, dummy_verify, generate_temp_password, hash_password,
                                 validate_policy, verify_password)
from app.utils.time import utcnow

MAX_FAILED = 5
LOCK_MINUTES = 15
TEMP_PASSWORD_DAYS = 7
BACKUP_CODES = 10
ISSUER = "Diala"


def _token_ttl(client: str) -> timedelta:
    s = get_settings()
    return timedelta(days=s.REFRESH_TTL_APP_DAYS) if client == "app" else timedelta(hours=s.REFRESH_TTL_WEB_HOURS)


async def issue_tokens(db: AsyncSession, user: User, *, client: str, device_id: str | None, mfa: bool,
                       ip: str | None, family_id: uuid.UUID | None = None) -> dict[str, Any]:
    ttl = _token_ttl(client)
    raw = crypto.new_token(48)
    now = utcnow()
    db.add(RefreshToken(id=uuid.uuid4(), tenant_id=user.tenant_id, user_id=user.id, token_hash=crypto.hash_token(raw),
                        family_id=family_id or uuid.uuid4(), client=client, device_id=device_id,
                        expires_at=now + ttl, idle_ttl_seconds=int(ttl.total_seconds()), ip=ip))
    access = create_access_token(user_id=user.id, tenant_id=user.tenant_id, role=user.role.value, client=client,
                                 device_id=device_id, must_change_password=user.must_change_password, mfa=mfa,
                                 sub_role=user.sub_role)
    return {"access_token": access, "refresh_token": raw, "token_type": "bearer",
            "expires_in": get_settings().JWT_ACCESS_TTL_MIN * 60, "refresh_expires_in": int(ttl.total_seconds()),
            "must_change_password": user.must_change_password,
            "two_factor_setup_required": user.role in (Role.super_admin, Role.client_admin) and not user.totp_enabled}


async def revoke_all_tokens(db: AsyncSession, user_id: uuid.UUID, except_family: uuid.UUID | None = None) -> None:
    stmt = update(RefreshToken).where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
    if except_family:
        stmt = stmt.where(RefreshToken.family_id != except_family)
    await db.execute(stmt.values(revoked_at=utcnow()))


def _verify_totp(user: User, code: str) -> bool:
    if not user.totp_secret:
        return False
    secret = crypto.decrypt(user.totp_secret)
    return pyotp.TOTP(secret).verify(code.strip().replace(" ", ""), valid_window=1)


def _hash_backup(code: str) -> str:
    return hashlib.sha256(("diala-backup:" + code.strip().lower()).encode()).hexdigest()


def _consume_backup(user: User, code: str) -> bool:
    h = _hash_backup(code)
    codes = list(user.backup_codes or [])
    if h in codes:
        codes.remove(h)
        user.backup_codes = codes
        return True
    return False


async def login(*, email: str, password: str, totp_code: str | None, client: str, device: dict[str, Any] | None,
                ip: str | None) -> dict[str, Any]:
    email_l = (email or "").strip().lower()
    now = utcnow()
    async with admin_session() as db:
        user = (await db.execute(select(User).where(func.lower(User.email) == email_l))).scalars().first()
        if user is None:
            dummy_verify()
            await A.audit(db, A.LOGIN_FAILED, tenant_id=None, ip=ip, meta={"reason": "unknown_email"})
            raise_after = ApiError(401, "invalid_credentials", "Email or password is incorrect")
        elif user.locked_until and user.locked_until > now:
            await A.audit(db, A.LOGIN_FAILED, tenant_id=user.tenant_id, actor_id=user.id, ip=ip,
                          meta={"reason": "locked"})
            mins = int((user.locked_until - now).total_seconds() // 60) + 1
            raise_after = ApiError(423, "account_locked", f"Too many failed attempts. Try again in {mins} minutes.",
                                   {"locked_until": user.locked_until.isoformat()})
        elif not verify_password(password, user.password_hash):
            user.failed_login_count += 1
            meta: dict[str, Any] = {"reason": "bad_password", "count": user.failed_login_count}
            if user.failed_login_count >= MAX_FAILED:
                user.locked_until = now + timedelta(minutes=LOCK_MINUTES)
                user.failed_login_count = 0
                meta["locked"] = True
            await A.audit(db, A.LOGIN_FAILED, tenant_id=user.tenant_id, actor_id=user.id, ip=ip, meta=meta)
            raise_after = ApiError(401, "invalid_credentials", "Email or password is incorrect")
        else:
            raise_after = None
        if raise_after is not None:
            await db.commit()
            raise raise_after
        assert user is not None
        if user.status != UserStatus.active:
            raise ApiError(401, "account_inactive", "This account is not active")
        tenant = await db.get(Tenant, user.tenant_id) if user.tenant_id else None
        if tenant is not None and tenant.status == TenantStatus.closed:
            raise ApiError(403, "tenant_closed", "This account has been closed")
        if (user.must_change_password and user.temp_password_expires_at
                and user.temp_password_expires_at < now):
            raise ApiError(401, "temp_password_expired",
                           "Your temporary password has expired. Ask your admin for a new one.")
        if client == "app" and user.role != Role.telecaller:
            raise ApiError(403, "app_login_not_allowed", "The Diala app is for telecallers. Please use the dashboard.")

        mfa = False
        if user.totp_enabled:
            if not totp_code:
                raise ApiError(401, "two_factor_required", "Enter the 6-digit code from your authenticator app")
            if not (_verify_totp(user, totp_code) or _consume_backup(user, totp_code)):
                user.failed_login_count += 1
                if user.failed_login_count >= MAX_FAILED:
                    user.locked_until = now + timedelta(minutes=LOCK_MINUTES)
                    user.failed_login_count = 0
                await A.audit(db, A.LOGIN_FAILED, tenant_id=user.tenant_id, actor_id=user.id, ip=ip,
                              meta={"reason": "bad_totp"})
                await db.commit()
                raise ApiError(401, "invalid_two_factor_code", "That code is not valid")
            mfa = True

        device_id = None
        if client == "app":
            device_id = await _bind_device(db, user, device or {})

        user.failed_login_count = 0
        user.locked_until = None
        first_login = user.last_login_at is None
        user.last_login_at = now
        await A.audit(db, A.LOGIN, tenant_id=user.tenant_id, actor_id=user.id, actor_role=user.role.value, ip=ip,
                      device_id=device_id, meta={"client": client})
        if first_login and user.tenant_id and user.role != Role.client_admin:
            ids = await inbox.client_admin_ids(db, user.tenant_id)
            await inbox.push_many(db, user.tenant_id, ids, "first_login", f"{user.name} signed in for the first time",
                                  {"user_id": str(user.id)}, dedupe_prefix=f"first_login:{user.id}")
        tokens = await issue_tokens(db, user, client=client, device_id=device_id, mfa=mfa, ip=ip)
        tokens["user"] = public_user(user)
        return tokens


async def _bind_device(db: AsyncSession, user: User, device: dict[str, Any]) -> str:
    dev_id = (device.get("device_id") or "").strip()
    if not dev_id:
        raise ApiError(400, "device_id_required", "X-Device-Id is required for the app")
    active = (await db.execute(select(Device).where(Device.user_id == user.id,
                                                    Device.status == DeviceStatus.active))).scalars().first()
    info = {k: device.get(k) for k in ("model", "manufacturer", "android_version", "app_version")}
    if active is None:
        existing = (await db.execute(select(Device).where(Device.user_id == user.id,
                                                          Device.device_id == dev_id))).scalars().first()
        if existing is not None and existing.status == DeviceStatus.revoked:
            # previously revoked phone: needs admin approval again
            await _request_change(db, user, None, dev_id, info)
        if existing is None:
            existing = Device(id=uuid.uuid4(), tenant_id=user.tenant_id, user_id=user.id, device_id=dev_id,
                              status=DeviceStatus.active)
            db.add(existing)
        existing.status = DeviceStatus.active
        for k, v in info.items():
            if v is not None:
                setattr(existing, k, v)
        return dev_id
    if active.device_id == dev_id:
        return dev_id
    await _request_change(db, user, active.device_id, dev_id, info)
    raise AssertionError("unreachable")


async def _request_change(db: AsyncSession, user: User, old: str | None, new: str, info: dict[str, Any]) -> None:
    pending = (await db.execute(select(DeviceChangeRequest).where(
        DeviceChangeRequest.user_id == user.id, DeviceChangeRequest.new_device_id == new,
        DeviceChangeRequest.status == RequestStatus.pending))).scalars().first()
    if pending is None:
        req = DeviceChangeRequest(id=uuid.uuid4(), tenant_id=user.tenant_id, user_id=user.id, old_device_id=old,
                                  new_device_id=new, new_device_info=info, status=RequestStatus.pending)
        db.add(req)
        await db.flush()
        ids = await inbox.client_admin_ids(db, user.tenant_id)  # type: ignore[arg-type]
        await inbox.push_many(db, user.tenant_id, ids, "device_change_request",  # type: ignore[arg-type]
                              f"{user.name} wants to use a new phone", {"request_id": str(req.id),
                                                                       "user_id": str(user.id)},
                              dedupe_prefix=f"dcr:{req.id}")
    await db.commit()
    raise ApiError(403, "device_change_pending",
                   "This is a new phone. Your admin needs to approve it before you can sign in.")


async def refresh(raw: str, ip: str | None) -> dict[str, Any]:
    now = utcnow()
    async with admin_session() as db:
        rt = (await db.execute(select(RefreshToken).where(
            RefreshToken.token_hash == crypto.hash_token(raw)).with_for_update())).scalars().first()
        if rt is None:
            raise ApiError(401, "invalid_refresh_token", "Please sign in again")
        if rt.used_at is not None or rt.revoked_at is not None:
            # reuse of a rotated token: assume theft, kill the whole family
            await db.execute(update(RefreshToken).where(RefreshToken.family_id == rt.family_id,
                                                        RefreshToken.revoked_at.is_(None)).values(revoked_at=now))
            await db.commit()
            raise ApiError(401, "refresh_token_reused", "Please sign in again")
        if rt.expires_at <= now:
            raise ApiError(401, "refresh_token_expired", "Please sign in again")
        user = await db.get(User, rt.user_id)
        if user is None or user.status != UserStatus.active:
            raise ApiError(401, "account_inactive", "This account is not active")
        if rt.client == "app":
            dev = (await db.execute(select(Device).where(Device.user_id == user.id, Device.device_id == rt.device_id,
                                                         Device.status == DeviceStatus.active))).scalars().first()
            if dev is None:
                raise ApiError(403, "device_revoked", "This phone is no longer registered for your account")
        rt.used_at = now
        # previous mfa state is carried by the family (a family is born only after full login)
        mfa = user.totp_enabled
        return await issue_tokens(db, user, client=rt.client, device_id=rt.device_id, mfa=mfa, ip=ip,
                                  family_id=rt.family_id)


async def logout(raw: str | None, user_id: uuid.UUID, all_sessions: bool = False) -> None:
    async with admin_session() as db:
        if all_sessions:
            await revoke_all_tokens(db, user_id)
        elif raw:
            rt = (await db.execute(select(RefreshToken).where(RefreshToken.token_hash == crypto.hash_token(raw),
                                                              RefreshToken.user_id == user_id))).scalars().first()
            if rt is not None:
                await db.execute(update(RefreshToken).where(RefreshToken.family_id == rt.family_id)
                                 .values(revoked_at=utcnow()))
        await A.audit(db, A.LOGOUT, tenant_id=None, actor_id=user_id)


def check_new_password(pw: str) -> None:
    try:
        validate_policy(pw)
    except WeakPassword as exc:
        raise ApiError(400, "weak_password", str(exc)) from exc


async def change_password(db: AsyncSession, user: User, current: str, new: str, *, ip: str | None,
                          client: str, device_id: str | None) -> dict[str, Any]:
    if not verify_password(current, user.password_hash):
        raise ApiError(400, "invalid_current_password", "Current password is incorrect")
    check_new_password(new)
    if verify_password(new, user.password_hash):
        raise ApiError(400, "password_reused", "Choose a password different from the current one")
    now = utcnow()
    user.password_hash = hash_password(new)
    user.must_change_password = False
    user.temp_password_expires_at = None
    user.password_changed_at = now
    await revoke_all_tokens(db, user.id)
    await A.audit(db, A.PASSWORD_CHANGED, tenant_id=user.tenant_id, actor_id=user.id, actor_role=user.role.value,
                  target_type="user", target_id=user.id, ip=ip)
    return await issue_tokens(db, user, client=client, device_id=device_id, mfa=user.totp_enabled, ip=ip)


def set_temp_password(user: User) -> str:
    temp = generate_temp_password()
    user.password_hash = hash_password(temp)
    user.must_change_password = True
    user.temp_password_expires_at = utcnow() + timedelta(days=TEMP_PASSWORD_DAYS)
    user.failed_login_count = 0
    user.locked_until = None
    return temp


async def reset_password(db: AsyncSession, actor: Any, target: User) -> dict[str, Any]:
    temp = set_temp_password(target)
    await revoke_all_tokens(db, target.id)
    meta = {"target_role": target.role.value}
    await A.audit(db, A.PASSWORD_RESET, tenant_id=target.tenant_id, actor_id=actor.user_id,
                  actor_role=actor.role.value, target_type="user", target_id=target.id, ip=actor.ip, meta=meta)
    await A.audit(db, A.TEMP_PASSWORD_ISSUED, tenant_id=target.tenant_id, actor_id=actor.user_id,
                  actor_role=actor.role.value, target_type="user", target_id=target.id, ip=actor.ip, meta=meta)
    return {"user_id": str(target.id), "email": target.email, "temporary_password": temp,
            "temporary_password_expires_at": target.temp_password_expires_at.isoformat(),  # type: ignore[union-attr]
            "note": "Shown once. Share it with the user directly; it cannot be retrieved again."}


async def twofa_setup(db: AsyncSession, user: User, ip: str | None) -> dict[str, Any]:
    if user.totp_enabled:
        raise ApiError(409, "two_factor_already_enabled", "Two-factor authentication is already on")
    secret = pyotp.random_base32()
    user.totp_secret = crypto.encrypt(secret)
    uri = pyotp.TOTP(secret).provisioning_uri(name=user.email, issuer_name=ISSUER)
    buf = io.BytesIO()
    segno.make(uri, error="m").save(buf, kind="svg", scale=5)
    await A.audit(db, A.TWO_FA_SETUP_STARTED, tenant_id=user.tenant_id, actor_id=user.id, ip=ip)
    return {"otpauth_uri": uri, "secret": secret,
            "qr_svg_base64": base64.b64encode(buf.getvalue()).decode()}


async def twofa_verify(db: AsyncSession, user: User, code: str, *, ip: str | None, client: str,
                       device_id: str | None) -> dict[str, Any]:
    if user.totp_enabled:
        raise ApiError(409, "two_factor_already_enabled", "Two-factor authentication is already on")
    if not _verify_totp(user, code):
        raise ApiError(400, "invalid_two_factor_code", "That code is not valid")
    codes = [crypto.new_token(6)[:10].lower().replace("-", "x").replace("_", "y") for _ in range(BACKUP_CODES)]
    user.backup_codes = [_hash_backup(c) for c in codes]
    user.totp_enabled = True
    await revoke_all_tokens(db, user.id)  # older sessions were not 2FA-verified
    await A.audit(db, A.TWO_FA_ENABLED, tenant_id=user.tenant_id, actor_id=user.id, ip=ip)
    tokens = await issue_tokens(db, user, client=client, device_id=device_id, mfa=True, ip=ip)
    tokens["backup_codes"] = codes
    return tokens


def public_user(u: User) -> dict[str, Any]:
    return {"id": str(u.id), "tenant_id": str(u.tenant_id) if u.tenant_id else None, "name": u.name,
            "email": u.email, "phone": u.phone, "role": u.role.value, "sub_role": u.sub_role,
            "team_id": str(u.team_id) if u.team_id else None,
            "manager_id": str(u.manager_id) if u.manager_id else None, "status": u.status.value,
            "must_change_password": u.must_change_password, "two_factor_enabled": u.totp_enabled,
            "work_sim_number": u.work_sim_number, "language": u.language,
            "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None}
