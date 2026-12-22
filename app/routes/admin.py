"""Super-admin console (``/admin``). ``support`` sub-role: tenant health only."""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import func, or_, select

from app.bootstrap import s3_storage
from app.deps import Ctx, get_ctx
from app.enums import DeviceStatus, RequestStatus, Role, TenantStatus, UserStatus
from app.errors import ApiError
from app.models_calls import AIModelConfig
from app.models_ops import AuditLog
from app.models_tenancy import (AppRelease, Device, PaymentReceived, PlanConfig, SupportAccessGrant,
                                SupportedDeviceModel, Tenant, User)
from app.schemas.admin import (AIModelUpdateIn, DeviceModelIn, PaymentIn, PlanUpdateIn, ReleaseIn, ReleaseUpdateIn,
                               ReleaseUploadIn, StatusChangeIn, SubscriptionIn, SuperAdminCreateIn,
                               SupportAccessRequestIn, TenantCreateIn, TenantUpdateIn)
from app.services import audit as A
from app.services import auth as auth_svc
from app.services import inbox, platform
from app.services import subscriptions as subs
from app.services import tenants as tenant_svc
from app.services.listing import PageParams, iso, page_params, paginate
from app.services.users import create_user
from app.utils.presign import upload_url
from app.utils.time import local_today, utcnow

router = APIRouter(prefix="/admin", tags=["super-admin"])


def ex(example: Any) -> dict:
    return {200: {"content": {"application/json": {"example": example}}}}


def sa(support_ok: bool = False):  # noqa: ANN201
    async def dep(ctx: Ctx = Depends(get_ctx)) -> Ctx:
        if ctx.role != Role.super_admin or ctx.support_mode:
            raise ApiError(403, "forbidden", "Super admin only")
        if ctx.sub_role == "support" and not support_ok:
            raise ApiError(403, "forbidden", "Support role is read-only on tenant health")
        return ctx
    return dep


SA = Depends(sa())
SA_READ = Depends(sa(support_ok=True))


async def _tenant(ctx: Ctx, tenant_id: uuid.UUID) -> Tenant:
    t = await ctx.db.get(Tenant, tenant_id)
    if t is None:
        raise ApiError(404, "not_found", "Tenant not found")
    return t


def today() -> Any:
    return local_today("Asia/Kolkata")


# ------------------------------------------------------------------ tenants
@router.post("/tenants", status_code=201, responses={201: {"content": {"application/json": {"example": {
    "tenant": {"id": "7b0e...", "name": "Acme Realty", "plan": "pro", "status": "trial"},
    "owner": {"id": "...", "email": "asha@acmerealty.in", "role": "client_admin"},
    "owner_temporary_password": "Xk7#p2Lm9QaZr4", "temporary_password_expires_at": "2026-12-24T03:00:00+00:00",
    "note": "Shown once."}}}}}, summary="Create a tenant and its owner (temporary password returned once)")
async def create_tenant(body: TenantCreateIn, ctx: Ctx = SA) -> dict:
    return await tenant_svc.create_tenant(ctx.db, ctx, body.model_dump())


@router.get("/tenants", responses=ex({"items": [{"id": "...", "name": "Acme Realty", "status": "active",
                                                  "plan": "pro", "health_tag": "Healthy", "seats_paid": 10,
                                                  "seats_used": 8, "payment_status": "active",
                                                  "usage_month": {"ai_minutes": 812.5, "ai_cost_inr": 96.4}}],
                                       "page": 1, "size": 50, "total": 1, "has_more": False}))
