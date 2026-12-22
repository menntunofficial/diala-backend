"""Periodic watchers (per tenant, tenant timezone, idempotent through alert
``dedupe_key``s and status checks): missed calls, callbacks, speed to lead,
idle, heartbeat, missing recordings, auto-reassign, best time to call,
badges, leaderboard."""
from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import AssignmentRule, DeviceStatus, Direction, RecordingStatus, Role, Severity, UserStatus
from app.models_calls import Call
from app.models_leads import Lead
from app.models_ops import BadgeAward, MetricsDailyUser
from app.models_tenancy import Device, Tenant, User
from app.services import alerts, inbox
from app.services.assignment import active_telecallers, add_event, change_owner, pick_assignee
from app.services.metrics import compute_day, finish, range_metrics
from app.services.tenant_settings import effective, thresholds
from app.services.work import is_off_day
from app.utils.phone import mask
from app.utils.time import day_bounds_utc, local_today, tz, utcnow, working_window


async def _names(db: AsyncSession, tenant_id: uuid.UUID) -> dict[uuid.UUID, str]:
    return dict((await db.execute(select(User.id, User.name).where(User.tenant_id == tenant_id))).all())


# ------------------------------------------------------------ missed calls
def return_deadline(at: datetime, tenant: Tenant) -> datetime:
    """End of the working day of the missed call; calls after hours (or on an
    off day) roll to the end of the next working day."""
    d = at.astimezone(tz(tenant.timezone)).date()
    for i in range(8):
        win = working_window(d + timedelta(days=i), tenant.timezone, tenant.working_hours)
        if win is not None and at < win[1]:
            return win[1]
    return day_bounds_utc(d, tenant.timezone)[1]


async def missed_call_watch(db: AsyncSession, tenant: Tenant, now: datetime | None = None) -> dict[str, int]:
    now = now or utcnow()
    th = thresholds(tenant.settings)["missed_return"]
    names = await _names(db, tenant.id)
    rows = (await db.execute(select(Call, Lead).outerjoin(Lead, Lead.id == Call.lead_id).where(
        Call.tenant_id == tenant.id, Call.direction.in_([Direction.missed, Direction.rejected]),
        Call.returned_at.is_(None), Call.started_at >= now - timedelta(days=2),
        or_(Call.result_tag.is_(None), Call.result_tag != "Callback not returned")))).all()
    counts = {"yellow": 0, "red": 0, "not_returned": 0}
    for c, lead in rows:
        age = (now - c.started_at).total_seconds() / 60
        who = lead.name if lead and lead.name else mask(c.customer_phone)
        tc = names.get(c.user_id, "the telecaller")
        day_over = now >= return_deadline(c.started_at, tenant)
        if day_over:
            c.result_tag = "Callback not returned"
            if await alerts.raise_alert(db, tenant.id, "missed_call_not_returned", Severity.red,
                                        f"Diala noticed {tc} never returned the missed call from {who}.",
                                        "Missed call not returned by end of working day",
                                        f"missed:{c.id}:notreturned", user_id=c.user_id, lead_id=c.lead_id,
                                        call_id=c.id):
                counts["not_returned"] += 1
            continue
        if age > th["yellow_max_min"] and c.missed_alert_level < 2:
            c.missed_alert_level = 2
            if await alerts.raise_alert(db, tenant.id, "missed_call_not_returned", Severity.red,
                                        f"Diala noticed {tc} has not returned {who}'s missed call for "
                                        f"{int(age)} minutes.", f"Missed call not returned in "
                                                                f"{th['yellow_max_min']} min",
                                        f"missed:{c.id}:red", user_id=c.user_id, lead_id=c.lead_id, call_id=c.id):
                counts["red"] += 1
                await alerts.resolve_by_key(db, tenant.id, f"missed:{c.id}:yellow")
        elif age > th["green_max_min"] and c.missed_alert_level < 1:
            c.missed_alert_level = 1
            if await alerts.raise_alert(db, tenant.id, "missed_call_not_returned", Severity.yellow,
                                        f"Diala noticed {tc} has a missed call from {who} waiting "
                                        f"{int(age)} minutes.", f"Missed call not returned in "
                                                                f"{th['green_max_min']} min",
                                        f"missed:{c.id}:yellow", user_id=c.user_id, lead_id=c.lead_id, call_id=c.id):
                counts["yellow"] += 1
    return counts


