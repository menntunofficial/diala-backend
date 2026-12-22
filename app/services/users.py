"""Users and teams within a tenant: creation with one-time temporary
password, seat limit, role/team changes, work SIM, deactivation with
reassignment, device approvals."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import DeviceStatus, RequestStatus, Role, UserStatus
from app.errors import ApiError
from app.models_tenancy import Device, DeviceChangeRequest, Subscription, Tenant, User
from app.services import audit as A
from app.services import auth as auth_svc
from app.utils.phone import InvalidPhone, normalize
from app.utils.time import utcnow


async def paid_seats(db: AsyncSession, tenant: Tenant) -> int:
    sub = (await db.execute(select(Subscription).where(Subscription.tenant_id == tenant.id,
                                                       Subscription.is_current.is_(True)))).scalars().first()
    return sub.seats if sub is not None else tenant.seats_paid


async def active_telecallers(db: AsyncSession, tenant_id: uuid.UUID) -> int:
    return int((await db.execute(select(func.count()).select_from(User).where(
        User.tenant_id == tenant_id, User.role == Role.telecaller, User.status == UserStatus.active))).scalar() or 0)


async def ensure_seat_available(db: AsyncSession, tenant: Tenant) -> None:
    seats = await paid_seats(db, tenant)
    used = await active_telecallers(db, tenant.id)
    if used >= seats:
        raise ApiError(409, "seat_limit_reached",
                       f"All {seats} paid telecaller seats are in use. Ask Menntun to add seats.",
                       {"seats_paid": seats, "seats_used": used})


async def email_taken(db: AsyncSession, email: str) -> bool:
    """Login ids are unique across the platform (checked with an admin-level
    count so the RLS-scoped session cannot miss another tenant's user)."""
    from app.database import admin_session
    async with admin_session() as adb:
        return bool((await adb.execute(select(func.count()).select_from(User).where(
            func.lower(User.email) == email.lower()))).scalar())


def _phone(v: str | None) -> str | None:
    if not v:
        return None
    try:
        return normalize(v)
    except InvalidPhone as exc:
        raise ApiError(400, "invalid_phone", f"Phone number is not valid: {v}") from exc


async def create_user(db: AsyncSession, actor: Any, tenant: Tenant | None, data: dict[str, Any]) -> dict[str, Any]:
    role = Role(data["role"])
    if tenant is None and role != Role.super_admin:
        raise ApiError(400, "tenant_required", "Tenant users need a tenant")
    email = data["email"].strip().lower()
    if await email_taken(db, email):
        raise ApiError(409, "email_taken", "This email is already used as a login")
    if role == Role.telecaller:
        await ensure_seat_available(db, tenant)  # type: ignore[arg-type]
    user = User(id=uuid.uuid4(), tenant_id=tenant.id if tenant else None, name=data["name"].strip(), email=email,
                phone=_phone(data.get("phone")), role=role, team_id=data.get("team_id"),
                manager_id=data.get("manager_id"), status=UserStatus.active,
                work_sim_number=_phone(data.get("work_sim_number")),
                work_sim_subscription_id=data.get("work_sim_subscription_id"),
                language=data.get("language"), created_by=actor.user_id if actor else None,
                sub_role=data.get("sub_role"), commission_slab_id=data.get("commission_slab_id"))
    temp = auth_svc.set_temp_password(user)
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise ApiError(409, "email_taken", "This email is already used as a login") from exc
    tid = tenant.id if tenant else None
    await A.audit(db, A.USER_CREATED, tenant_id=tid, actor_id=actor.user_id if actor else None,
                  actor_role=actor.role.value if actor else "system", target_type="user", target_id=user.id,
                  ip=getattr(actor, "ip", None), meta={"role": role.value})
    await A.audit(db, A.TEMP_PASSWORD_ISSUED, tenant_id=tid, actor_id=actor.user_id if actor else None,
                  actor_role=actor.role.value if actor else "system", target_type="user", target_id=user.id,
                  ip=getattr(actor, "ip", None))
    return {"user": auth_svc.public_user(user), "temporary_password": temp,
            "temporary_password_expires_at": user.temp_password_expires_at.isoformat(),  # type: ignore[union-attr]
            "note": "Shown once. Share it with the user directly; it cannot be retrieved again."}


async def update_user(db: AsyncSession, ctx: Any, user: User, data: dict[str, Any]) -> User:
    changes: dict[str, Any] = {}
    if "role" in data and data["role"] and Role(data["role"]) != user.role:
        new_role = Role(data["role"])
        if new_role == Role.super_admin:
            raise ApiError(400, "invalid_role", "Cannot assign this role")
        if new_role == Role.telecaller and user.status == UserStatus.active:
            await ensure_seat_available(db, ctx.tenant)
        changes["role"] = [user.role.value, new_role.value]
        user.role = new_role
    for f in ("team_id", "manager_id"):
        if f in data and data[f] != getattr(user, f):
            changes[f] = [str(getattr(user, f)) if getattr(user, f) else None, str(data[f]) if data[f] else None]
            setattr(user, f, data[f])
    for f in ("name", "language", "commission_slab_id"):
        if f in data and data[f] is not None:
            setattr(user, f, data[f])
    if "phone" in data:
        user.phone = _phone(data["phone"])
    if changes:
        await A.audit_ctx(ctx, A.ROLE_TEAM_CHANGED, target_type="user", target_id=user.id, meta=changes)
    return user


async def set_work_sim(db: AsyncSession, ctx: Any, user: User, number: str | None,
                       subscription_id: str | None) -> User:
    user.work_sim_number = _phone(number)
    user.work_sim_subscription_id = subscription_id
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="user", target_id=user.id,
                      meta={"work_sim_set": True})
    return user