async def list_tenants(p: PageParams = Depends(page_params), status: TenantStatus | None = None,
                       health: str | None = None, q: str | None = Query(None, max_length=100),
                       ctx: Ctx = SA_READ) -> dict:
    stmt = select(Tenant.id)
    if status:
        stmt = stmt.where(Tenant.status == status)
    if health:
        stmt = stmt.where(Tenant.health_tag == health)
    if q:
        stmt = stmt.where(Tenant.name.ilike(f"%{q}%"))
    total = (await ctx.db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
    sort_cols = {"created_at": Tenant.created_at, "name": Tenant.name, "status": Tenant.status}
    sort = p.sort or "-created_at"
    col = sort_cols.get(sort.lstrip("-"))
    if col is None:
        raise ApiError(400, "invalid_sort", "Cannot sort by that field", {"allowed": list(sort_cols)})
    ids = list((await ctx.db.execute(stmt.order_by(col.desc() if sort.startswith("-") else col.asc())
                                     .limit(p.size).offset((p.page - 1) * p.size))).scalars())
    rows = {r["id"]: r for r in await platform.tenant_rows(ctx.db, today(), ids)}
    items = [rows[str(i)] for i in ids if str(i) in rows]
    if ctx.sub_role == "support":
        for it in items:
            it.pop("revenue_month_inr", None)
            it.pop("margin_month_inr", None)
    return {"items": items, "page": p.page, "size": p.size, "total": total, "has_more": p.page * p.size < total,
            "sort": sort}


@router.get("/tenants/{tenant_id}")
async def tenant_detail(tenant_id: uuid.UUID, ctx: Ctx = SA_READ) -> dict:
    t = await _tenant(ctx, tenant_id)
    row = (await platform.tenant_rows(ctx.db, today(), [t.id]))[0]
    out = {**tenant_svc.tenant_out(t), **row}
    if ctx.sub_role != "support":
        out["subscription"] = subs.sub_out(await subs.current(ctx.db, t.id))
        owner = await tenant_svc.owner_of(ctx.db, t.id)
        out["owner"] = auth_svc.public_user(owner) if owner else None
    return out


@router.patch("/tenants/{tenant_id}")
async def update_tenant(tenant_id: uuid.UUID, body: TenantUpdateIn, ctx: Ctx = SA) -> dict:
    t = await _tenant(ctx, tenant_id)
    data = body.model_dump(exclude_unset=True)
    billing = {k: str(v) for k, v in data.items() if k in ("plan", "seats_paid", "trial_ends_at", "ai_minutes_cap")}
    for k, v in data.items():
        setattr(t, k, v)
    if billing:
        cur = await subs.current(ctx.db, t.id)
        if cur is not None:
            if "plan" in data:
                cur.plan = data["plan"]
            if "seats_paid" in data:
                cur.seats = data["seats_paid"]
        await A.audit_ctx(ctx, A.BILLING_CHANGED, target_type="tenant", target_id=t.id, tenant_id=t.id, meta=billing)
    other = {k: str(v) for k, v in data.items() if k not in billing}
    if other:
        await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="tenant", target_id=t.id, tenant_id=t.id, meta=other)
    return tenant_svc.tenant_out(t)


@router.post("/tenants/{tenant_id}/suspend")
async def suspend(tenant_id: uuid.UUID, body: StatusChangeIn, ctx: Ctx = SA) -> dict:
    t = await tenant_svc.set_status(ctx.db, ctx, await _tenant(ctx, tenant_id), TenantStatus.suspended, body.reason)
    return tenant_svc.tenant_out(t)


@router.post("/tenants/{tenant_id}/reactivate")
async def reactivate(tenant_id: uuid.UUID, body: StatusChangeIn, ctx: Ctx = SA) -> dict:
    t = await _tenant(ctx, tenant_id)
    if t.status == TenantStatus.closed:
        raise ApiError(409, "tenant_closed", "Closed tenants cannot be reactivated")
    cur = await subs.current(ctx.db, t.id)
    target = TenantStatus.trial if cur is not None and cur.status.value == "trial" else TenantStatus.active
    if cur is not None and cur.status.value == "suspended":
        cur.status = subs.SubscriptionStatus.active
    return tenant_svc.tenant_out(await tenant_svc.set_status(ctx.db, ctx, t, target, body.reason))


@router.post("/tenants/{tenant_id}/close")
async def close(tenant_id: uuid.UUID, body: StatusChangeIn, ctx: Ctx = SA) -> dict:
    t = await tenant_svc.set_status(ctx.db, ctx, await _tenant(ctx, tenant_id), TenantStatus.closed, body.reason)
    return tenant_svc.tenant_out(t)


@router.post("/tenants/{tenant_id}/exit", summary="Start tenant exit: full export, deletion after 30 days")
async def start_exit(tenant_id: uuid.UUID, ctx: Ctx = SA) -> dict:
    t = await _tenant(ctx, tenant_id)
    out = await tenant_svc.start_exit(ctx.db, ctx, t)
    from app.workers.queue import enqueue
    ctx.extras.setdefault("after_commit", []).append(
        lambda: enqueue("export_job", str(t.id), out["export_job_id"], job_id=f"export:{out['export_job_id']}"))
    return out