# ------------------------------------------------------------- speed to lead
async def speed_to_lead_watch(db: AsyncSession, tenant: Tenant, now: datetime | None = None) -> int:
    now = now or utcnow()
    th = thresholds(tenant.settings)["speed_to_lead"]
    names = await _names(db, tenant.id)
    leads = (await db.execute(select(Lead).where(
        Lead.tenant_id == tenant.id, Lead.first_outgoing_call_at.is_(None), Lead.archived.is_(False),
        Lead.owner_id.is_not(None), Lead.in_working_hours.is_(True), Lead.created_at >= now - timedelta(hours=24),
        Lead.created_via.notin_(["incoming_call", "outgoing_call"])))).scalars().all()
    n = 0
    for lead in leads:
        age = (now - lead.created_at).total_seconds() / 60
        who, tc = lead.name or mask(lead.phone), names.get(lead.owner_id, "the telecaller")  # type: ignore[arg-type]
        if age > th["yellow_max_min"]:
            n += await alerts.raise_alert(db, tenant.id, "speed_to_lead", Severity.red,
                                          f"Diala noticed new lead {who} has waited {int(age)} minutes for "
                                          f"{tc}'s first call.", f"Not called within {th['yellow_max_min']} min",
                                          f"stl:{lead.id}:red", user_id=lead.owner_id, lead_id=lead.id)
            await alerts.resolve_by_key(db, tenant.id, f"stl:{lead.id}:yellow")
        elif age > th["green_max_min"]:
            n += await alerts.raise_alert(db, tenant.id, "speed_to_lead", Severity.yellow,
                                          f"Diala noticed new lead {who} is waiting for {tc}'s first call.",
                                          f"Not called within {th['green_max_min']} min", f"stl:{lead.id}:yellow",
                                          user_id=lead.owner_id, lead_id=lead.id)
    called = (await db.execute(select(Lead.id).where(Lead.tenant_id == tenant.id,
                                                     Lead.first_outgoing_call_at >= now - timedelta(hours=24)))).scalars()
    for lid in called:
        for lvl in ("yellow", "red"):
            await alerts.resolve_by_key(db, tenant.id, f"stl:{lid}:{lvl}")
    return n


# ---------------------------------------------------------------------- idle
async def idle_watch(db: AsyncSession, tenant: Tenant, now: datetime | None = None) -> int:
    now = now or utcnow()
    d = local_today(tenant.timezone, now)
    win = working_window(d, tenant.timezone, tenant.working_hours)
    if win is None or now < win[0]:
        return 0
    th = thresholds(tenant.settings)["idle"]
    data = await compute_day(db, tenant, d, now=now)
    names = await _names(db, tenant.id)
    n = 0
    for uid, x in data.items():
        idle = x["idle_minutes"]
        if await is_off_day(db, tenant, uid, d):
            continue
        tc = names.get(uid, "A telecaller")
        if idle > th["yellow_max_min"]:
            n += await alerts.raise_alert(db, tenant.id, "idle", Severity.red,
                                          f"Diala noticed {tc} has been idle {idle} minutes today.",
                                          f"Idle over {th['yellow_max_min']} min in working hours",
                                          f"idle:{uid}:{d}:red", user_id=uid)
        elif idle >= th["green_max_min"]:
            n += await alerts.raise_alert(db, tenant.id, "idle", Severity.yellow,
                                          f"Diala noticed {tc} has been idle {idle} minutes today.",
                                          f"Idle {th['green_max_min']}-{th['yellow_max_min']} min in working hours",
                                          f"idle:{uid}:{d}:yellow", user_id=uid)
    return n


