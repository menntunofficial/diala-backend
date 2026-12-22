"""Commission from ``commission_slabs`` rules (section 10.7).

Rule shapes:
    {"type": "flat", "amount": 5000}                      per booking
    {"type": "percent", "percent": 0.5}                   % of booking value
    {"type": "tiered", "period": "month",                 by booking count in the period
     "tiers": [{"min": 1, "max": 3, "amount": 3000},       (count includes this booking)
               {"min": 4, "max": null, "percent": 0.75}]}
Recomputed on booking create/update and when a slab changes. In a tiered
rule each booking is paid by its own position in the period (1st, 2nd, ...);
cancelling one shifts the later ones, so recompute walks the whole period of
that user in booking order.
"""
from __future__ import annotations

import uuid
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.models_tenancy import User
from app.models_work import Booking, CommissionSlab

Q = Decimal("0.01")


def validate_rules(rules: dict[str, Any]) -> None:
    t = rules.get("type")
    try:
        if t == "flat":
            assert Decimal(str(rules["amount"])) >= 0
        elif t == "percent":
            assert 0 <= Decimal(str(rules["percent"])) <= 100
        elif t == "tiered":
            assert rules.get("period", "month") in ("month", "week", "day")
            tiers = rules["tiers"]
            assert isinstance(tiers, list) and tiers
            for tier in tiers:
                assert int(tier["min"]) >= 1
                assert ("amount" in tier) != ("percent" in tier)
        else:
            raise AssertionError
    except (AssertionError, KeyError, TypeError, ValueError) as exc:
        raise ApiError(400, "invalid_commission_rules", "Commission rules are not valid") from exc


def _period_bounds(d: date, period: str) -> tuple[date, date]:
    from datetime import timedelta
    if period == "day":
        return d, d
    if period == "week":
        s = d - timedelta(days=d.weekday())
        return s, s + timedelta(days=6)
    s = d.replace(day=1)
    e = (s.replace(year=s.year + 1, month=1) if s.month == 12 else s.replace(month=s.month + 1)) - timedelta(days=1)
    return s, e


def compute(rules: dict[str, Any], value: Decimal, position: int) -> Decimal:
    t = rules.get("type")
    if t == "flat":
        out = Decimal(str(rules["amount"]))
    elif t == "percent":
        out = value * Decimal(str(rules["percent"])) / 100
    elif t == "tiered":
        out = Decimal(0)
        for tier in rules["tiers"]:
            lo, hi = int(tier["min"]), tier.get("max")
            if position >= lo and (hi is None or position <= int(hi)):
                out = Decimal(str(tier["amount"])) if "amount" in tier else value * Decimal(str(tier["percent"])) / 100
                break
    else:
        out = Decimal(0)
    return out.quantize(Q, ROUND_HALF_UP)


async def recompute_user_period(db: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID, on: date) -> None:
    user = await db.get(User, user_id)
    slab = await db.get(CommissionSlab, user.commission_slab_id) if user and user.commission_slab_id else None
    if slab is None:
        # tenant default: first slab named "default" if any
        slab = (await db.execute(select(CommissionSlab).where(CommissionSlab.tenant_id == tenant_id,
                                                              CommissionSlab.name.ilike("default")))).scalars().first()
    rules = slab.rules if slab else {}
    period = rules.get("period", "month") if rules.get("type") == "tiered" else "month"
    start, end = _period_bounds(on, period)
    bookings = (await db.execute(select(Booking).where(
        Booking.tenant_id == tenant_id, Booking.user_id == user_id, Booking.booked_on >= start,
        Booking.booked_on <= end).order_by(Booking.booked_on, Booking.created_at))).scalars().all()
    pos = 0
    for b in bookings:
        if b.cancelled:
            b.commission_amount = Decimal(0)
            continue
        pos += 1
        b.commission_amount = compute(rules, Decimal(b.booking_value or 0), pos) if rules else Decimal(0)


async def recompute_for_slab(db: AsyncSession, tenant_id: uuid.UUID, slab_id: uuid.UUID) -> None:
    users = (await db.execute(select(User.id).where(User.tenant_id == tenant_id,
                                                    User.commission_slab_id == slab_id))).scalars().all()
    for uid in users:
        months = (await db.execute(select(Booking.booked_on).where(Booking.user_id == uid).distinct())).scalars()
        seen = set()
        for d in months:
            k = (d.year, d.month, d.isocalendar()[1])
            if k not in seen:
                seen.add(k)
                await recompute_user_period(db, tenant_id, uid, d)