# --------------------------------------------------------- subscriptions
@router.put("/tenants/{tenant_id}/subscription", summary="Set plan, seats, period and status (manual billing)")
async def set_subscription(tenant_id: uuid.UUID, body: SubscriptionIn, ctx: Ctx = SA) -> dict:
    sub = await subs.set_subscription(ctx.db, ctx, await _tenant(ctx, tenant_id), body.model_dump())
    return subs.sub_out(sub)  # type: ignore[return-value]


@router.get("/tenants/{tenant_id}/subscription")
async def get_subscription(tenant_id: uuid.UUID, ctx: Ctx = SA) -> dict:
    from app.models_tenancy import Subscription
    t = await _tenant(ctx, tenant_id)
    hist = (await ctx.db.execute(select(Subscription).where(Subscription.tenant_id == t.id)
                                 .order_by(Subscription.created_at.desc()))).scalars().all()
    return {"current": subs.sub_out(await subs.current(ctx.db, t.id)), "history": [subs.sub_out(s) for s in hist]}


@router.post("/tenants/{tenant_id}/payments", status_code=201, summary="Record a payment received offline")
async def add_payment(tenant_id: uuid.UUID, body: PaymentIn, ctx: Ctx = SA) -> dict:
    pay = await subs.record_payment(ctx.db, ctx, await _tenant(ctx, tenant_id), body.model_dump())
    await ctx.db.flush()
    return subs.payment_out(pay)


@router.get("/tenants/{tenant_id}/payments")
async def list_payments(tenant_id: uuid.UUID, p: PageParams = Depends(page_params), ctx: Ctx = SA) -> dict:
    stmt = select(PaymentReceived).where(PaymentReceived.tenant_id == tenant_id)
    return await paginate(ctx.db, stmt, p, {"date": PaymentReceived.date, "amount": PaymentReceived.amount,
                                            "id": PaymentReceived.id}, "-date", subs.payment_out)


@router.get("/subscriptions/renewals", summary="Renewals due in 7 days and overdue")
async def renewals(days: int = Query(7, ge=1, le=60), ctx: Ctx = SA) -> dict:
    return await subs.renewals(ctx.db, today(), days)


# ---------------------------------------------------------------- plans
@router.get("/plans")
async def list_plans(ctx: Ctx = SA) -> list[dict]:
    rows = (await ctx.db.execute(select(PlanConfig).order_by(PlanConfig.code))).scalars()
    return [{"code": p.code.value, "name": p.name, "price_per_seat_inr": f"{p.price_per_seat_inr:.2f}",
             "min_seats": p.min_seats, "trial_days": p.trial_days, "features": p.features, "active": p.active}
            for p in rows]


@router.patch("/plans/{code}")
async def update_plan(code: str, body: PlanUpdateIn, ctx: Ctx = SA) -> dict:
    p = (await ctx.db.execute(select(PlanConfig).where(PlanConfig.code == code))).scalars().first()
    if p is None:
        raise ApiError(404, "not_found", "Plan not found")
    data = body.model_dump(exclude_unset=True)
    for k, v in data.items():
        setattr(p, k, v)
    await A.audit_ctx(ctx, A.BILLING_CHANGED, target_type="plan", target_id=code,
                      meta={k: str(v) for k, v in data.items()})
    return {"code": p.code.value, "name": p.name, "price_per_seat_inr": f"{p.price_per_seat_inr:.2f}",
            "min_seats": p.min_seats, "trial_days": p.trial_days, "features": p.features, "active": p.active}


# ----------------------------------------------------------------- users
@router.get("/users", summary="Users across tenants (read only)")
async def list_users(p: PageParams = Depends(page_params), tenant_id: uuid.UUID | None = None,
                     role: Role | None = None, q: str | None = Query(None, max_length=100), ctx: Ctx = SA) -> dict:
    stmt = select(User)
    if tenant_id:
        stmt = stmt.where(User.tenant_id == tenant_id)
    if role:
        stmt = stmt.where(User.role == role)
    if q:
        stmt = stmt.where(or_(User.name.ilike(f"%{q}%"), User.email.ilike(f"%{q}%")))
    return await paginate(ctx.db, stmt, p, {"created_at": User.created_at, "name": User.name, "id": User.id},
                          "-created_at", auth_svc.public_user)


@router.post("/users/{user_id}/reset-password", summary="Reset a client admin's (or super admin's) password; "
                                                        "temporary password returned once")
