"""Follow-ups, site visits, bookings, targets and attendance.

Follow-up rules (tenant timezone):
* ``due`` until ``due_at + grace`` (default 30 min), then ``overdue`` (cron).
* completed at or before ``due_at + grace``  -> ``done_on_time``; later -> ``done_late``
  with ``delay_minutes`` = minutes after ``due_at``.
* colour: green done on time, yellow due today, red overdue, blue scheduled later,
  grey cancelled.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import FollowupStatus, FollowupType, Period, Severity, TargetScope
from app.errors import ApiError
from app.models_leads import Lead
from app.models_tenancy import Tenant, User
from app.models_work import AttendanceDay, Booking, Followup, Holiday, Leave, SiteVisit, Target
from app.services import alerts
from app.services.assignment import add_event
from app.services.commission import recompute_user_period
from app.services.listing import iso
from app.services.tenant_settings import effective
from app.utils.phone import mask
from app.utils.time import local_today, tz, utcnow

GRACE_MIN = 30


def grace(tenant: Tenant) -> timedelta:
    return timedelta(minutes=int(effective(tenant.settings).get("followup_grace_min", GRACE_MIN)))


def followup_colour(f: Followup, tzname: str, now: datetime | None = None) -> tuple[str, str]:
    now = now or utcnow()
    if f.status == FollowupStatus.done_on_time:
        return "green", "Done on time"
    if f.status == FollowupStatus.done_late:
        return "yellow", f"Done {f.delay_minutes or 0} min late"
    if f.status == FollowupStatus.cancelled:
        return "grey", "Cancelled"
    if f.status == FollowupStatus.overdue:
        return "red", "Overdue"
    if f.due_at.astimezone(tz(tzname)).date() == local_today(tzname, now):
        return "yellow", "Due today"
    return "blue", "Scheduled"


def followup_out(f: Followup, tzname: str, lead: Lead | None = None, user_name: str | None = None) -> dict[str, Any]:
    colour, reason = followup_colour(f, tzname)
    return {"id": str(f.id), "lead_id": str(f.lead_id), "lead_name": lead.name if lead else None,
            "lead_phone": lead.phone if lead else None, "user_id": str(f.user_id), "user": user_name,
            "type": f.type.value, "due_at": iso(f.due_at), "status": f.status.value, "done_at": iso(f.done_at),
            "delay_minutes": f.delay_minutes, "note": f.note, "colour": colour, "colour_reason": reason}


async def refresh_next_followup(db: AsyncSession, lead: Lead) -> None:
    lead.next_followup_at = (await db.execute(select(func.min(Followup.due_at)).where(
        Followup.lead_id == lead.id, Followup.status.in_([FollowupStatus.due, FollowupStatus.overdue])))).scalar()


async def create_followup(db: AsyncSession, tenant: Tenant, lead: Lead, user_id: uuid.UUID, type_: FollowupType | str,
                          due_at: datetime, note: str | None, actor_id: uuid.UUID | None,
                          source_call_id: uuid.UUID | None = None) -> Followup:
    if due_at.tzinfo is None:
        raise ApiError(400, "timezone_required", "due_at must include a timezone offset")
    f = Followup(id=uuid.uuid4(), tenant_id=tenant.id, lead_id=lead.id, user_id=user_id, type=FollowupType(type_),
                 due_at=due_at, status=FollowupStatus.due, note=note, created_by=actor_id,
                 source_call_id=source_call_id)
    db.add(f)
    await db.flush()
    await refresh_next_followup(db, lead)
    await add_event(db, tenant.id, lead.id, "followup", actor_id, {"followup_id": str(f.id), "due_at": iso(due_at),
                                                                    "type": f.type.value})
    return f


def completion_status(f: Followup, done_at: datetime, g: timedelta) -> tuple[FollowupStatus, int]:
    delay = int(max(0, (done_at - f.due_at).total_seconds()) // 60)
    return (FollowupStatus.done_on_time if done_at <= f.due_at + g else FollowupStatus.done_late), delay


async def complete_followup(db: AsyncSession, tenant: Tenant, f: Followup, actor_id: uuid.UUID,
                            done_at: datetime | None = None, note: str | None = None) -> Followup:
    if f.status in (FollowupStatus.done_on_time, FollowupStatus.done_late, FollowupStatus.cancelled):
        return f
    done_at = done_at or utcnow()
    f.status, f.delay_minutes = completion_status(f, done_at, grace(tenant))
    f.done_at = done_at
    if note:
        f.note = (f.note + "\n" if f.note else "") + note
    lead = await db.get(Lead, f.lead_id)
    if lead is not None:
        await refresh_next_followup(db, lead)
        await add_event(db, tenant.id, lead.id, "followup_done", actor_id,
                        {"followup_id": str(f.id), "status": f.status.value, "delay_minutes": f.delay_minutes})
    await alerts.resolve_by_key(db, tenant.id, f"followup_overdue:{f.id}")
    return f


async def reschedule(db: AsyncSession, tenant: Tenant, f: Followup, due_at: datetime, actor_id: uuid.UUID,
                     note: str | None) -> Followup:
    if f.status not in (FollowupStatus.due, FollowupStatus.overdue):
        raise ApiError(409, "followup_closed", "This follow-up is already closed")
    old = f.due_at
    f.due_at = due_at
    f.status = FollowupStatus.due if due_at + grace(tenant) > utcnow() else FollowupStatus.overdue
    if note:
        f.note = (f.note + "\n" if f.note else "") + note
    lead = await db.get(Lead, f.lead_id)
    if lead is not None:
        await refresh_next_followup(db, lead)
        await add_event(db, tenant.id, lead.id, "followup_rescheduled", actor_id,
                        {"followup_id": str(f.id), "from": iso(old), "to": iso(due_at)})
    if f.status == FollowupStatus.due:
        await alerts.resolve_by_key(db, tenant.id, f"followup_overdue:{f.id}")
    return f


async def mark_overdue(db: AsyncSession, tenant: Tenant, now: datetime | None = None) -> int:
    """due -> overdue after the grace period; one red dashboard alert per follow-up."""
    now = now or utcnow()
    rows = (await db.execute(select(Followup, Lead, User).join(Lead, Lead.id == Followup.lead_id)
                             .join(User, User.id == Followup.user_id).where(
        Followup.tenant_id == tenant.id, Followup.status == FollowupStatus.due,
        Followup.due_at < now - grace(tenant)))).all()
    for f, lead, user in rows:
        f.status = FollowupStatus.overdue
        await alerts.raise_alert(
            db, tenant.id, "followup_overdue", Severity.red,
            f"Diala noticed {user.name}'s follow-up with {lead.name or mask(lead.phone)} is overdue.",
            "Follow-up not done on time", f"followup_overdue:{f.id}", user_id=user.id, lead_id=lead.id)
    return len(rows)


# --------------------------------------------------------------- site visits
def visit_out(v: SiteVisit, lead: Lead | None = None) -> dict[str, Any]:
    now = utcnow()
    if v.cancelled:
        colour, reason = "grey", "Cancelled"
    elif v.checkin_at:
        colour, reason = "green", "Visit done"
    elif v.scheduled_at < now - timedelta(hours=2):
        colour, reason = "red", "Visit time passed without check-in"
    else:
        colour, reason = "blue", "Scheduled"
    return {"id": str(v.id), "lead_id": str(v.lead_id), "lead_name": lead.name if lead else None,
            "user_id": str(v.user_id), "project_id": iso(v.project_id), "scheduled_at": iso(v.scheduled_at),
            "checkin_at": iso(v.checkin_at), "checkin_lat": float(v.checkin_lat) if v.checkin_lat else None,
            "checkin_lng": float(v.checkin_lng) if v.checkin_lng else None,
            "has_photo": bool(v.checkin_photo_s3_key), "outcome": v.outcome, "outcome_note": v.outcome_note,
            "colour": colour, "colour_reason": reason}


async def create_visit(db: AsyncSession, tenant: Tenant, lead: Lead, user_id: uuid.UUID, scheduled_at: datetime,
                       project_id: uuid.UUID | None, actor_id: uuid.UUID) -> SiteVisit:
    f = await create_followup(db, tenant, lead, user_id, FollowupType.site_visit, scheduled_at,
                              "Site visit", actor_id)
    v = SiteVisit(id=uuid.uuid4(), tenant_id=tenant.id, lead_id=lead.id, user_id=user_id,
                  project_id=project_id or lead.project_id, scheduled_at=scheduled_at, followup_id=f.id)
    db.add(v)
    if lead.status in ("New", "Contacted", "Interested"):
        lead.status = "Site visit scheduled"
    await add_event(db, tenant.id, lead.id, "site_visit_scheduled", actor_id,
                    {"visit_id": str(v.id), "scheduled_at": iso(scheduled_at)})
    return v


async def checkin_visit(db: AsyncSession, tenant: Tenant, v: SiteVisit, lat: Decimal, lng: Decimal,
                        photo_key: str | None, actor_id: uuid.UUID) -> SiteVisit:
    if v.checkin_at:
        return v
    if photo_key and not photo_key.startswith(f"t/{tenant.id}/visits/{v.id}/"):
        raise ApiError(400, "invalid_photo_key", "Upload the photo with the visit's upload URL")
    v.checkin_at, v.checkin_lat, v.checkin_lng, v.checkin_photo_s3_key = utcnow(), lat, lng, photo_key
    lead = await db.get(Lead, v.lead_id)
    if lead is not None and lead.status in ("Site visit scheduled", "New", "Contacted", "Interested"):
        lead.status = "Site visit done"
    if v.followup_id:
        f = await db.get(Followup, v.followup_id)
        if f is not None:
            await complete_followup(db, tenant, f, actor_id, v.checkin_at)
    await add_event(db, tenant.id, v.lead_id, "site_visit_done", actor_id, {"visit_id": str(v.id)})
    return v


# ----------------------------------------------------------------- bookings
def booking_out(b: Booking, names: dict | None = None) -> dict[str, Any]:
    return {"id": str(b.id), "lead_id": str(b.lead_id), "user_id": str(b.user_id),
            "user": (names or {}).get(b.user_id), "project_id": iso(b.project_id), "unit": b.unit,
            "booking_value": float(b.booking_value), "booked_on": iso(b.booked_on),
            "commission_amount": float(b.commission_amount), "cancelled": b.cancelled,
            "colour": "grey" if b.cancelled else "green", "colour_reason": "Cancelled" if b.cancelled else "Booked"}


async def create_booking(db: AsyncSession, tenant: Tenant, lead: Lead, user_id: uuid.UUID, data: dict[str, Any],
                         actor_id: uuid.UUID) -> Booking:
    booked_on = date.fromisoformat(data["booked_on"]) if data.get("booked_on") else local_today(tenant.timezone)
    b = Booking(id=uuid.uuid4(), tenant_id=tenant.id, lead_id=lead.id, user_id=user_id,
                project_id=data.get("project_id") or lead.project_id, unit=data.get("unit"),
                booking_value=Decimal(str(data.get("booking_value") or 0)), booked_on=booked_on)
    db.add(b)
    await db.flush()
    lead.status = "Booked"
    await recompute_user_period(db, tenant.id, user_id, booked_on)
    await add_event(db, tenant.id, lead.id, "booking", actor_id,
                    {"booking_id": str(b.id), "value": str(b.booking_value), "unit": b.unit})
    return b


async def update_booking(db: AsyncSession, tenant: Tenant, b: Booking, data: dict[str, Any]) -> Booking:
    old_date = b.booked_on
    for k in ("unit", "project_id"):
        if k in data:
            setattr(b, k, data[k])
    if "booking_value" in data:
        b.booking_value = Decimal(str(data["booking_value"]))
    if data.get("booked_on"):
        b.booked_on = date.fromisoformat(str(data["booked_on"]))
    if "cancelled" in data:
        b.cancelled = bool(data["cancelled"])
    await recompute_user_period(db, tenant.id, b.user_id, b.booked_on)
    if old_date != b.booked_on:
        await recompute_user_period(db, tenant.id, b.user_id, old_date)
    return b


# ------------------------------------------------------------------ targets
def period_start(d: date, period: Period) -> date:
    if period == Period.week:
        return d - timedelta(days=d.weekday())
    if period == Period.month:
        return d.replace(day=1)
    return d


async def target_for(db: AsyncSession, tenant: Tenant, user: User, period: Period, metric: str, on: date
                     ) -> Decimal | None:
    q = select(Target.value).where(Target.tenant_id == tenant.id, Target.period == period, Target.metric == metric,
                                   Target.effective_from <= on)
    v = (await db.execute(q.where(Target.scope == TargetScope.user, Target.scope_id == user.id)
                          .order_by(Target.effective_from.desc()))).scalar()
    if v is not None:
        return Decimal(v)
    if user.team_id:
        # a team target is for the whole team; each member's share is target / members
        t = (await db.execute(q.where(Target.scope == TargetScope.team, Target.scope_id == user.team_id)
                              .order_by(Target.effective_from.desc()))).scalar()
        if t is not None:
            members = (await db.execute(select(func.count()).select_from(User).where(
                User.team_id == user.team_id, User.role == "telecaller", User.status == "active"))).scalar() or 1
            return (Decimal(t) / members).quantize(Decimal("0.01"))
    if period == Period.day:
        d = effective(tenant.settings).get("default_targets", {}).get(metric)
        if d is not None:
            return Decimal(str(d))
    return None


# --------------------------------------------------------------- attendance
async def is_off_day(db: AsyncSession, tenant: Tenant, user_id: uuid.UUID, d: date) -> str | None:
    """'leave' / 'holiday' / 'weekly_off' / None."""
    if (await db.execute(select(Leave.type).where(Leave.tenant_id == tenant.id, Leave.user_id == user_id,
                                                  Leave.date == d))).scalar():
        return "leave"
    if (await db.execute(select(Holiday.id).where(Holiday.tenant_id == tenant.id, Holiday.date == d))).first():
        return "holiday"
    from app.utils.time import working_window
    if working_window(d, tenant.timezone, tenant.working_hours) is None:
        return "weekly_off"
    return None


async def attendance_mark(db: AsyncSession, tenant: Tenant, user_id: uuid.UUID, kind: str,
                          lat: Decimal | None = None, lng: Decimal | None = None) -> AttendanceDay:
    now = utcnow()
    d = local_today(tenant.timezone, now)
    vals: dict[str, Any] = {"id": uuid.uuid4(), "tenant_id": tenant.id, "user_id": user_id, "date": d}
    if kind == "checkin":
        vals.update(checkin_at=now, checkin_lat=lat, checkin_lng=lng)
        set_ = {"checkin_at": func.coalesce(AttendanceDay.checkin_at, now)}
    else:
        vals.update(checkout_at=now)
        set_ = {"checkout_at": now}
    await db.execute(insert(AttendanceDay).values(**vals).on_conflict_do_update(
        index_elements=["tenant_id", "user_id", "date"], set_=set_))
    return (await db.execute(select(AttendanceDay).where(AttendanceDay.tenant_id == tenant.id,
                                                         AttendanceDay.user_id == user_id,
                                                         AttendanceDay.date == d))).scalars().one()


_ = (and_, or_)
