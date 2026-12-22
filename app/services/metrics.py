"""Metric engine (section 8), exact definitions.

* Calls made = outgoing calls from the work SIM (blocked calls never count).
* Connected = calls (either direction) with duration > 0.
* Connect rate = connected outgoing / calls made.
* Talk time = sum of durations of connected calls.
* Short call = connected call shorter than 10 s.
* Missed = incoming with duration 0 (missed or rejected).
* Returned in = minutes from a missed call to the next outgoing call by the
  same telecaller to the same number (set at ingest).
* Callback = incoming from a number this tenant called (outgoing, unanswered)
  within 7 days (set at ingest).
* Idle minutes = within working hours (until now for today), gaps longer than
  15 min without call activity, summed; 0 on leave / holiday / weekly off.
* Speed to lead = first outgoing call - lead created_at, average over leads
  created during working hours (attributed to the day the lead was created).
* Recording capture = connected calls >= 10 s with the recording uploaded
  within 2 h / connected calls >= 10 s (calls younger than 2 h are not yet
  counted).
* Follow-up on-time % = done_on_time / due in period.
* Conversion % = bookings / leads created in period.

``compute_day`` works from raw rows for one tenant-local day and returns
one dict per user; ``rollup_tenant_day`` upserts ``metrics_daily_user``,
``metrics_hourly_tenant`` and attendance. Dashboards read the roll-ups for
past days and ``live_day`` (computed now, cached 60 s) for today.
"""
from __future__ import annotations

import json
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import tenant_session
from app.enums import Direction, FollowupStatus, RecordingStatus, Role, UserStatus
from app.models_calls import Call
from app.models_leads import Lead
from app.models_ops import MetricsDailyUser, MetricsHourlyTenant
from app.models_tenancy import Tenant, User
from app.models_work import AttendanceDay, Booking, Followup, Holiday, Leave, SiteVisit
from app.redis_client import get_redis, key, safe
from app.services.tenant_settings import thresholds
from app.utils.time import day_bounds_utc, tz, utcnow, working_window

SHORT_CALL_S = 10
CAPTURE_MIN_S = 10
CAPTURE_WINDOW = timedelta(hours=2)

COUNTER_FIELDS = ("calls_made", "connected", "connected_outgoing", "talk_seconds", "short_calls", "incoming", "missed",
                  "rejected", "missed_returned_15m", "missed_not_returned", "callbacks", "callbacks_missed",
                  "followups_due", "followups_done_on_time", "followups_done_late", "followups_overdue",
                  "site_visits_booked", "site_visits_done", "bookings", "leads_created", "idle_minutes",
                  "active_minutes", "recording_eligible", "recording_captured", "wa_sent", "wa_replied",
                  "speed_to_lead_count", "script_scored")


def _empty() -> dict[str, Any]:
    d: dict[str, Any] = {f: 0 for f in COUNTER_FIELDS}
    d.update(booking_value=Decimal(0), connect_rate=Decimal(0), avg_call_seconds=0, avg_return_minutes=None,
             first_call_at=None, last_call_at=None, recording_capture_rate=None, script_score_avg=None,
             speed_to_lead_avg_min=None, _returns=[], _scores=[], _stl=[], _activity=[])
    return d