async def reset_password(user_id: uuid.UUID, ctx: Ctx = SA) -> dict:
    u = await ctx.db.get(User, user_id)
    if u is None:
        raise ApiError(404, "not_found", "User not found")
    if u.role not in (Role.client_admin, Role.super_admin):
        raise ApiError(403, "forbidden", "Super admins reset client admins and super admins only")
    if u.id == ctx.user_id:
        raise ApiError(400, "use_password_change", "Change your own password instead")
    return await auth_svc.reset_password(ctx.db, ctx, u)


@router.post("/super-admins", status_code=201, summary="Create another super admin (temporary password once)")
async def create_super_admin(body: SuperAdminCreateIn, ctx: Ctx = SA) -> dict:
    return await create_user(ctx.db, ctx, None, {"name": body.name, "email": body.email, "role": "super_admin",
                                                 "sub_role": "support" if body.support_only else None})


# ---------------------------------------------------------- usage & KPIs
@router.get("/kpis", responses=ex({"active_tenants": 12, "trials": 3, "paid_seats": 140, "mrr_inr": 139860.0,
                                    "revenue_month_inr": 98000.0, "cost_month_inr": 4200.5, "margin_pct": 95.7,
                                    "at_risk_tenants": 2}))
async def kpis(ctx: Ctx = SA) -> dict:
    return await platform.kpis(ctx.db, today())


@router.get("/usage", summary="Usage and cost per tenant (this month), margin")
async def usage(ctx: Ctx = SA_READ) -> dict:
    rows = await platform.tenant_rows(ctx.db, today())
    keep = ("id", "name", "plan", "seats_paid", "seats_used", "usage_month", "revenue_month_inr", "margin_month_inr")
    items = [{k: r[k] for k in keep if k in r} for r in rows]
    if ctx.sub_role == "support":
        for it in items:
            it.pop("revenue_month_inr", None)
            it.pop("margin_month_inr", None)
    return {"items": sorted(items, key=lambda r: -r["usage_month"]["ai_cost_inr"])}


@router.get("/revenue-by-month", summary="Seats, revenue and cost by month")
async def revenue_by_month(months: int = Query(12, ge=1, le=36), ctx: Ctx = SA) -> list[dict]:
    return await platform.by_month(ctx.db, today(), months)


# --------------------------------------------------------- device fleet
@router.get("/devices", summary="Device fleet across tenants (filter colour=red)")
async def fleet(p: PageParams = Depends(page_params), colour: str | None = Query(None, pattern="^(red|yellow|green|grey)$"),
                tenant_id: uuid.UUID | None = None, ctx: Ctx = SA_READ) -> dict:
    stmt = select(Device, User, Tenant).join(User, User.id == Device.user_id).join(Tenant, Tenant.id == Device.tenant_id)
    if tenant_id:
        stmt = stmt.where(Device.tenant_id == tenant_id)
    rows = (await ctx.db.execute(stmt.order_by(Device.last_heartbeat_at.desc().nulls_last()))).all()
    now = utcnow()
    items = [platform.device_out(d, u, t, now) for d, u, t in rows]
    if colour:
        items = [i for i in items if i["colour"] == colour]
    start = (p.page - 1) * p.size
    counts: dict[str, int] = {}
    for i in items:
        counts[i["colour"]] = counts.get(i["colour"], 0) + 1
    return {"items": items[start:start + p.size], "page": p.page, "size": p.size, "total": len(items),
            "has_more": start + p.size < len(items), "counts": counts}


def _dm_out(m: SupportedDeviceModel) -> dict:
    return {"id": str(m.id), "manufacturer": m.manufacturer, "model": m.model, "recording_paths": m.recording_paths,
            "filename_patterns": m.filename_patterns, "notes": m.notes, "is_supported": m.is_supported}


@router.get("/device-models")
async def list_device_models(ctx: Ctx = SA_READ) -> list[dict]:
    return [_dm_out(m) for m in (await ctx.db.execute(select(SupportedDeviceModel).order_by(
        SupportedDeviceModel.manufacturer, SupportedDeviceModel.model))).scalars()]


@router.post("/device-models", status_code=201)
async def create_device_model(body: DeviceModelIn, ctx: Ctx = SA) -> dict:
    import re
    for pat in body.filename_patterns:
        try:
            re.compile(pat)
        except re.error as exc:
            raise ApiError(400, "invalid_pattern", f"Invalid regex: {pat}") from exc
    m = SupportedDeviceModel(id=uuid.uuid4(), **body.model_dump())
    ctx.db.add(m)
    await ctx.db.flush()
    return _dm_out(m)