async def deactivate(db: AsyncSession, ctx: Any, user: User, reassign_to: uuid.UUID) -> dict[str, Any]:
    if user.id == ctx.user_id:
        raise ApiError(400, "cannot_deactivate_self", "You cannot deactivate yourself")
    if user.status == UserStatus.deactivated:
        raise ApiError(409, "already_deactivated", "User is already deactivated")
    target = await db.get(User, reassign_to)
    if target is None or target.tenant_id != user.tenant_id or target.status != UserStatus.active \
            or target.id == user.id:
        raise ApiError(400, "invalid_reassign_target", "Choose an active user to receive the leads")
    user.status = UserStatus.deactivated
    user.deactivated_at = utcnow()
    await auth_svc.revoke_all_tokens(db, user.id)
    await db.execute(update(Device).where(Device.user_id == user.id, Device.status == DeviceStatus.active)
                     .values(status=DeviceStatus.revoked))
    await A.audit_ctx(ctx, A.USER_DEACTIVATED, target_type="user", target_id=user.id,
                      meta={"reassign_to": str(reassign_to)})
    from app.workers.queue import enqueue
    await db.flush()
    job_args = (str(user.tenant_id), str(user.id), str(reassign_to), str(ctx.user_id))
    ctx.extras.setdefault("after_commit", []).append(
        lambda: enqueue("bulk_reassign", *job_args, job_id=f"bulk_reassign:{user.id}:{reassign_to}"))
    return {"user": auth_svc.public_user(user), "reassign_job": "queued", "seat_freed": user.role == Role.telecaller}


async def decide_device_change(db: AsyncSession, ctx: Any, req: DeviceChangeRequest, approve: bool) -> dict:
    if req.status != RequestStatus.pending:
        raise ApiError(409, "already_decided", "This request was already decided")
    req.status = RequestStatus.approved if approve else RequestStatus.rejected
    req.decided_by = ctx.user_id
    req.decided_at = utcnow()
    if approve:
        await db.execute(update(Device).where(Device.user_id == req.user_id, Device.status == DeviceStatus.active)
                         .values(status=DeviceStatus.revoked))
        dev = (await db.execute(select(Device).where(Device.user_id == req.user_id,
                                                     Device.device_id == req.new_device_id))).scalars().first()
        if dev is None:
            dev = Device(id=uuid.uuid4(), tenant_id=req.tenant_id, user_id=req.user_id,
                         device_id=req.new_device_id, status=DeviceStatus.active)
            db.add(dev)
        await db.flush()
        dev.status = DeviceStatus.active
        dev.setup_passed_at = None
        for k in ("model", "manufacturer", "android_version", "app_version"):
            if req.new_device_info.get(k) is not None:
                setattr(dev, k, req.new_device_info[k])
        # sessions on the old phone end now
        from app.models_tenancy import RefreshToken
        await db.execute(update(RefreshToken).where(RefreshToken.user_id == req.user_id,
                                                    RefreshToken.client == "app",
                                                    RefreshToken.revoked_at.is_(None))
                         .values(revoked_at=utcnow()))
    await A.audit_ctx(ctx, A.DEVICE_APPROVED if approve else A.DEVICE_REJECTED, target_type="device_change_request",
                      target_id=req.id, meta={"user_id": str(req.user_id), "new_device_id": req.new_device_id})
    return {"id": str(req.id), "status": req.status.value}
