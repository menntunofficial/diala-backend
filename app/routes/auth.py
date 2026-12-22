from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from app.database import admin_session
from app.deps import Ctx, client_ip, get_ctx
from app.errors import ApiError
from app.middleware.version_gate import minimum_version
from app.models_tenancy import AppRelease
from app.schemas.auth import DeviceRegisterIn, LoginIn, LogoutIn, PasswordChangeIn, RefreshIn, TwoFAVerifyIn
from app.services import auth as svc
from app.utils.presign import download_url

router = APIRouter(prefix="/auth", tags=["auth"])

TOKENS_EXAMPLE = {"access_token": "eyJhbGciOi...", "refresh_token": "kJ8...xyz", "token_type": "bearer",
                  "expires_in": 900, "refresh_expires_in": 43200, "must_change_password": False,
                  "two_factor_setup_required": False,
                  "user": {"id": "6f1c...", "tenant_id": "a3d2...", "name": "Asha Mehta",
                           "email": "owner@acmerealty.in", "role": "client_admin"}}


def ex(example: dict) -> dict:
    return {200: {"content": {"application/json": {"example": example}}}}


@router.post("/login", responses=ex(TOKENS_EXAMPLE),
             summary="Email + password login (Android: telecallers only, device-bound)")
async def login(body: LoginIn, request: Request) -> dict:
    device = None
    if body.client == "app":
        device = body.model_dump(include={"device_id", "model", "manufacturer", "android_version", "app_version"})
        device["device_id"] = request.headers.get("x-device-id") or body.device_id
        hv = request.headers.get("x-app-version")
        if hv and hv.isdigit():
            device["app_version"] = int(hv)
    return await svc.login(email=body.email, password=body.password, totp_code=body.totp_code, client=body.client,
                           device=device, ip=client_ip(request))


@router.post("/refresh", responses=ex(TOKENS_EXAMPLE), summary="Rotate the refresh token")
async def refresh(body: RefreshIn, request: Request) -> dict:
    return await svc.refresh(body.refresh_token, client_ip(request))


@router.post("/logout", responses=ex({"ok": True}))
async def logout(body: LogoutIn, ctx: Ctx = Depends(get_ctx)) -> dict:
    await svc.logout(body.refresh_token, ctx.user_id, body.all_sessions)
    return {"ok": True}


@router.post("/2fa/setup", responses=ex({"otpauth_uri": "otpauth://totp/Diala:owner@acme.in?secret=...",
                                          "secret": "JBSWY3DPEHPK3PXP", "qr_svg_base64": "PHN2Zy..."}))
async def twofa_setup(ctx: Ctx = Depends(get_ctx)) -> dict:
    return await svc.twofa_setup(ctx.db, ctx.user, ctx.ip)


@router.post("/2fa/verify", responses=ex({**TOKENS_EXAMPLE, "backup_codes": ["k2j4x8a9q1", "..."]}),
             summary="Confirm the first TOTP code; returns backup codes once and fresh tokens")
async def twofa_verify(body: TwoFAVerifyIn, ctx: Ctx = Depends(get_ctx)) -> dict:
    return await svc.twofa_verify(ctx.db, ctx.user, body.code, ip=ctx.ip, client=ctx.client,
                                  device_id=ctx.device_id)


@router.post("/password/change", responses=ex(TOKENS_EXAMPLE),
             summary="Set own password (required after a temporary password); revokes other sessions")
async def password_change(body: PasswordChangeIn, ctx: Ctx = Depends(get_ctx)) -> dict:
    return await svc.change_password(ctx.db, ctx.user, body.current_password, body.new_password, ip=ctx.ip,
                                     client=ctx.client, device_id=ctx.device_id)


@router.get("/me", responses=ex({"user": TOKENS_EXAMPLE["user"], "tenant": {"id": "a3d2...", "name": "Acme Realty",
                                                                             "plan": "pro"},
                                  "whatsapp_enabled": False}))
async def me(ctx: Ctx = Depends(get_ctx)) -> dict:
    from app.config import get_settings
    from app.services.tenants import tenant_out
    t = tenant_out(ctx.tenant) if ctx.tenant else None
    if t and ctx.role.value != "client_admin":
        t.pop("settings", None)
    return {"user": svc.public_user(ctx.user), "tenant": t, "whatsapp_enabled": get_settings().WHATSAPP_ENABLED}


@router.post("/device/register", responses=ex({"device_id": "a1b2c3d4e5", "status": "active",
                                                "setup_passed": False}),
             summary="Android: update the bound phone's details")
async def device_register(body: DeviceRegisterIn, ctx: Ctx = Depends(get_ctx)) -> dict:
    if ctx.client != "app" or ctx.device is None:
        raise ApiError(403, "app_only", "Only the Android app can register a device")
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(ctx.device, k, v)
    return {"device_id": ctx.device.device_id, "status": ctx.device.status.value,
            "setup_passed": ctx.device.setup_passed_at is not None}


@router.get("/app/version-check", responses=ex({"min_version": 10, "latest_version_code": 12,
                                                 "latest_version_name": "1.4.0", "force_update": False,
                                                 "apk_url": "https://...presigned...", "notes": "Bug fixes"}),
            summary="Android: minimum version, latest APK (pre-signed URL), force flag")
async def version_check(request: Request) -> dict:
    current = request.headers.get("x-app-version", "")
    minimum = await minimum_version()
    async with admin_session() as db:
        rel = (await db.execute(select(AppRelease).where(AppRelease.published.is_(True))
                                .order_by(AppRelease.version_code.desc()))).scalars().first()
    out = {"min_version": minimum, "latest_version_code": None, "latest_version_name": None,
           "force_update": False, "apk_url": None, "apk_url_expires_in": None, "notes": None,
           "update_required": current.isdigit() and int(current) < minimum}
    if rel is not None:
        dl = download_url("releases", rel.apk_s3_key, f"diala-{rel.version_name}.apk")
        out.update(latest_version_code=rel.version_code, latest_version_name=rel.version_name,
                   force_update=rel.force_update or out["update_required"], apk_url=dl["url"],
                   apk_url_expires_in=dl["expires_in"], notes=rel.notes)
    return out
