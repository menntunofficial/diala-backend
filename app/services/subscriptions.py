"""Plans and subscriptions, managed by hand (no payment gateway).

Menntun invoices outside the app. The super admin sets plan / seats / period
/ status and records payments received. Overdue subscriptions only raise
reminders; suspension is a manual action (tenant becomes read-only).
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import Plan, SubscriptionStatus, TenantStatus
from app.errors import ApiError
from app.models_tenancy import PaymentReceived, PlanConfig, Subscription, Tenant
from app.services import audit as A
from app.services import ops_alerts
from app.services.listing import iso

TENANT_STATUS_FOR = {SubscriptionStatus.trial: TenantStatus.trial, SubscriptionStatus.active: TenantStatus.active,
                     SubscriptionStatus.due: TenantStatus.active, SubscriptionStatus.overdue: TenantStatus.past_due}


async def current(db: AsyncSession, tenant_id: uuid.UUID) -> Subscription | None:
    return (await db.execute(select(Subscription).where(Subscription.tenant_id == tenant_id,
                                                        Subscription.is_current.is_(True)))).scalars().first()


async def set_subscription(db: AsyncSession, ctx: Any, tenant: Tenant, data: dict[str, Any]) -> Subscription:
    plan = Plan(data["plan"])
    seats = int(data["seats"])
    if seats < 0:
        raise ApiError(400, "invalid_seats", "Seats cannot be negative")
    p_start: date = data["period_start"]
    p_end: date = data["period_end"]
    if p_end < p_start:
        raise ApiError(400, "invalid_period", "Period end must be after start")
    status = SubscriptionStatus(data["status"])
    old = await current(db, tenant.id)
    await db.execute(update(Subscription).where(Subscription.tenant_id == tenant.id,
                                                Subscription.is_current.is_(True)).values(is_current=False))
    await db.flush()
    sub = Subscription(id=uuid.uuid4(), tenant_id=tenant.id, plan=plan, seats=seats, period_start=p_start,
                       period_end=p_end, amount_inr=Decimal(str(data.get("amount_inr") or 0)), status=status,
                       is_current=True, notes=data.get("notes"))
    db.add(sub)
    tenant.plan = plan
    tenant.seats_paid = seats
    tenant.renewal_date = p_end
    if status == SubscriptionStatus.suspended:
        tenant.status = TenantStatus.suspended
    elif tenant.status not in (TenantStatus.closed, TenantStatus.suspended):
        tenant.status = TENANT_STATUS_FOR[status]
    meta = {"plan": plan.value, "seats": seats, "period": [p_start.isoformat(), p_end.isoformat()],
            "status": status.value, "amount_inr": str(sub.amount_inr),
            "previous": {"plan": old.plan.value, "seats": old.seats, "status": old.status.value} if old else None}
    await A.audit(db, A.BILLING_CHANGED, tenant_id=tenant.id, actor_id=ctx.user_id, actor_role=ctx.role.value,
                  target_type="subscription", target_id=sub.id, ip=ctx.ip, meta=meta)
    ops_alerts.notify("billing", f"Subscription updated: {tenant.name}",
                      f"{plan.value}, {seats} seats, {p_start} to {p_end}, status {status.value}, "
                      f"amount INR {sub.amount_inr}")
    return sub


async def record_payment(db: AsyncSession, ctx: Any, tenant: Tenant, data: dict[str, Any]) -> PaymentReceived:
    sub = await current(db, tenant.id)
    pay = PaymentReceived(id=uuid.uuid4(), tenant_id=tenant.id, subscription_id=sub.id if sub else None,
                          amount=Decimal(str(data["amount"])), date=data["date"], mode=data["mode"],
                          reference=data.get("reference"), recorded_by=ctx.user_id)
    db.add(pay)
    if sub is not None and data.get("mark_active") and sub.status in (SubscriptionStatus.due,
                                                                      SubscriptionStatus.overdue):
        sub.status = SubscriptionStatus.active
        if tenant.status == TenantStatus.past_due:
            tenant.status = TenantStatus.active
    await A.audit(db, A.BILLING_CHANGED, tenant_id=tenant.id, actor_id=ctx.user_id, actor_role=ctx.role.value,
                  target_type="payment", target_id=pay.id, ip=ctx.ip,
                  meta={"amount": str(pay.amount), "mode": str(pay.mode), "reference": pay.reference})
    ops_alerts.notify("billing", f"Payment recorded: {tenant.name}",
                      f"INR {pay.amount} via {pay.mode} on {pay.date} (ref {pay.reference or '-'})")
    return pay


async def renewals(db: AsyncSession, today: date, days: int = 7) -> dict[str, list[dict[str, Any]]]:
    rows = (await db.execute(select(Subscription, Tenant).join(Tenant, Tenant.id == Subscription.tenant_id).where(
        Subscription.is_current.is_(True), Tenant.status != TenantStatus.closed,
        Subscription.period_end <= today + timedelta(days=days)))).all()
    due, overdue = [], []
    for sub, t in rows:
        item = {"tenant_id": str(t.id), "tenant": t.name, "plan": sub.plan.value, "seats": sub.seats,
                "period_end": sub.period_end.isoformat(), "status": sub.status.value,
                "days_left": (sub.period_end - today).days, "amount_inr": str(sub.amount_inr)}
        (overdue if sub.period_end < today or sub.status == SubscriptionStatus.overdue else due).append(item)
    return {"due": sorted(due, key=lambda x: x["days_left"]), "overdue": sorted(overdue, key=lambda x: x["days_left"])}


async def plan_prices(db: AsyncSession) -> dict[str, Decimal]:
    return {p.code.value: p.price_per_seat_inr for p in (await db.execute(select(PlanConfig))).scalars()}


def sub_out(s: Subscription | None) -> dict[str, Any] | None:
    if s is None:
        return None
    return {"id": str(s.id), "plan": s.plan.value, "seats": s.seats, "period_start": iso(s.period_start),
            "period_end": iso(s.period_end), "amount_inr": str(s.amount_inr), "status": s.status.value,
            "notes": s.notes}


def payment_out(p: PaymentReceived) -> dict[str, Any]:
    return {"id": str(p.id), "amount": str(p.amount), "date": iso(p.date), "mode": iso(p.mode),
            "reference": p.reference, "recorded_by": iso(p.recorded_by), "created_at": iso(p.created_at)}
