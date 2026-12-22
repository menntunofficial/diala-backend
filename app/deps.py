"""Request context: authentication, tenant-scoped DB session, gating.

``get_ctx`` is the single entry point for authenticated routes:

1. decode the access token (``Authorization: Bearer``)
2. open a tenant session (RLS ``diala_app``) or an admin session (super admin)
3. load the user + tenant, refuse deactivated users / closed tenants
4. enforce ``403 password_change_required`` and 2FA setup for admin roles
5. Android: ``X-Device-Id`` must match the bound active device
6. suspended tenants are read-only
7. super admin may read a tenant's ``/org`` content only with an active
   support-access grant (``X-Tenant-Id`` header, GET only, audited)
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import admin_session, tenant_session
from app.enums import DeviceStatus, Plan, Role, TenantStatus, UserStatus
from app.errors import ApiError
from app.logging_config import tenant_id_var, user_id_var
from app.models_tenancy import Device, SupportAccessGrant, Tenant, User
from app.services.policy import Cap, scope_for
from app.utils.jwt_handler import TokenError, decode_access_token
from app.utils.time import utcnow

# endpoints reachable while a password change / 2FA setup is pending
_PW_CHANGE_ALLOWED = ("/api/v1/auth/password/change", "/api/v1/auth/me", "/api/v1/auth/logout",
                      "/api/v1/auth/refresh")
_MFA_SETUP_ALLOWED = _PW_CHANGE_ALLOWED + ("/api/v1/auth/2fa/setup", "/api/v1/auth/2fa/verify")


@dataclass
class Ctx:
    user: User
    tenant: Tenant | None
    db: AsyncSession
    role: Role
    client: str
    device_id: str | None
    ip: str | None
    request_id: str | None
    sub_role: str | None = None
    support_mode: bool = False
    device: Device | None = None
    extras: dict[str, Any] = field(default_factory=dict)

    @property
    def user_id(self) -> uuid.UUID:
        return self.user.id

    @property
    def tenant_id(self) -> uuid.UUID | None:
        return self.tenant.id if self.tenant else None

    @property
    def tz(self) -> str:
        return (self.tenant.timezone if self.tenant else None) or "Asia/Kolkata"

    @property
    def settings(self) -> dict[str, Any]:
        return (self.tenant.settings if self.tenant else None) or {}

    def scope(self, cap: Cap) -> str:
        if self.support_mode:
            return "tenant" if scope_for(Role.super_admin, cap, self.sub_role) == "grant" else "none"
        return scope_for(self.role, cap, self.sub_role)


def client_ip(request: Request) -> str | None:
    from app.middleware.asgi_base import ip_from_forwarded
    return ip_from_forwarded(request.headers.get("x-forwarded-for"),
                             request.client.host if request.client else None)


def bearer(request: Request) -> str:
    h = request.headers.get("authorization", "")
    if not h.lower().startswith("bearer "):
        raise ApiError(401, "unauthorized", "Sign in required")
    return h[7:].strip()


def decode(request: Request) -> dict[str, Any]:
    cached = request.scope.get("state", {}).get("jwt_claims")
    if cached:
        return cached
    try:
        claims = decode_access_token(bearer(request))
    except TokenError as exc:
        raise ApiError(401, str(exc), "Your session has expired, please sign in again"
                       if str(exc) == "token_expired" else "Invalid token") from exc
    request.state.claims = claims
    return claims


async def _load(db: AsyncSession, claims: dict[str, Any]) -> tuple[User, Tenant | None]:
    row = (await db.execute(select(User, Tenant).outerjoin(Tenant, Tenant.id == User.tenant_id)
                            .where(User.id == uuid.UUID(claims["sub"])))).first()
    if row is None or row[0].status != UserStatus.active:
        raise ApiError(401, "account_inactive", "This account is not active")
    return row[0], row[1]


async def get_ctx(request: Request) -> AsyncIterator[Ctx]:
    claims = decode(request)
    role = Role(claims["role"])
    path = request.url.path
    rid = getattr(request.state, "request_id", None)
    ip = client_ip(request)
    support_tid = request.headers.get("x-tenant-id") if role == Role.super_admin else None

    if role == Role.super_admin and not support_tid:
        cm = admin_session(user_id=claims["sub"])
    elif role == Role.super_admin:
        cm = admin_session(user_id=claims["sub"])  # grant check first, then switch below
    else:
        if not claims.get("tid"):
            raise ApiError(401, "invalid_token", "Invalid token")
        cm = tenant_session(claims["tid"], user_id=claims["sub"])

    async with cm as db:
        user, tenant = await _load(db, claims)
        support_mode = False
        if role == Role.super_admin and support_tid:
            try:
                tid = uuid.UUID(support_tid)
            except ValueError as exc:
                raise ApiError(400, "bad_tenant_id", "X-Tenant-Id is not a valid id") from exc
            now = utcnow()
            grant = (await db.execute(select(SupportAccessGrant).where(
                SupportAccessGrant.tenant_id == tid, SupportAccessGrant.super_admin_id == user.id,
                SupportAccessGrant.status == "approved", SupportAccessGrant.starts_at <= now,
                SupportAccessGrant.ends_at > now, SupportAccessGrant.revoked_at.is_(None)))).scalars().first()
            if grant is None or user.sub_role == "support":
                raise ApiError(403, "support_access_required",
                               "No active support-access grant from this tenant")
            if request.method != "GET":
                raise ApiError(403, "support_access_read_only", "Support access is read-only")
            tenant = await db.get(Tenant, tid)
            # switch the session to the tenant: RLS for diala_app on the next transaction
            await db.commit()
            db.info.update({"db_role": "diala_app", "tenant_id": str(tid)})
            support_mode = True

        tenant_id_var.set(str(tenant.id) if tenant else None)
        user_id_var.set(str(user.id))
        ctx = Ctx(user=user, tenant=tenant, db=db, role=role, client=claims.get("cl") or "web",
                  device_id=claims.get("dev"), ip=ip, request_id=rid, sub_role=user.sub_role,
                  support_mode=support_mode)

        if user.must_change_password and not path.startswith(_PW_CHANGE_ALLOWED):
            raise ApiError(403, "password_change_required", "Please set your own password to continue")
        if (role in (Role.super_admin, Role.client_admin) and not user.totp_enabled
                and not path.startswith(_MFA_SETUP_ALLOWED)):
            raise ApiError(403, "two_factor_setup_required", "Set up two-factor authentication to continue")
        if user.totp_enabled and not claims.get("mfa") and not path.startswith(_MFA_SETUP_ALLOWED):
            raise ApiError(403, "two_factor_required", "Two-factor verification required")

        if tenant is not None and not support_mode:
            if tenant.status == TenantStatus.closed:
                raise ApiError(403, "tenant_closed", "This account has been closed")
            if (tenant.status == TenantStatus.suspended and request.method not in ("GET", "HEAD")
                    and not path.startswith("/api/v1/auth/")):
                raise ApiError(403, "tenant_suspended", "This account is suspended and read-only. "
                                                        "Please contact Menntun.")

        if ctx.client == "app":
            hdr = request.headers.get("x-device-id")
            if not hdr or hdr != ctx.device_id:
                raise ApiError(403, "device_mismatch", "This phone is not the registered work phone")
            dev = (await db.execute(select(Device).where(Device.user_id == user.id,
                                                         Device.device_id == hdr))).scalars().first()
            if dev is None or dev.status != DeviceStatus.active:
                raise ApiError(403, "device_revoked", "This phone is no longer registered for your account")
            ctx.device = dev

        request.state.ctx = ctx
        yield ctx
    # after the transaction committed: enqueue jobs, publish events
    for cb in ctx.extras.get("after_commit", []):
        try:
            await cb()
        except Exception:  # noqa: BLE001
            import logging
            logging.getLogger("diala.deps").exception("after-commit hook failed")


def require(cap: Cap, *, write: bool = False) -> Callable[..., Any]:
    async def dep(ctx: Ctx = Depends(get_ctx)) -> Ctx:
        sc = ctx.scope(cap)
        if sc in ("none", "grant_giver") or (sc == "grant" and not ctx.support_mode):
            raise ApiError(403, "forbidden", "Your role cannot do this")
        if sc == "if_allowed" and not ctx.settings.get("leaderboard_visible_to_telecallers", True):
            raise ApiError(403, "forbidden", "Leaderboard is not enabled for telecallers")
        if write and sc in ("read", "suggest"):
            raise ApiError(403, "forbidden", "Your role can only view this")
        return ctx
    return dep


def roles(*allowed: Role) -> Callable[..., Any]:
    async def dep(ctx: Ctx = Depends(get_ctx)) -> Ctx:
        if ctx.support_mode and Role.super_admin in allowed:
            return ctx
        if ctx.support_mode and (Role.client_admin in allowed or Role.manager in allowed):
            return ctx  # read-only support view of org endpoints
        if ctx.role not in allowed:
            raise ApiError(403, "forbidden", "Your role cannot use this endpoint")
        return ctx
    return dep


def tenant_roles(*allowed: Role) -> Callable[..., Any]:
    """Like ``roles`` but the caller must be inside a tenant (or support mode)."""
    base = roles(*allowed)

    async def dep(ctx: Ctx = Depends(base)) -> Ctx:
        if ctx.tenant is None:
            raise ApiError(400, "tenant_required", "Pass X-Tenant-Id with an active support grant")
        return ctx
    return dep


def require_pro(ctx: Ctx) -> None:
    if ctx.tenant is None or ctx.tenant.plan != Plan.pro:
        raise ApiError(402, "plan_required", "Diala AI is part of the Pro plan")


ORG = (Role.client_admin, Role.manager)
ADMIN_ONLY = (Role.client_admin,)
SUPER = (Role.super_admin,)
APP = (Role.telecaller,)