def idle_minutes(activity: list[tuple[datetime, datetime]], win_start: datetime, win_end: datetime,
                 gap_min: int = 15) -> tuple[int, int]:
    """(idle, active) minutes inside [win_start, win_end]. A gap counts only when
    longer than ``gap_min`` and then counts in full."""
    if win_end <= win_start:
        return 0, 0
    spans = sorted((max(a, win_start), min(b, win_end)) for a, b in activity if b >= win_start and a <= win_end)
    merged: list[list[datetime]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    idle = 0.0
    cursor = win_start
    for a, b in merged:
        gap = (a - cursor).total_seconds() / 60
        if gap > gap_min:
            idle += gap
        cursor = max(cursor, b)
    tail = (win_end - cursor).total_seconds() / 60
    if tail > gap_min:
        idle += tail
    total = (win_end - win_start).total_seconds() / 60
    return int(round(idle)), int(round(total - idle))


async def compute_day(db: AsyncSession, tenant: Tenant, d: date, user_ids: list[uuid.UUID] | None = None,
                      now: datetime | None = None) -> dict[uuid.UUID, dict[str, Any]]:
    now = now or utcnow()
    tzname = tenant.timezone
    start, end = day_bounds_utc(d, tzname)
    th = thresholds(tenant.settings)
    users_q = select(User).where(User.tenant_id == tenant.id, User.role == Role.telecaller)
    if user_ids is not None:
        users_q = users_q.where(User.id.in_(user_ids))
    users = {u.id: u for u in (await db.execute(users_q)).scalars()}
    out: dict[uuid.UUID, dict[str, Any]] = {uid: _empty() for uid in users}
    if not users:
        return out
    uid_list = list(users)

    def m(uid: uuid.UUID) -> dict[str, Any]:
        return out.setdefault(uid, _empty())

    calls = (await db.execute(select(Call).where(Call.tenant_id == tenant.id, Call.user_id.in_(uid_list),
                                                 Call.started_at >= start, Call.started_at < end,
                                                 Call.direction != Direction.blocked))).scalars().all()
    for c in calls:
        x = m(c.user_id)
        connected = c.duration_seconds > 0 and c.direction in (Direction.incoming, Direction.outgoing)
        if c.direction == Direction.outgoing:
            x["calls_made"] += 1
            if connected:
                x["connected_outgoing"] += 1
        if c.direction == Direction.incoming and connected:
            x["incoming"] += 1
        if connected:
            x["connected"] += 1
            x["talk_seconds"] += c.duration_seconds
            if c.duration_seconds < SHORT_CALL_S:
                x["short_calls"] += 1
            if c.duration_seconds >= CAPTURE_MIN_S and c.started_at + timedelta(seconds=c.duration_seconds) \
                    + CAPTURE_WINDOW <= now:
                x["recording_eligible"] += 1
                if (c.recording_status == RecordingStatus.uploaded and c.recording_uploaded_at is not None
                        and c.recording_uploaded_at <= c.started_at + timedelta(seconds=c.duration_seconds)
                        + CAPTURE_WINDOW):
                    x["recording_captured"] += 1
        if c.direction in (Direction.missed, Direction.rejected):
            x["missed"] += 1
            if c.direction == Direction.rejected:
                x["rejected"] += 1
            if c.returned_in_minutes is not None:
                x["_returns"].append(c.returned_in_minutes)
                if c.returned_in_minutes <= th["missed_return"]["green_max_min"]:
                    x["missed_returned_15m"] += 1
            else:
                x["missed_not_returned"] += 1
        if c.is_callback:
            x["callbacks"] += 1
            if c.direction in (Direction.missed, Direction.rejected):
                x["callbacks_missed"] += 1
        if c.script_score is not None:
            x["_scores"].append(c.script_score)
        x["first_call_at"] = c.started_at if x["first_call_at"] is None else min(x["first_call_at"], c.started_at)
        x["last_call_at"] = c.started_at if x["last_call_at"] is None else max(x["last_call_at"], c.started_at)
        x["_activity"].append((c.started_at, c.started_at + timedelta(seconds=max(c.duration_seconds,
                                                                                  c.ring_seconds or 0))))

    fus = (await db.execute(select(Followup).where(Followup.tenant_id == tenant.id, Followup.user_id.in_(uid_list),
                                                   Followup.due_at >= start, Followup.due_at < end,
                                                   Followup.status != FollowupStatus.cancelled))).scalars().all()
    for f in fus:
        x = m(f.user_id)
        x["followups_due"] += 1
        if f.status == FollowupStatus.done_on_time:
            x["followups_done_on_time"] += 1
        elif f.status == FollowupStatus.done_late:
            x["followups_done_late"] += 1
        elif f.status == FollowupStatus.overdue:
            x["followups_overdue"] += 1

    for uid, n in (await db.execute(select(SiteVisit.user_id, func.count()).where(
            SiteVisit.tenant_id == tenant.id, SiteVisit.user_id.in_(uid_list), SiteVisit.created_at >= start,
            SiteVisit.created_at < end, SiteVisit.cancelled.is_(False)).group_by(SiteVisit.user_id))).all():
        m(uid)["site_visits_booked"] = n
    for uid, n in (await db.execute(select(SiteVisit.user_id, func.count()).where(
            SiteVisit.tenant_id == tenant.id, SiteVisit.user_id.in_(uid_list), SiteVisit.checkin_at >= start,
            SiteVisit.checkin_at < end).group_by(SiteVisit.user_id))).all():
        m(uid)["site_visits_done"] = n
    for uid, n, v in (await db.execute(select(Booking.user_id, func.count(), func.coalesce(func.sum(
            Booking.booking_value), 0)).where(Booking.tenant_id == tenant.id, Booking.user_id.in_(uid_list),
                                              Booking.booked_on == d, Booking.cancelled.is_(False))
            .group_by(Booking.user_id))).all():
        m(uid)["bookings"], m(uid)["booking_value"] = n, Decimal(v)
    leads = (await db.execute(select(Lead.owner_id, Lead.created_at, Lead.first_outgoing_call_at,
                                     Lead.in_working_hours).where(
        Lead.tenant_id == tenant.id, Lead.owner_id.in_(uid_list), Lead.created_at >= start,
        Lead.created_at < end))).all()
    for owner, created, first_out, in_wh in leads:
        x = m(owner)
        x["leads_created"] += 1
        if in_wh and first_out is not None and first_out >= created:
            x["_stl"].append((first_out - created).total_seconds() / 60)

    # idle / active (working hours, excluding leave, holidays, weekly off)
    leave = set((await db.execute(select(Leave.user_id).where(Leave.tenant_id == tenant.id,
                                                              Leave.date == d))).scalars())
    holiday = (await db.execute(select(Holiday.id).where(Holiday.tenant_id == tenant.id,
                                                         Holiday.date == d))).first() is not None
    win = working_window(d, tzname, tenant.working_hours)
    gap = int(th["idle"].get("gap_min", 15))
    for uid, x in out.items():
        u = users.get(uid)
        if win is None or holiday or uid in leave or u is None or u.status != UserStatus.active:
            continue
        w_end = min(win[1], now)
        if w_end <= win[0]:
            continue
        x["idle_minutes"], x["active_minutes"] = idle_minutes(x["_activity"], win[0], w_end, gap)

    for x in out.values():
        if x["calls_made"]:
            x["connect_rate"] = (Decimal(x["connected_outgoing"]) / x["calls_made"]).quantize(Decimal("0.0001"))
        if x["connected"]:
            x["avg_call_seconds"] = round(x["talk_seconds"] / x["connected"])
        if x["_returns"]:
            x["avg_return_minutes"] = Decimal(sum(x["_returns"]) / len(x["_returns"])).quantize(Decimal("0.01"))
        if x["recording_eligible"]:
            x["recording_capture_rate"] = (Decimal(x["recording_captured"]) / x["recording_eligible"]).quantize(
                Decimal("0.0001"))
        if x["_scores"]:
            x["script_score_avg"] = Decimal(sum(x["_scores"]) / len(x["_scores"])).quantize(Decimal("0.01"))
            x["script_scored"] = len(x["_scores"])
        if x["_stl"]:
            x["speed_to_lead_avg_min"] = Decimal(sum(x["_stl"]) / len(x["_stl"])).quantize(Decimal("0.01"))
            x["speed_to_lead_count"] = len(x["_stl"])
    return out


def public(x: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in x.items() if not k.startswith("_")}


async def hourly(db: AsyncSession, tenant: Tenant, d: date) -> dict[int, dict[str, int]]:
    start, end = day_bounds_utc(d, tenant.timezone)
    z = tz(tenant.timezone)
    out: dict[int, dict[str, int]] = defaultdict(lambda: {"calls_made": 0, "connected": 0})
    rows = (await db.execute(select(Call.started_at, Call.direction, Call.duration_seconds).where(
        Call.tenant_id == tenant.id, Call.started_at >= start, Call.started_at < end,
        Call.direction != Direction.blocked))).all()
    for st, direction, dur in rows:
        h = st.astimezone(z).hour
        if direction == Direction.outgoing:
            out[h]["calls_made"] += 1
        if dur > 0 and direction in (Direction.incoming, Direction.outgoing):
            out[h]["connected"] += 1
    return dict(out)


async def rollup_day(db: AsyncSession, tenant: Tenant, d: date, finalise: bool = False,
                     now: datetime | None = None) -> int:
    data = await compute_day(db, tenant, d, now=now)
    teams = dict((await db.execute(select(User.id, User.team_id).where(User.tenant_id == tenant.id))).all())
    leave_types = dict((await db.execute(select(Leave.user_id, Leave.type).where(
        Leave.tenant_id == tenant.id, Leave.date == d))).all())
    holiday = (await db.execute(select(Holiday.name).where(Holiday.tenant_id == tenant.id,
                                                           Holiday.date == d))).scalar()
    n = 0
    for uid, x in data.items():
        row = public(x)
        row.update(tenant_id=tenant.id, user_id=uid, date=d, team_id=teams.get(uid), finalised=finalise)
        upd = {k: v for k, v in row.items() if k not in ("tenant_id", "user_id", "date")}
        await db.execute(insert(MetricsDailyUser).values(id=uuid.uuid4(), **row).on_conflict_do_update(
            index_elements=["tenant_id", "user_id", "date"], set_={**upd, "updated_at": func.now()}))
        lt = leave_types.get(uid) or ("holiday" if holiday else None)
        att = {"first_call_at": x["first_call_at"], "last_call_at": x["last_call_at"],
               "active_minutes": x["active_minutes"], "idle_minutes": x["idle_minutes"], "leave_type": lt}
        if x["first_call_at"] or lt or x["active_minutes"]:
            await db.execute(insert(AttendanceDay).values(id=uuid.uuid4(), tenant_id=tenant.id, user_id=uid, date=d,
                                                          **att).on_conflict_do_update(
                index_elements=["tenant_id", "user_id", "date"], set_={**att, "updated_at": func.now()}))
        n += 1
    for h, v in (await hourly(db, tenant, d)).items():
        await db.execute(insert(MetricsHourlyTenant).values(id=uuid.uuid4(), tenant_id=tenant.id, date=d, hour=h, **v)
                         .on_conflict_do_update(index_elements=["tenant_id", "date", "hour"], set_=v))
    await safe(get_redis().delete(key("live_day", tenant.id, d)))
    return n


async def rollup_tenant_day(tenant_id: uuid.UUID, d: date, finalise: bool = False) -> int:
    async with tenant_session(tenant_id) as db:
        tenant = await db.get(Tenant, tenant_id)
        return await rollup_day(db, tenant, d, finalise)  # type: ignore[arg-type]


def _jsonable(x: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in public(x).items():
        if isinstance(v, Decimal):
            v = float(v)
        elif isinstance(v, datetime):
            v = v.isoformat()
        out[k] = v
    return out


async def live_day(db: AsyncSession, tenant: Tenant, d: date, cache_seconds: int = 60) -> dict[str, dict[str, Any]]:
    """Today's per-user metrics computed now (cached briefly)."""
    from app.redis_client import cached_json

    async def build() -> dict[str, Any]:
        return {str(uid): _jsonable(x) for uid, x in (await compute_day(db, tenant, d)).items()}
    return await cached_json(key("live_day", tenant.id, d), cache_seconds, build)


async def invalidate_live(tenant_id: uuid.UUID, d: date) -> None:
    await safe(get_redis().delete(key("live_day", tenant_id, d)))


async def range_metrics(db: AsyncSession, tenant: Tenant, d_from: date, d_to: date,
                        user_ids: list[uuid.UUID] | None, today: date) -> dict[str, dict[str, Any]]:
    """Per-user sums over a date range: roll-ups for past days + live for today."""
    per_user: dict[str, dict[str, Any]] = defaultdict(lambda: {f: 0 for f in COUNTER_FIELDS})
    q = select(MetricsDailyUser).where(MetricsDailyUser.tenant_id == tenant.id, MetricsDailyUser.date >= d_from,
                                       MetricsDailyUser.date <= min(d_to, today - timedelta(days=1)))
    if user_ids is not None:
        q = q.where(MetricsDailyUser.user_id.in_(user_ids))
    rows = [(str(r.user_id), r.date, {c: getattr(r, c) for c in COUNTER_FIELDS} | {
        "booking_value": float(r.booking_value), "_ret_sum": float(r.avg_return_minutes or 0) * (
            r.missed - r.missed_not_returned), "_ret_n": r.missed - r.missed_not_returned,
        "_score_sum": float(r.script_score_avg or 0) * r.script_scored, "_score_n": r.script_scored,
        "_stl_sum": float(r.speed_to_lead_avg_min or 0) * r.speed_to_lead_count,
        "first_call_at": r.first_call_at, "last_call_at": r.last_call_at})
        for r in (await db.execute(q)).scalars()]
    if d_from <= today <= d_to:
        live = await live_day(db, tenant, today)
        for uid, x in live.items():
            if user_ids is not None and uuid.UUID(uid) not in user_ids:
                continue
            ret_n = x["missed"] - x["missed_not_returned"]
            rows.append((uid, today, {c: x[c] for c in COUNTER_FIELDS} | {
                "booking_value": x["booking_value"], "_ret_sum": (x["avg_return_minutes"] or 0) * ret_n,
                "_ret_n": ret_n, "_score_sum": (x["script_score_avg"] or 0) * x["script_scored"],
                "_score_n": x["script_scored"],
                "_stl_sum": (x["speed_to_lead_avg_min"] or 0) * x["speed_to_lead_count"],
                "first_call_at": x["first_call_at"], "last_call_at": x["last_call_at"]}))
    for uid, _, vals in rows:
        acc = per_user[uid]
        for k, v in vals.items():
            if k in ("first_call_at", "last_call_at"):
                continue
            acc[k] = acc.get(k, 0) + (v or 0)
        acc["days"] = acc.get("days", 0) + 1
    for acc in per_user.values():
        finish(acc)
    return dict(per_user)


def finish(acc: dict[str, Any]) -> dict[str, Any]:
    acc["connect_rate"] = round(acc["connected_outgoing"] / acc["calls_made"], 4) if acc["calls_made"] else 0.0
    acc["avg_call_seconds"] = round(acc["talk_seconds"] / acc["connected"]) if acc["connected"] else 0
    acc["avg_return_minutes"] = round(acc["_ret_sum"] / acc["_ret_n"], 2) if acc.get("_ret_n") else None
    acc["recording_capture_rate"] = (round(acc["recording_captured"] / acc["recording_eligible"], 4)
                                     if acc["recording_eligible"] else None)
    acc["script_score_avg"] = round(acc["_score_sum"] / acc["_score_n"], 2) if acc.get("_score_n") else None
    acc["speed_to_lead_avg_min"] = (round(acc["_stl_sum"] / acc["speed_to_lead_count"], 2)
                                    if acc["speed_to_lead_count"] else None)
    acc["followup_on_time_pct"] = (round(acc["followups_done_on_time"] / acc["followups_due"] * 100, 1)
                                   if acc["followups_due"] else None)
    acc["missed_returned_15m_pct"] = (round(acc["missed_returned_15m"] / acc["missed"] * 100, 1)
                                      if acc["missed"] else None)
    acc["conversion_pct"] = round(acc["bookings"] / acc["leads_created"] * 100, 2) if acc["leads_created"] else None
    return acc


def totals(per_user: dict[str, dict[str, Any]]) -> dict[str, Any]:
    acc: dict[str, Any] = {f: 0 for f in COUNTER_FIELDS}
    acc.update(booking_value=0.0, _ret_sum=0.0, _ret_n=0, _score_sum=0.0, _score_n=0, _stl_sum=0.0)
    for x in per_user.values():
        for k in list(acc):
            acc[k] += x.get(k, 0) or 0
    return finish(acc)
