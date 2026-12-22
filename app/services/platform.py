"""Super-admin platform views: tenant list with health/seats/usage/payment,
usage & cost & margin, platform KPIs, device fleet, system health, metrics."""
from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import (AIStatus, Direction, DeviceStatus, JobStatus, RecordingStatus, Role, SubscriptionStatus,
                       TenantStatus, UserStatus)
from app.models_calls import Call
from app.models_leads import ExportJob, ImportJob
from app.models_ops import UsageDailyTenant, WebhookEvent
from app.models_tenancy import Device, PaymentReceived, Subscription, Tenant, User
from app.services.listing import iso
from app.services.subscriptions import plan_prices
from app.utils.time import utcnow

D0 = Decimal("0")


def month_start(d: date) -> date:
    return d.replace(day=1)


def add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    return date(d.year + m // 12, m % 12 + 1, 1)


async def tenant_rows(db: AsyncSession, today: date, tenant_ids: list[uuid.UUID] | None = None) -> list[dict]:
    q = select(Tenant)
    if tenant_ids is not None:
        q = q.where(Tenant.id.in_(tenant_ids))
    tenants = (await db.execute(q)).scalars().all()
    ids = [t.id for t in tenants]
    if not ids:
        return []
    seats_used = dict((await db.execute(select(User.tenant_id, func.count()).where(
        User.tenant_id.in_(ids), User.role == Role.telecaller, User.status == UserStatus.active)
        .group_by(User.tenant_id))).all())
    subs = {s.tenant_id: s for s in (await db.execute(select(Subscription).where(
        Subscription.tenant_id.in_(ids), Subscription.is_current.is_(True)))).scalars()}
    m0 = month_start(today)
    usage = {r[0]: r for r in (await db.execute(select(
        UsageDailyTenant.tenant_id, func.coalesce(func.sum(UsageDailyTenant.ai_minutes), 0),
        func.coalesce(func.sum(UsageDailyTenant.ai_cost_inr), 0), func.max(UsageDailyTenant.storage_gb),
        func.coalesce(func.sum(UsageDailyTenant.calls_synced), 0))
        .where(UsageDailyTenant.tenant_id.in_(ids), UsageDailyTenant.date >= m0)
        .group_by(UsageDailyTenant.tenant_id))).all()}
    paid = dict((await db.execute(select(PaymentReceived.tenant_id, func.sum(PaymentReceived.amount)).where(
        PaymentReceived.tenant_id.in_(ids), PaymentReceived.date >= m0).group_by(PaymentReceived.tenant_id))).all())
    out = []
    for t in tenants:
        s = subs.get(t.id)
        u = usage.get(t.id)
        cost = Decimal(u[2]) if u else D0
        rev = Decimal(paid.get(t.id) or 0)
        out.append({
            "id": str(t.id), "name": t.name, "status": t.status.value, "plan": t.plan.value,
            "health_tag": t.health_tag or "Healthy", "seats_paid": s.seats if s else t.seats_paid,
            "seats_used": int(seats_used.get(t.id, 0)),
            "payment_status": s.status.value if s else None, "period_end": iso(s.period_end) if s else None,
            "trial_ends_at": iso(t.trial_ends_at),
            "usage_month": {"ai_minutes": float(u[1]) if u else 0.0, "ai_cost_inr": float(cost),
                            "storage_gb": float(u[3] or 0) if u else 0.0, "calls": int(u[4]) if u else 0},
            "revenue_month_inr": float(rev), "margin_month_inr": float(rev - cost),
            "created_at": iso(t.created_at)})
    return out


async def kpis(db: AsyncSession, today: date) -> dict[str, Any]:
    prices = await plan_prices(db)
    m0 = month_start(today)
    counts = dict((await db.execute(select(Tenant.status, func.count()).group_by(Tenant.status))).all())
    subs = (await db.execute(select(Subscription).join(Tenant, Tenant.id == Subscription.tenant_id).where(
        Subscription.is_current.is_(True), Tenant.status.notin_([TenantStatus.closed])))).scalars().all()
    paid_subs = [s for s in subs if s.status in (SubscriptionStatus.active, SubscriptionStatus.due,
                                                 SubscriptionStatus.overdue)]
    mrr = sum((prices.get(s.plan.value, D0) * s.seats for s in paid_subs), D0)
    revenue = (await db.execute(select(func.coalesce(func.sum(PaymentReceived.amount), 0)).where(
        PaymentReceived.date >= m0))).scalar() or D0
    cost = (await db.execute(select(func.coalesce(func.sum(UsageDailyTenant.ai_cost_inr), 0)).where(
        UsageDailyTenant.date >= m0))).scalar() or D0
    at_risk = (await db.execute(select(func.count()).select_from(Tenant).where(
        Tenant.health_tag.in_(["Low usage", "Payment due", "Device issues"]),
        Tenant.status.notin_([TenantStatus.closed])))).scalar()
    revenue, cost = Decimal(revenue), Decimal(cost)
    return {
        "active_tenants": int(counts.get(TenantStatus.active, 0)) + int(counts.get(TenantStatus.past_due, 0)),
        "trials": int(counts.get(TenantStatus.trial, 0)), "suspended": int(counts.get(TenantStatus.suspended, 0)),
        "paid_seats": sum(s.seats for s in paid_subs), "mrr_inr": float(mrr), "revenue_month_inr": float(revenue),
        "cost_month_inr": float(cost),
        "margin_pct": float(round((revenue - cost) / revenue * 100, 1)) if revenue else None,
        "at_risk_tenants": int(at_risk or 0), "as_of": today.isoformat()}


async def by_month(db: AsyncSession, today: date, months: int = 12) -> list[dict[str, Any]]:
    start = add_months(month_start(today), -(months - 1))
    pm = func.date_trunc(literal_column("'month'"), PaymentReceived.date)
    um = func.date_trunc(literal_column("'month'"), UsageDailyTenant.date)
    rev = dict((await db.execute(select(pm, func.sum(PaymentReceived.amount))
                                 .where(PaymentReceived.date >= start).group_by(pm))).all())
    cost = dict((await db.execute(select(um, func.sum(UsageDailyTenant.ai_cost_inr))
                                  .where(UsageDailyTenant.date >= start).group_by(um))).all())
    subs = (await db.execute(select(Subscription).where(Subscription.period_end >= start))).scalars().all()
    out = []
    for i in range(months):
        m = add_months(start, i)
        nxt = add_months(m, 1)
        latest: dict[uuid.UUID, Subscription] = {}
        for sub in subs:
            if sub.status != SubscriptionStatus.trial and sub.period_start < nxt and sub.period_end >= m:
                cur = latest.get(sub.tenant_id)
                if cur is None or sub.created_at > cur.created_at:
                    latest[sub.tenant_id] = sub
        seats = sum(x.seats for x in latest.values())

        def pick(d: dict) -> float:
            for k, v in d.items():
                kd = k.date() if isinstance(k, datetime) else k
                if kd == m:
                    return float(v or 0)
            return 0.0
        out.append({"month": m.strftime("%Y-%m"), "paid_seats": seats, "revenue_inr": pick(rev),
                    "cost_inr": pick(cost)})
    return out


def device_colour(d: Device, now: datetime, silence_min: int = 30) -> tuple[str, str]:
    if d.status != DeviceStatus.active:
        return "grey", "Device not active"
    problems = []
    if d.last_heartbeat_at is None or (now - d.last_heartbeat_at) > timedelta(minutes=silence_min):
        problems.append("no heartbeat in the last 30 minutes")
    if d.recorder_enabled is False:
        problems.append("call recorder is off")
    if d.battery_optimisation_off is False:
        problems.append("battery optimisation is on")
    if d.setup_passed_at is None:
        problems.append("setup check not passed")
    severe = [f for f in (d.tamper_flags or []) if f not in ("battery_optimisation_on", "autostart_blocked")]
    if severe:
        problems.append(", ".join(f.replace("_", " ") for f in severe))
    if d.capture_rate_7d is not None and float(d.capture_rate_7d) < 85:
        problems.append(f"recording capture {float(d.capture_rate_7d):.0f}%")
    if problems:
        return "red", "; ".join(problems)
    if (d.storage_free_mb or 10_000) < 500 or (d.recordings_pending or 0) > 20:
        return "yellow", "low storage or many recordings waiting to upload"
    return "green", "Phone healthy"


def device_out(d: Device, user: User | None, tenant: Tenant | None, now: datetime) -> dict[str, Any]:
    colour, reason = device_colour(d, now)
    return {"id": str(d.id), "tenant_id": str(d.tenant_id), "tenant": tenant.name if tenant else None,
            "user_id": str(d.user_id), "user": user.name if user else None, "device_id": d.device_id,
            "model": d.model, "manufacturer": d.manufacturer, "android_version": d.android_version,
            "app_version": d.app_version, "permissions": d.permissions, "recorder_enabled": d.recorder_enabled,
            "battery_optimisation_off": d.battery_optimisation_off, "autostart_ok": d.autostart_ok,
            "storage_free_mb": d.storage_free_mb, "last_heartbeat_at": iso(d.last_heartbeat_at),
            "last_sync_at": iso(d.last_sync_at), "recordings_pending": d.recordings_pending,
            "capture_rate_7d": float(d.capture_rate_7d) if d.capture_rate_7d is not None else None,
            "status": d.status.value, "setup_passed_at": iso(d.setup_passed_at), "tamper_flags": d.tamper_flags,
            "colour": colour, "colour_reason": reason}


async def system_health(db: AsyncSession, now: datetime | None = None) -> dict[str, Any]:
    now = now or utcnow()
    since = now - timedelta(hours=24)
    failed_uploads = (await db.execute(select(func.count()).select_from(Call).where(
        Call.recording_status == RecordingStatus.missing, Call.started_at >= since))).scalar()
    failed_ai = (await db.execute(select(func.count()).select_from(Call).where(
        Call.ai_status == AIStatus.failed, Call.updated_at >= since))).scalar()
    webhook_errors = (await db.execute(select(func.count()).select_from(WebhookEvent).where(
        WebhookEvent.status == "failed", WebhookEvent.received_at >= since))).scalar()
    elig = and_(Call.duration_seconds >= 10, Call.direction.in_([Direction.outgoing, Direction.incoming]),
                Call.started_at >= since, Call.started_at < now - timedelta(hours=2))
    tot, cap = (await db.execute(select(func.count(), func.count().filter(
        Call.recording_status == RecordingStatus.uploaded)).where(elig))).one()
    failed_jobs = (await db.execute(select(func.count()).select_from(ImportJob).where(
        ImportJob.status == JobStatus.failed, ImportJob.updated_at >= since))).scalar() or 0
    failed_jobs += (await db.execute(select(func.count()).select_from(ExportJob).where(
        ExportJob.status == JobStatus.failed, ExportJob.updated_at >= since))).scalar() or 0
    per_tenant = (await db.execute(select(Call.tenant_id, func.count(), func.count().filter(
        Call.recording_status == RecordingStatus.uploaded)).where(elig).group_by(Call.tenant_id))).all()
    low = [{"tenant_id": str(t), "capture_rate": round(c / n * 100, 1)} for t, n, c in per_tenant if n and c / n < .85]
    return {"window": "24h", "failed_uploads": int(failed_uploads or 0), "failed_ai_jobs": int(failed_ai or 0),
            "webhook_errors": int(webhook_errors or 0), "failed_import_export_jobs": int(failed_jobs),
            "capture_rate": round(cap / tot * 100, 1) if tot else None, "tenants_below_85_capture": low}


async def ops_metrics(db: AsyncSession) -> dict[str, Any]:
    from app.services.ops_alerts import get_redis, lkey
    from app.workers.queue import inline, queue_depth
    depth = 0 if inline() else await queue_depth()
    failures = await get_redis().hgetall(lkey("ops", "job_failures"))
    lag = (await db.execute(select(func.max(func.extract("epoch", WebhookEvent.processed_at -
                                                         WebhookEvent.received_at))).where(
        WebhookEvent.received_at >= utcnow() - timedelta(hours=1)))).scalar()
    today = utcnow().date()
    ai_cost = (await db.execute(select(func.coalesce(func.sum(UsageDailyTenant.ai_cost_inr), 0)).where(
        UsageDailyTenant.date == today))).scalar()
    from app.models_calls import CallAIResult
    live_cost = (await db.execute(select(func.coalesce(func.sum(CallAIResult.cost_inr), 0)).where(
        CallAIResult.created_at >= datetime.combine(today, datetime.min.time()).replace(tzinfo=utcnow().tzinfo))
    )).scalar()
    return {"queue_depth": depth, "job_failures_last_hour": {k: int(v) for k, v in (failures or {}).items()},
            "webhook_lag_seconds_max_1h": float(lag) if lag is not None else None,
            "ai_cost_today_inr": float(max(Decimal(ai_cost or 0), Decimal(live_cost or 0)))}
