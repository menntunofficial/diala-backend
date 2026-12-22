"""Usage & cost roll-up (01:00 IST) and tenant health tags (01:30 IST)."""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.bootstrap import s3_storage
from app.database import admin_session
from app.enums import DeviceStatus, Role, SubscriptionStatus, TenantStatus, UserStatus
from app.models_calls import Call, CallAIResult
from app.models_ops import UsageDailyTenant
from app.models_tenancy import Device, Subscription, Tenant, User
from app.models_whatsapp import WhatsappMessage
from app.services.platform import device_colour
from app.utils.time import day_bounds_utc, local_today, utcnow


async def rollup_tenant(db: Any, tenant: Tenant, d: date, with_storage: bool = True) -> dict[str, Any]:
    start, end = day_bounds_utc(d, tenant.timezone)
    secs, cost, n = (await db.execute(select(func.coalesce(func.sum(CallAIResult.audio_seconds), 0),
                                             func.coalesce(func.sum(CallAIResult.cost_inr), 0), func.count()).where(
        CallAIResult.tenant_id == tenant.id, CallAIResult.created_at >= start, CallAIResult.created_at < end))).one()
    calls = (await db.execute(select(func.count()).select_from(Call).where(
        Call.tenant_id == tenant.id, Call.created_at >= start, Call.created_at < end))).scalar() or 0
    active = (await db.execute(select(func.count(func.distinct(Call.user_id))).where(
        Call.tenant_id == tenant.id, Call.started_at >= start, Call.started_at < end))).scalar() or 0
    wa_n, wa_cost = (await db.execute(select(func.count(), func.coalesce(func.sum(WhatsappMessage.cost_inr), 0))
                                      .where(WhatsappMessage.tenant_id == tenant.id, WhatsappMessage.sent_at >= start,
                                             WhatsappMessage.sent_at < end))).one()
    storage_gb = Decimal(0)
    if with_storage:
        total = 0
        for b in ("recordings", "media", "exports"):
            try:
                total += await s3_storage.prefix_size_bytes(b, f"t/{tenant.id}/")  # type: ignore[arg-type]
            except Exception:  # noqa: BLE001
                pass
        storage_gb = Decimal(total) / Decimal(1024 ** 3)
    vals = {"ai_minutes": Decimal(secs) / 60, "ai_cost_inr": Decimal(cost), "ai_calls": n,
            "storage_gb": storage_gb.quantize(Decimal("0.0001")), "wa_messages": wa_n, "wa_cost_inr": Decimal(wa_cost),
            "calls_synced": calls, "active_users": active}
    await db.execute(insert(UsageDailyTenant).values(id=uuid.uuid4(), tenant_id=tenant.id, date=d, **vals)
                     .on_conflict_do_update(index_elements=["tenant_id", "date"], set_=vals))
    return vals


async def usage_rollup(now: Any = None) -> int:
    async with admin_session() as db:
        tenants = (await db.execute(select(Tenant).where(Tenant.status != TenantStatus.closed))).scalars().all()
        for t in tenants:
            d = local_today(t.timezone, now) - timedelta(days=1)
            await rollup_tenant(db, t, d)
        return len(tenants)


async def health_tag(db: Any, tenant: Tenant, now: Any = None) -> str:
    """Payment due > Device issues > Low usage > Healthy."""
    now = now or utcnow()
    today = local_today(tenant.timezone, now)
    sub = (await db.execute(select(Subscription).where(Subscription.tenant_id == tenant.id,
                                                       Subscription.is_current.is_(True)))).scalars().first()
    if sub is not None and (sub.status in (SubscriptionStatus.due, SubscriptionStatus.overdue)
                            or (sub.status != SubscriptionStatus.trial and sub.period_end < today)):
        return "Payment due"
    devs = (await db.execute(select(Device).where(Device.tenant_id == tenant.id,
                                                  Device.status == DeviceStatus.active))).scalars().all()
    if devs and sum(1 for d in devs if device_colour(d, now)[0] == "red") / len(devs) >= 0.3:
        return "Device issues"
    seats = (await db.execute(select(func.count()).select_from(User).where(
        User.tenant_id == tenant.id, User.role == Role.telecaller, User.status == UserStatus.active))).scalar() or 0
    week = (await db.execute(select(func.count()).select_from(Call).where(
        Call.tenant_id == tenant.id, Call.started_at >= now - timedelta(days=7)))).scalar() or 0
    if seats and week / seats < 50:  # fewer than ~10 calls per telecaller per working day
        return "Low usage"
    return "Healthy"


async def tenant_health(now: Any = None) -> dict[str, int]:
    counts: dict[str, int] = {}
    async with admin_session() as db:
        tenants = (await db.execute(select(Tenant).where(Tenant.status != TenantStatus.closed))).scalars().all()
        for t in tenants:
            tag = await health_tag(db, t, now)
            if tag != t.health_tag and tag != "Healthy":
                from app.services import ops_alerts
                ops_alerts.notify("tenants", f"{t.name}: {tag}", f"Tenant health changed to {tag}.",
                                  dedupe_key=f"health:{t.id}:{tag}", window_seconds=7 * 86400)
            t.health_tag = tag
            counts[tag] = counts.get(tag, 0) + 1
    return counts