# ----------------------------------------------------------------- heartbeat
async def heartbeat_watch(db: AsyncSession, tenant: Tenant, now: datetime | None = None) -> int:
    now = now or utcnow()
    d = local_today(tenant.timezone, now)
    win = working_window(d, tenant.timezone, tenant.working_hours)
    if win is None or not (win[0] <= now <= win[1]):
        return 0
    silence = int(thresholds(tenant.settings)["heartbeat_silence_min"])
    rows = (await db.execute(select(Device, User).join(User, User.id == Device.user_id).where(
        Device.tenant_id == tenant.id, Device.status == DeviceStatus.active, Device.setup_passed_at.is_not(None),
        User.status == UserStatus.active))).all()
    n = 0
    for dev, user in rows:
        last = dev.last_heartbeat_at
        if last is not None and now - last <= timedelta(minutes=silence):
            continue
        # silence only counts from the start of the working day
        since = max(win[0], last) if last else win[0]
        if now - since <= timedelta(minutes=silence) or await is_off_day(db, tenant, user.id, d):
            continue
        mins = int((now - (last or win[0])).total_seconds() // 60)
        n += await alerts.raise_alert(db, tenant.id, "phone_offline", Severity.red,
                                      f"Diala noticed {user.name}'s phone has been silent for {mins} minutes: "
                                      f"phone offline or app stopped.", "No heartbeat in working hours",
                                      f"heartbeat:{dev.id}:{d}", user_id=user.id)
    return n


# --------------------------------------------------------- missing recordings
async def recording_missing_check(db: AsyncSession, tenant: Tenant, now: datetime | None = None) -> int:
    now = now or utcnow()
    names = await _names(db, tenant.id)
    rows = (await db.execute(select(Call).where(
        Call.tenant_id == tenant.id, Call.recording_status == RecordingStatus.pending,
        Call.started_at < now - timedelta(hours=2), Call.started_at >= now - timedelta(days=3)))).scalars().all()
    n = 0
    for c in rows:
        end = c.started_at + timedelta(seconds=c.duration_seconds)
        if end + timedelta(hours=2) > now:
            continue
        c.recording_status = RecordingStatus.missing
        if c.duration_seconds >= 10:
            n += await alerts.raise_alert(db, tenant.id, "recording_missing", Severity.red,
                                          f"Diala noticed the recording of {names.get(c.user_id, 'a')}'s "
                                          f"{c.duration_seconds // 60} min call is missing.",
                                          "No recording 2 hours after a connected call", f"recording_missing:{c.id}",
                                          user_id=c.user_id, call_id=c.id, lead_id=c.lead_id)
    return n


# ------------------------------------------------------------- auto-reassign
async def auto_reassign(db: AsyncSession, tenant: Tenant, now: datetime | None = None) -> dict[str, int]:
    now = now or utcnow()
    cfg = effective(tenant.settings)["auto_reassign"]
    if not cfg.get("enabled"):
        return {"warned": 0, "reassigned": 0}
    days = int(cfg.get("days", 7))
    rule = AssignmentRule(cfg.get("rule", "round_robin"))
    closed = ("Booked", "Lost", "Junk")

    def untouched(n_days: float) -> Any:
        cut = now - timedelta(days=n_days)
        return and_(Lead.tenant_id == tenant.id, Lead.owner_id.is_not(None), Lead.archived.is_(False),
                    Lead.status.notin_(closed), or_(Lead.last_contact_at < cut, and_(
                        Lead.last_contact_at.is_(None), Lead.assigned_at < cut)),
                    or_(Lead.next_followup_at.is_(None), Lead.next_followup_at < now))
    warned = 0
    for lead in (await db.execute(select(Lead).where(untouched(days - 1), Lead.reassign_warned_at.is_(None))
                                  )).scalars():
        lead.reassign_warned_at = now
        await inbox.push(db, tenant.id, lead.owner_id, "reassign_warning",  # type: ignore[arg-type]
                         f"Diala will move {lead.name or lead.phone} to another telecaller tomorrow unless you "
                         f"contact them today", {"lead_id": str(lead.id), "untouched_days": days - 1},
                         dedupe_key=f"rw:{lead.id}:{local_today(tenant.timezone, now)}")
        warned += 1
    moved = 0
    pool = await active_telecallers(db, tenant.id)
    for lead in (await db.execute(select(Lead).where(untouched(days), Lead.reassign_warned_at.is_not(None),
                                                     Lead.reassign_warned_at <= now - timedelta(hours=20)))).scalars():
        target = await pick_assignee(db, tenant.id, rule, pool=pool, exclude={lead.owner_id})  # type: ignore[arg-type]
        if target and target != lead.owner_id:
            await change_owner(db, lead, target, actor_id=None, reason=f"auto_reassign_{days}d")
            moved += 1
    return {"warned": warned, "reassigned": moved}


# ---------------------------------------------------------- best time to call
async def best_time_refresh(db: AsyncSession, tenant: Tenant, since_days: int = 90) -> int:
    z = tz(tenant.timezone)
    rows = (await db.execute(select(Call.lead_id, Call.started_at, Call.duration_seconds).where(
        Call.tenant_id == tenant.id, Call.direction == Direction.outgoing, Call.lead_id.is_not(None),
        Call.started_at >= utcnow() - timedelta(days=since_days)))).all()
    by_lead: dict[uuid.UUID, list[tuple[int, bool]]] = defaultdict(list)
    for lid, st, dur in rows:
        by_lead[lid].append((st.astimezone(z).hour, dur > 0))
    n = 0
    for lid, pts in by_lead.items():
        lead = await db.get(Lead, lid)
        if lead is None:
            continue
        lead.best_time_to_call = best_window(pts)
        n += 1
    return n


def best_window(points: list[tuple[int, bool]]) -> dict[str, Any] | None:
    """Hour bucket with the best pickup rate; needs >= 3 data points."""
    if len(points) < 3:
        return None
    buckets: dict[int, list[bool]] = defaultdict(list)
    for h, ok in points:
        buckets[h].append(ok)
    best = max(buckets.items(), key=lambda kv: (sum(kv[1]) / len(kv[1]), sum(kv[1]), -kv[0]))
    hour, oks = best
    if not any(oks):
        return None
    return {"window": f"{hour:02d}:00-{(hour + 1) % 24:02d}:00", "hour": hour,
            "pickup_rate": round(sum(oks) / len(oks), 2), "data_points": len(points)}


# ----------------------------------------------------- leaderboard & badges
LEADERBOARD_METRICS = {
    "bookings": ("bookings", True), "booking_value": ("booking_value", True),
    "site_visits": ("site_visits_done", True), "connected": ("connected", True),
    "talk_time": ("talk_seconds", True), "followups_on_time": ("followups_done_on_time", True),
    "fastest_return": ("avg_return_minutes", False), "calls_made": ("calls_made", True),
}


async def leaderboard(db: AsyncSession, tenant: Tenant, metric: str, d_from: date, d_to: date,
                      user_ids: list[uuid.UUID] | None = None, by_team: bool = False) -> list[dict[str, Any]]:
    if metric not in LEADERBOARD_METRICS:
        from app.errors import ApiError
        raise ApiError(400, "invalid_metric", "Unknown leaderboard metric", {"allowed": list(LEADERBOARD_METRICS)})
    field, desc = LEADERBOARD_METRICS[metric]
    today = local_today(tenant.timezone)
    data = await range_metrics(db, tenant, d_from, d_to, user_ids, today)
    users = {u.id: u for u in (await db.execute(select(User).where(User.tenant_id == tenant.id,
                                                                   User.role == Role.telecaller))).scalars()}
    if by_team:
        from app.models_tenancy import Team
        teams = dict((await db.execute(select(Team.id, Team.name).where(Team.tenant_id == tenant.id))).all())
        grouped: dict[Any, dict[str, Any]] = {}
        for uid, x in data.items():
            u = users.get(uuid.UUID(uid))
            if u is None or u.team_id is None:
                continue
            g = grouped.setdefault(u.team_id, {k: 0 for k in x} | {"_ret_sum": 0.0, "_ret_n": 0})
            for k, v in x.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    g[k] = (g.get(k) or 0) + v
        rows = [{"team_id": str(t), "name": teams.get(t), "value": _val(finish(g), field)} for t, g in grouped.items()]
    else:
        rows = [{"user_id": uid, "name": users[uuid.UUID(uid)].name if uuid.UUID(uid) in users else None,
                 "value": _val(x, field)} for uid, x in data.items() if uuid.UUID(uid) in users]
    rows = [r for r in rows if r["value"] is not None]
    rows.sort(key=lambda r: r["value"], reverse=desc)
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows


def _val(x: dict[str, Any], field: str) -> Any:
    v = x.get(field)
    if v is None:
        return None
    return float(v) if not isinstance(v, int) else v


async def award(db: AsyncSession, tenant: Tenant, user_id: uuid.UUID, badge: str, period: str,
                meta: dict[str, Any]) -> bool:
    res = await db.execute(insert(BadgeAward).values(id=uuid.uuid4(), tenant_id=tenant.id, user_id=user_id,
                                                     badge=badge, period=period, awarded_at=utcnow(), meta=meta)
                           .on_conflict_do_nothing().returning(BadgeAward.id))
    got = res.scalar() is not None
    if got:
        await inbox.push(db, tenant.id, user_id, "badge", f"Diala awarded you a badge: {BADGES[badge]}",
                         {"badge": badge, "period": period, **meta})
    return got


BADGES = {"followup_streak_5": "5-day follow-up streak", "fastest_callback_week": "Fastest callback this week",
          "most_site_visits_week": "Most site visits this week", "top_booker_month": "Top booker of the month"}


async def badges(db: AsyncSession, tenant: Tenant, now: datetime | None = None) -> list[tuple[str, str]]:
    """Runs at 00:45 local: evaluates yesterday (streaks), last week on Monday,
    last month on the 1st."""
    now = now or utcnow()
    today = local_today(tenant.timezone, now)
    yday = today - timedelta(days=1)
    out: list[tuple[str, str]] = []
    # 5 consecutive working days ending yesterday, every due follow-up on time
    rows = (await db.execute(select(MetricsDailyUser).where(
        MetricsDailyUser.tenant_id == tenant.id, MetricsDailyUser.date <= yday,
        MetricsDailyUser.date >= yday - timedelta(days=14)).order_by(MetricsDailyUser.date.desc()))).scalars().all()
    per_user: dict[uuid.UUID, list[MetricsDailyUser]] = defaultdict(list)
    for r in rows:
        per_user[r.user_id].append(r)
    for uid, days in per_user.items():
        streak = 0
        for r in days:
            if working_window(r.date, tenant.timezone, tenant.working_hours) is None:
                continue
            if r.followups_due > 0 and r.followups_done_on_time == r.followups_due:
                streak += 1
                if streak == 5:
                    break
            else:
                break
        if streak >= 5 and days and days[0].date == yday:
            if await award(db, tenant, uid, "followup_streak_5", yday.isoformat(), {"days": 5}):
                out.append(("followup_streak_5", str(uid)))
    if today.weekday() == 0:
        w_from, w_to = today - timedelta(days=7), yday
        period = f"{w_from.isocalendar()[0]}-W{w_from.isocalendar()[1]:02d}"
        lb = await leaderboard(db, tenant, "fastest_return", w_from, w_to)
        if lb:
            if await award(db, tenant, uuid.UUID(lb[0]["user_id"]), "fastest_callback_week", period,
                           {"avg_return_minutes": lb[0]["value"]}):
                out.append(("fastest_callback_week", lb[0]["user_id"]))
        lb = [r for r in await leaderboard(db, tenant, "site_visits", w_from, w_to) if r["value"] > 0]
        if lb:
            if await award(db, tenant, uuid.UUID(lb[0]["user_id"]), "most_site_visits_week", period,
                           {"site_visits": lb[0]["value"]}):
                out.append(("most_site_visits_week", lb[0]["user_id"]))
    if today.day == 1:
        m_to = yday
        m_from = m_to.replace(day=1)
        lb = [r for r in await leaderboard(db, tenant, "bookings", m_from, m_to) if r["value"] > 0]
        if lb:
            if await award(db, tenant, uuid.UUID(lb[0]["user_id"]), "top_booker_month", m_from.strftime("%Y-%m"),
                           {"bookings": lb[0]["value"]}):
                out.append(("top_booker_month", lb[0]["user_id"]))
    return out


_ = (func, Role)
