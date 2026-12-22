"""Tenant lifecycle (super admin): create with owner, plan/seats/trial,
suspend / reactivate / close, exit flow."""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import Plan, Role, SubscriptionStatus, TenantStatus, UserStatus
from app.errors import ApiError
from app.models_tenancy import PlanConfig, Subscription, Tenant, User
from app.services import audit as A
from app.services import ops_alerts
from app.services.reference_data import seed_tenant_lookups
from app.services.users import create_user
from app.utils.phone import try_normalize
from app.utils.time import DEFAULT_WORKING_HOURS, local_today, utcnow


async def create_tenant(db: AsyncSession, ctx: Any, data: dict[str, Any]) -> dict[str, Any]:
    plan = Plan(data.get("plan", "pro"))
    cfg = (await db.execute(select(PlanConfig).where(PlanConfig.code == plan))).scalars().first()
    trial_days = data.get("trial_days") or (cfg.trial_days if cfg else 14)
    seats = int(data.get("seats_paid") or (cfg.min_seats if cfg else 3))
    now = utcnow()
    tenant = Tenant(id=uuid.uuid4(), name=data["name"].strip(), legal_name=data.get("legal_name"),
                    gst_number=data.get("gst_number"), address=data.get("address"),
                    timezone=data.get("timezone") or "Asia/Kolkata",
                    summary_language=data.get("summary_language") or "hinglish",
                    working_hours=data.get("working_hours") or DEFAULT_WORKING_HOURS, plan=plan, seats_paid=seats,
                    trial_ends_at=now + timedelta(days=trial_days), status=TenantStatus.trial, settings={},
                    owner_phone=try_normalize(data["owner"].get("phone")))
    db.add(tenant)
    await db.flush()
    await seed_tenant_lookups(db, tenant.id)
    today = local_today(tenant.timezone)
    db.add(Subscription(id=uuid.uuid4(), tenant_id=tenant.id, plan=plan, seats=seats, period_start=today,
                        period_end=today + timedelta(days=trial_days), amount_inr=0,
                        status=SubscriptionStatus.trial, is_current=True, notes="Trial"))
    owner = data["owner"]
    created = await create_user(db, ctx, tenant, {"name": owner["name"], "email": owner["email"],
                                                  "phone": owner.get("phone"), "role": Role.client_admin.value})
    await A.audit(db, A.TENANT_CREATED, tenant_id=tenant.id, actor_id=ctx.user_id, actor_role=ctx.role.value,
                  target_type="tenant", target_id=tenant.id, ip=ctx.ip, meta={"plan": plan.value, "seats": seats})
    ops_alerts.notify("tenants", f"New tenant: {tenant.name}",
                      f"Tenant {tenant.name} created on {plan.value} with {seats} seats, trial {trial_days} days.")
    return {"tenant": tenant_out(tenant), "owner": created["user"],
            "owner_temporary_password": created["temporary_password"],
            "temporary_password_expires_at": created["temporary_password_expires_at"],
            "note": created["note"]}


async def set_status(db: AsyncSession, ctx: Any, tenant: Tenant, status: TenantStatus, reason: str | None) -> Tenant:
    old = tenant.status
    tenant.status = status
    await A.audit(db, A.TENANT_STATUS_CHANGED, tenant_id=tenant.id, actor_id=ctx.user_id, actor_role=ctx.role.value,
                  target_type="tenant", target_id=tenant.id, ip=ctx.ip,
                  meta={"from": old.value, "to": status.value, "reason": reason})
    if status in (TenantStatus.suspended, TenantStatus.closed):
        from app.models_tenancy import RefreshToken
        if status == TenantStatus.closed:
            await db.execute(update(RefreshToken).where(RefreshToken.tenant_id == tenant.id,
                                                        RefreshToken.revoked_at.is_(None))
                             .values(revoked_at=utcnow()))
        cur = (await db.execute(select(Subscription).where(Subscription.tenant_id == tenant.id,
                                                           Subscription.is_current.is_(True)))).scalars().first()
        if cur is not None and status == TenantStatus.suspended:
            cur.status = SubscriptionStatus.suspended
    ops_alerts.notify("tenants", f"Tenant {tenant.name}: {old.value} -> {status.value}", reason or "")
    return tenant


async def start_exit(db: AsyncSession, ctx: Any, tenant: Tenant) -> dict[str, Any]:
    """Full export, then deletion 30 days later (retention job)."""
    now = utcnow()
    if tenant.exit_requested_at is None:
        tenant.exit_requested_at = now
        tenant.exit_delete_after = now + timedelta(days=30)
    await A.audit(db, A.EXIT_REQUESTED, tenant_id=tenant.id, actor_id=ctx.user_id, actor_role=ctx.role.value,
                  target_type="tenant", target_id=tenant.id, ip=ctx.ip,
                  meta={"delete_after": tenant.exit_delete_after.isoformat()})  # type: ignore[union-attr]
    from app.models_leads import ExportJob
    from app.enums import JobStatus
    job = ExportJob(id=uuid.uuid4(), tenant_id=tenant.id, requested_by=ctx.user_id, type="tenant_exit",
                    format="zip", params={}, status=JobStatus.queued)
    db.add(job)
    await db.flush()
    ops_alerts.notify("tenants", f"Exit requested: {tenant.name}",
                      f"Full export started; data deletion scheduled after {tenant.exit_delete_after:%Y-%m-%d}.")
    return {"export_job_id": str(job.id), "delete_after": tenant.exit_delete_after.isoformat()}  # type: ignore


def tenant_out(t: Tenant) -> dict[str, Any]:
    return {"id": str(t.id), "name": t.name, "legal_name": t.legal_name, "gst_number": t.gst_number,
            "address": t.address, "timezone": t.timezone, "summary_language": t.summary_language.value,
            "working_hours": t.working_hours, "plan": t.plan.value, "seats_paid": t.seats_paid,
            "trial_ends_at": t.trial_ends_at.isoformat() if t.trial_ends_at else None,
            "renewal_date": t.renewal_date.isoformat() if t.renewal_date else None, "status": t.status.value,
            "health_tag": t.health_tag, "settings": t.settings, "ai_minutes_cap": t.ai_minutes_cap,
            "exit_requested_at": t.exit_requested_at.isoformat() if t.exit_requested_at else None,
            "exit_delete_after": t.exit_delete_after.isoformat() if t.exit_delete_after else None,
            "created_at": t.created_at.isoformat() if t.created_at else None}


async def owner_of(db: AsyncSession, tenant_id: uuid.UUID) -> User | None:
    return (await db.execute(select(User).where(User.tenant_id == tenant_id, User.role == Role.client_admin,
                                                User.status == UserStatus.active)
                             .order_by(User.created_at))).scalars().first()


def today_ist() -> date:
    return local_today("Asia/Kolkata")