@router.put("/device-models/{model_id}")
async def update_device_model(model_id: uuid.UUID, body: DeviceModelIn, ctx: Ctx = SA) -> dict:
    m = await ctx.db.get(SupportedDeviceModel, model_id)
    if m is None:
        raise ApiError(404, "not_found", "Device model not found")
    for k, v in body.model_dump().items():
        setattr(m, k, v)
    return _dm_out(m)


@router.delete("/device-models/{model_id}", status_code=204, response_class=Response, response_model=None)
async def delete_device_model(model_id: uuid.UUID, ctx: Ctx = SA) -> None:
    m = await ctx.db.get(SupportedDeviceModel, model_id)
    if m is None:
        raise ApiError(404, "not_found", "Device model not found")
    await ctx.db.delete(m)


# ---------------------------------------------------------- app releases
@router.post("/releases/upload-url", summary="Pre-signed PUT URL to upload an APK to the releases bucket")
async def release_upload_url(body: ReleaseUploadIn, ctx: Ctx = SA) -> dict:
    key = f"apk/{body.version_code}-{body.version_name}.apk".replace(" ", "_")
    return upload_url("releases", key, "application/vnd.android.package-archive")


async def _release_out(ctx: Ctx, r: AppRelease) -> dict:
    total, updated = (await ctx.db.execute(select(func.count(), func.count().filter(
        Device.app_version >= r.version_code)).where(Device.status == DeviceStatus.active))).one()
    return {"id": str(r.id), "version_code": r.version_code, "version_name": r.version_name,
            "apk_s3_key": r.apk_s3_key, "min_supported": r.min_supported, "force_update": r.force_update,
            "notes": r.notes, "published": r.published, "created_at": iso(r.created_at),
            "devices_total": total, "devices_updated": updated,
            "devices_updated_pct": round(updated / total * 100, 1) if total else None}


@router.post("/releases", status_code=201)
async def create_release(body: ReleaseIn, ctx: Ctx = SA) -> dict:
    if await s3_storage.head("releases", body.apk_s3_key) is None:
        raise ApiError(400, "apk_not_uploaded", "Upload the APK with the pre-signed URL first")
    if body.min_supported > body.version_code:
        raise ApiError(400, "invalid_min_supported", "min_supported cannot exceed version_code")
    r = AppRelease(id=uuid.uuid4(), **body.model_dump())
    ctx.db.add(r)
    await ctx.db.flush()
    from app.middleware.version_gate import invalidate_minimum
    await invalidate_minimum()
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="app_release", target_id=r.id,
                      meta={"version_code": r.version_code, "min_supported": r.min_supported})
    return await _release_out(ctx, r)


@router.get("/releases")
async def list_releases(ctx: Ctx = SA_READ) -> list[dict]:
    rows = (await ctx.db.execute(select(AppRelease).order_by(AppRelease.version_code.desc()))).scalars().all()
    return [await _release_out(ctx, r) for r in rows]


@router.patch("/releases/{release_id}")
async def update_release(release_id: uuid.UUID, body: ReleaseUpdateIn, ctx: Ctx = SA) -> dict:
    r = await ctx.db.get(AppRelease, release_id)
    if r is None:
        raise ApiError(404, "not_found", "Release not found")
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(r, k, v)
    from app.middleware.version_gate import invalidate_minimum
    await invalidate_minimum()
    return await _release_out(ctx, r)


# --------------------------------------------------------- AI model config
def _ai_out(m: AIModelConfig) -> dict:
    return {"purpose": m.purpose, "provider": m.provider, "model": m.model, "temperature": float(m.temperature),
            "max_tokens": m.max_tokens, "thinking_budget": m.thinking_budget,
            "input_price_per_m_usd": float(m.input_price_per_m_usd),
            "audio_input_price_per_m_usd": float(m.audio_input_price_per_m_usd),
            "output_price_per_m_usd": float(m.output_price_per_m_usd), "enabled": m.enabled,
            "validated_at": iso(m.validated_at)}


@router.get("/ai-models", summary="Diala AI model configuration (no deploy needed to change)")
async def list_ai_models(ctx: Ctx = SA) -> list[dict]:
    return [_ai_out(m) for m in (await ctx.db.execute(select(AIModelConfig).order_by(AIModelConfig.purpose))).scalars()]


@router.patch("/ai-models/{purpose}")
async def update_ai_model(purpose: str, body: AIModelUpdateIn, ctx: Ctx = SA) -> dict:
    m = (await ctx.db.execute(select(AIModelConfig).where(AIModelConfig.purpose == purpose))).scalars().first()
    if m is None:
        raise ApiError(404, "not_found", "Unknown purpose")
    data = body.model_dump(exclude_unset=True)
    if "model" in data:
        from app.services.ai_config import check_model_exists
        ok = await check_model_exists(data["model"])
        if ok is False:
            raise ApiError(400, "unknown_model", f"Model {data['model']} is not available for this API key")
        m.validated_at = utcnow() if ok else None
    for k, v in data.items():
        setattr(m, k, v)
    from app.services.ai_config import invalidate_cache
    await invalidate_cache()
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="ai_model_config", target_id=purpose,
                      meta={k: str(v) for k, v in data.items()})
    return _ai_out(m)


# --------------------------------------------------------- support access
def _grant_out(g: SupportAccessGrant) -> dict:
    return {"id": str(g.id), "tenant_id": str(g.tenant_id), "super_admin_id": str(g.super_admin_id),
            "granted_by": iso(g.granted_by), "reason": g.reason, "requested_hours": g.requested_hours,
            "status": g.status.value, "starts_at": iso(g.starts_at), "ends_at": iso(g.ends_at),
            "revoked_at": iso(g.revoked_at), "active": bool(g.status == RequestStatus.approved and g.ends_at
                                                            and g.ends_at > utcnow() and not g.revoked_at)}


@router.post("/support-access", status_code=201, summary="Request support access; the tenant's admin approves")
async def request_support(body: SupportAccessRequestIn, ctx: Ctx = SA) -> dict:
    t = await _tenant(ctx, body.tenant_id)
    g = SupportAccessGrant(id=uuid.uuid4(), tenant_id=t.id, super_admin_id=ctx.user_id, reason=body.reason,
                           requested_hours=body.hours, status=RequestStatus.pending)
    ctx.db.add(g)
    await ctx.db.flush()
    admins = await inbox.client_admin_ids(ctx.db, t.id)
    await inbox.push_many(ctx.db, t.id, admins, "support_access_request",
                          "Menntun support is asking for temporary access",
                          {"grant_id": str(g.id), "reason": body.reason, "hours": body.hours},
                          dedupe_prefix=f"sar:{g.id}")
    return _grant_out(g)


@router.get("/support-access")
async def list_support(active_only: bool = False, ctx: Ctx = SA) -> list[dict]:
    stmt = select(SupportAccessGrant).order_by(SupportAccessGrant.created_at.desc()).limit(200)
    if active_only:
        now = utcnow()
        stmt = stmt.where(SupportAccessGrant.status == RequestStatus.approved, SupportAccessGrant.ends_at > now,
                          SupportAccessGrant.revoked_at.is_(None))
    return [_grant_out(g) for g in (await ctx.db.execute(stmt)).scalars()]


# ------------------------------------------------------ health / audit / ops
@router.get("/system-health", responses=ex({"window": "24h", "failed_uploads": 3, "failed_ai_jobs": 1,
                                             "webhook_errors": 0, "capture_rate": 96.2}))
async def system_health(ctx: Ctx = SA_READ) -> dict:
    return await platform.system_health(ctx.db)


@router.get("/metrics", summary="Queue depth, job failures, webhook lag, AI cost today")
async def metrics(ctx: Ctx = SA_READ) -> dict:
    return await platform.ops_metrics(ctx.db)


def audit_out(a: AuditLog) -> dict:
    return {"id": str(a.id), "tenant_id": iso(a.tenant_id), "actor_id": iso(a.actor_id), "actor_role": a.actor_role,
            "action": a.action, "target_type": a.target_type, "target_id": a.target_id, "ip": a.ip,
            "device_id": a.device_id, "meta": a.meta, "occurred_at": iso(a.occurred_at)}


@router.get("/audit", summary="Audit log (all tenants)")
async def audit_log(p: PageParams = Depends(page_params), tenant_id: uuid.UUID | None = None,
                    action: str | None = None, actor_id: uuid.UUID | None = None, ctx: Ctx = SA) -> dict:
    stmt = select(AuditLog)
    if tenant_id:
        stmt = stmt.where(AuditLog.tenant_id == tenant_id)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if actor_id:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    return await paginate(ctx.db, stmt, p, {"occurred_at": AuditLog.occurred_at, "id": AuditLog.id},
                          "-occurred_at", audit_out)


@router.get("/digest/preview", summary="Preview of today's super-admin daily digest")
async def digest_preview(ctx: Ctx = SA) -> dict:
    from app.services.digest import build_digest
    return await build_digest(ctx.db, today())
