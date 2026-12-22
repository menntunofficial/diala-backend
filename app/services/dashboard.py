"""Dashboard builders for owners and managers. All accept the global filters
(range / dates / team / telecaller / project / source) in tenant timezone and
are scoped by role (managers: own team)."""
from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, literal_column, or_, select

from app.enums import AlertStatus, DeviceStatus, Direction, FollowupStatus, Period, Role, Severity, UserStatus
from app.models_calls import Call
from app.models_leads import Lead, LeadStatus, SharedCustomerEvent
from app.models_ops import Alert, BadgeAward, MetricsDailyUser
from app.models_tenancy import Device, User
from app.models_work import AttendanceDay, Booking, Followup, Leave, SiteVisit
from app.services import colours, metrics, work
from app.services.alerts import alert_out
from app.services.listing import Filters, iso
from app.services.policy import Cap
from app.services.scope import narrow, visible_user_ids
from app.services.tenant_settings import effective, thresholds
from app.services.watchers import leaderboard
from app.utils.time import day_bounds_utc, local_today, range_bounds_utc, tz, utcnow, working_window


async def scope_users(ctx: Any, f: Filters) -> list[uuid.UUID]:
    ids = await narrow(ctx, await visible_user_ids(ctx, Cap.others_records), f.team_id, f.user_id)
    stmt = select(User.id).where(User.tenant_id == ctx.tenant_id, User.role == Role.telecaller)
    if ids is not None:
        stmt = stmt.where(User.id.in_(ids))
    return list((await ctx.db.execute(stmt)).scalars())


def prev_period(f: Filters) -> tuple[date, date]:
    n = f.days
    return f.d_from - timedelta(days=n), f.d_from - timedelta(days=1)


def _pct(a: float, b: float) -> float | None:
    return round(a / b * 100, 1) if b else None


def _change(cur: float | None, prev: float | None) -> dict[str, Any]:
    if cur is None or prev is None:
        return {"previous": prev, "change": None, "change_pct": None}
    return {"previous": prev, "change": round(cur - prev, 2),
            "change_pct": round((cur - prev) / prev * 100, 1) if prev else None}


def tile(key: str, label: str, value: Any, prev: Any, colour: tuple[str, str], unit: str | None = None) -> dict:
    return {"key": key, "label": label, "value": value, "unit": unit, **_change(value, prev), "colour": colour[0],
            "colour_reason": colour[1]}


async def _targets_sum(ctx: Any, users: list[uuid.UUID], metric: str, d_from: date, d_to: date) -> float | None:
    total, any_t = 0.0, False
    us = (await ctx.db.execute(select(User).where(User.id.in_(users)))).scalars().all() if users else []
    for u in us:
        d = d_from
        while d <= d_to:
            if working_window(d, ctx.tz, ctx.tenant.working_hours) is not None:
                t = await work.target_for(ctx.db, ctx.tenant, u, Period.day, metric, d)
                if t is not None:
                    total += float(t)
                    any_t = True
            d += timedelta(days=1)
    return total if any_t else None


async def _project_source_users(ctx: Any, f: Filters, users: list[uuid.UUID]) -> list[uuid.UUID]:
    return users


async def call_filter(ctx: Any, f: Filters, users: list[uuid.UUID]) -> list[Any]:
    conds = [Call.tenant_id == ctx.tenant_id, Call.started_at >= f.start, Call.started_at < f.end,
             Call.user_id.in_(users) if users else Call.user_id.is_(None)]
    if f.project_id or f.source:
        sub = select(Lead.id).where(Lead.tenant_id == ctx.tenant_id)
        if f.project_id:
            sub = sub.where(Lead.project_id == f.project_id)
        if f.source:
            sub = sub.where(Lead.source == f.source)
        conds.append(Call.lead_id.in_(sub))
    return conds


async def _metrics(ctx: Any, f: Filters, users: list[uuid.UUID], d_from: date | None = None,
                   d_to: date | None = None) -> tuple[dict[str, dict], dict[str, Any]]:
    today = local_today(ctx.tz)
    per = await metrics.range_metrics(ctx.db, ctx.tenant, d_from or f.d_from, d_to or f.d_to, users, today)
    return per, metrics.totals(per)


# ------------------------------------------------------------------- home
async def telecaller_status(ctx: Any, users: list[uuid.UUID]) -> list[dict[str, Any]]:
    now = utcnow()
    today = local_today(ctx.tz)
    th = thresholds(ctx.settings)
    live = await metrics.live_day(ctx.db, ctx.tenant, today)
    us = (await ctx.db.execute(select(User).where(User.id.in_(users), User.status == UserStatus.active))
          ).scalars().all() if users else []
    devs = {d.user_id: d for d in (await ctx.db.execute(select(Device).where(
        Device.user_id.in_(users), Device.status == DeviceStatus.active))).scalars()} if users else {}
    on_leave = set((await ctx.db.execute(select(Leave.user_id).where(Leave.tenant_id == ctx.tenant_id,
                                                                     Leave.date == today))).scalars())
    out = []
    win = working_window(today, ctx.tz, ctx.tenant.working_hours)
    for u in us:
        x = live.get(str(u.id), {})
        last = x.get("last_call_at")
        last_dt = datetime.fromisoformat(last) if last else None
        dev = devs.get(u.id)
        target = await work.target_for(ctx.db, ctx.tenant, u, Period.day, "calls_made", today)
        made = x.get("calls_made", 0)
        tcol = colours.calls_vs_target(made, float(target) if target else None, th)
        if u.id in on_leave:
            st, col = "On leave", "grey"
        elif dev is not None and [f for f in (dev.tamper_flags or []) if f not in ("battery_optimisation_on",
                                                                                   "autostart_blocked")]:
            st, col = "Device issue", "red"
        elif dev is None or dev.last_heartbeat_at is None or now - dev.last_heartbeat_at > timedelta(
                minutes=int(th["heartbeat_silence_min"])):
            st, col = ("Offline", "red") if win and win[0] <= now <= win[1] else ("Offline", "grey")
        elif last_dt and now - last_dt <= timedelta(minutes=15):
            st, col = "Active", "green"
        elif last_dt and now - last_dt <= timedelta(minutes=30):
            st, col = "On break", "yellow"
        else:
            st, col = "Idle", "yellow"
        out.append({"user_id": str(u.id), "name": u.name, "status": st, "colour": col,
                    "colour_reason": st if st != "Device issue" else ", ".join(dev.tamper_flags),  # type: ignore
                    "last_call_at": last, "calls_made": made, "target": float(target) if target else None,
                    "target_colour": tcol[0], "target_colour_reason": tcol[1],
                    "idle_minutes": x.get("idle_minutes", 0)})
    return sorted(out, key=lambda r: ({"red": 0, "yellow": 1, "green": 2, "grey": 3}.get(r["colour"], 4), r["name"]))


async def calls_by_hour(ctx: Any, f: Filters, users: list[uuid.UUID]) -> list[dict[str, Any]]:
    z = tz(ctx.tz)
    day = f.d_to

    async def per_hour(d: date) -> Counter:
        a, b = day_bounds_utc(d, ctx.tz)
        rows = (await ctx.db.execute(select(Call.started_at).where(
            Call.tenant_id == ctx.tenant_id, Call.user_id.in_(users) if users else Call.user_id.is_(None),
            Call.direction == Direction.outgoing, Call.started_at >= a, Call.started_at < b))).scalars().all()
        return Counter(st.astimezone(z).hour for st in rows)
    today = await per_hour(day)
    past = [await per_hour(day - timedelta(days=7 * i)) for i in range(1, 5)]
    return [{"hour": h, "today": today.get(h, 0), "avg_4w_same_weekday": round(sum(p.get(h, 0) for p in past) / 4, 1)}
            for h in range(24)]


async def home(ctx: Any, f: Filters, lb_metric: str | None) -> dict[str, Any]:
    users = await scope_users(ctx, f)
    th = thresholds(ctx.settings)
    _, cur = await _metrics(ctx, f, users)
    p_from, p_to = prev_period(f)
    _, prev = await _metrics(ctx, f, users, p_from, p_to)
    target = await _targets_sum(ctx, users, "calls_made", f.d_from, f.d_to)
    status = await telecaller_status(ctx, users)
    active_now = sum(1 for s in status if s["status"] == "Active")
    ret_pct = cur["missed_returned_15m_pct"]
    ret_col = ("grey", "No missed calls") if ret_pct is None else (
        ("green", f"{ret_pct}% returned within 15 min") if ret_pct >= 90 else
        ("yellow", f"{ret_pct}% returned within 15 min") if ret_pct >= 70 else
        ("red", f"Only {ret_pct}% returned within 15 min"))
    fu_pct = cur["followup_on_time_pct"]
    tiles = [
        tile("calls_made", "Calls made", cur["calls_made"], prev["calls_made"],
             colours.calls_vs_target(cur["calls_made"], target, th)),
        tile("connected", "Connected", cur["connected"], prev["connected"],
             colours.ratio_vs(cur["connected"], prev["connected"])),
        tile("connect_rate", "Connect rate", round(cur["connect_rate"] * 100, 1), round(prev["connect_rate"] * 100, 1),
             colours.ratio_vs(cur["connect_rate"], prev["connect_rate"]), "%"),
        tile("talk_time", "Talk time", cur["talk_seconds"], prev["talk_seconds"],
             colours.ratio_vs(cur["talk_seconds"], prev["talk_seconds"]), "seconds"),
        tile("missed", "Missed calls", cur["missed"], prev["missed"],
             ("green", "No missed calls") if cur["missed"] == 0 else
             ("red", f"{cur['missed_not_returned']} not returned") if cur["missed_not_returned"] else
             ("yellow", "All returned")),
        tile("returned_15m_pct", "Returned within 15 min", ret_pct, prev["missed_returned_15m_pct"], ret_col, "%"),
        tile("followups", "Follow-ups done / due",
             {"done": cur["followups_done_on_time"] + cur["followups_done_late"], "due": cur["followups_due"]},
             None, colours.followups_on_time(fu_pct)),
        tile("site_visits_booked", "Site visits booked", cur["site_visits_booked"], prev["site_visits_booked"],
             colours.ratio_vs(cur["site_visits_booked"], prev["site_visits_booked"])),
        tile("bookings", "Bookings won", cur["bookings"], prev["bookings"],
             ("green", f"{cur['bookings']} bookings") if cur["bookings"] else ("blue", "No bookings yet")),
        tile("active_now", "Active now", active_now, None,
             ("green", f"{active_now} of {len(status)} calling") if status and active_now >= len(status) * .7
             else ("yellow", f"{active_now} of {len(status)} calling")),
    ]
    alert_q = select(Alert).where(Alert.tenant_id == ctx.tenant_id, Alert.status == AlertStatus.open,
                                  Alert.severity == Severity.red)
    if users is not None:
        alert_q = alert_q.where(or_(Alert.user_id.in_(users), Alert.user_id.is_(None)) if ctx.role ==
                                Role.client_admin else Alert.user_id.in_(users))
    red = (await ctx.db.execute(alert_q.order_by(Alert.created_at.desc()).limit(20))).scalars().all()
    names = dict((await ctx.db.execute(select(User.id, User.name).where(User.tenant_id == ctx.tenant_id))).all())
    metric = lb_metric or effective(ctx.settings).get("leaderboard_metric", "connected")
    lb = await leaderboard(ctx.db, ctx.tenant, metric, f.d_from, f.d_to, users)
    return {"filters": f.as_dict(), "tiles": tiles, "red_alerts": [alert_out(a, names) for a in red],
            "calls_by_hour": await calls_by_hour(ctx, f, users), "telecaller_status": status,
            "leaderboard": {"metric": metric, "top": lb[:5], "bottom": list(reversed(lb[-5:])) if len(lb) > 5 else []}}


# ---------------------------------------------------------------- telecallers
METRIC_COLUMNS = ["calls_made", "connected", "connect_rate", "talk_seconds", "avg_call_seconds", "short_calls",
                  "missed", "missed_returned_15m", "avg_return_minutes", "followups_due", "followups_done_on_time",
                  "followups_done_late", "followups_overdue", "site_visits_booked", "site_visits_done", "bookings",
                  "booking_value", "idle_minutes", "recording_capture_rate", "script_score_avg", "wa_sent",
                  "wa_replied", "speed_to_lead_avg_min", "followup_on_time_pct"]


def cell_colours(x: dict[str, Any], th: dict[str, Any], target: float | None, days: int) -> dict[str, dict]:
    cc: dict[str, dict] = {}

    def put(k: str, c: tuple[str, str]) -> None:
        cc[k] = {"colour": c[0], "colour_reason": c[1]}
    put("calls_made", colours.calls_vs_target(x["calls_made"], target, th))
    put("idle_minutes", colours.idle(x["idle_minutes"] / max(days, 1), th))
    put("recording_capture_rate", colours.capture_rate(
        x["recording_capture_rate"] * 100 if x["recording_capture_rate"] is not None else None, th))
    put("speed_to_lead_avg_min", colours.speed_to_lead(x["speed_to_lead_avg_min"], th))
    put("avg_return_minutes", colours.missed_return(x["avg_return_minutes"], False, th)
        if x["avg_return_minutes"] is not None else ("grey", "No returned calls"))
    put("followup_on_time_pct", colours.followups_on_time(x["followup_on_time_pct"]))
    put("followups_overdue", ("red", f"{x['followups_overdue']} overdue") if x["followups_overdue"]
        else ("green", "None overdue"))
    put("missed", ("red", f"{x['missed_not_returned']} not returned") if x["missed_not_returned"]
        else ("green", "All returned"))
    put("short_calls", ("yellow", f"{x['short_calls']} calls under 10 s") if x["short_calls"] > 3
        else ("green", "Few short calls"))
    s = x["script_score_avg"]
    put("script_score_avg", ("grey", "No scored calls") if s is None else ("green", f"Score {s}") if s >= 75
        else ("yellow", f"Score {s}") if s >= 50 else ("red", f"Score {s}"))
    return cc


async def telecallers(ctx: Any, f: Filters) -> dict[str, Any]:
    users = await scope_users(ctx, f)
    th = thresholds(ctx.settings)
    per, tot = await _metrics(ctx, f, users)
    n = max(len(users), 1)
    names = dict((await ctx.db.execute(select(User.id, User.name).where(User.id.in_(users)))).all()) if users else {}
    table = []
    for uid in users:
        x = per.get(str(uid)) or metrics.finish({k: 0 for k in metrics.COUNTER_FIELDS} | {"booking_value": 0.0})
        target = await _targets_sum(ctx, [uid], "calls_made", f.d_from, f.d_to)
        row = {"user_id": str(uid), "name": names.get(uid)}
        row.update({k: (float(x[k]) if isinstance(x.get(k), float) else x.get(k)) for k in METRIC_COLUMNS})
        row["calls_target"] = target
        row["colours"] = cell_colours(x, th, target, f.days)
        table.append(row)
    table.sort(key=lambda r: -(r["calls_made"] or 0))
    # daily trend per telecaller
    rows = (await ctx.db.execute(select(MetricsDailyUser).where(
        MetricsDailyUser.tenant_id == ctx.tenant_id, MetricsDailyUser.user_id.in_(users) if users else False,
        MetricsDailyUser.date >= f.d_from, MetricsDailyUser.date <= f.d_to))).scalars().all()
    trend: dict[str, list] = defaultdict(list)
    for r in rows:
        trend[str(r.user_id)].append({"date": r.date.isoformat(), "calls_made": r.calls_made,
                                      "connected": r.connected, "talk_seconds": r.talk_seconds})
    today = local_today(ctx.tz)
    if f.d_from <= today <= f.d_to:
        live = await metrics.live_day(ctx.db, ctx.tenant, today)
        for uid in users:
            x = live.get(str(uid))
            if x:
                trend[str(uid)] = [p for p in trend[str(uid)] if p["date"] != today.isoformat()] + [
                    {"date": today.isoformat(), "calls_made": x["calls_made"], "connected": x["connected"],
                     "talk_seconds": x["talk_seconds"]}]
    fu = tot["followup_on_time_pct"]
    stl = tot["speed_to_lead_avg_min"]
    tiles = [tile("avg_calls", "Avg calls per telecaller per day", round(tot["calls_made"] / n / f.days, 1), None,
                  ("blue", "Average")),
             tile("avg_talk_time", "Avg talk time per telecaller per day", round(tot["talk_seconds"] / n / f.days),
                  None, ("blue", "Average"), "seconds"),
             tile("avg_connect_rate", "Avg connect rate", round(tot["connect_rate"] * 100, 1), None,
                  ("blue", "Average"), "%"),
             tile("followup_on_time_pct", "Follow-up on-time %", fu, None, colours.followups_on_time(fu), "%"),
             tile("speed_to_lead", "Speed to lead", stl, None, colours.speed_to_lead(stl, th), "minutes")]
    comparison = [{"name": r["name"], "user_id": r["user_id"], "calls_made": r["calls_made"],
                   "connected": r["connected"], "talk_seconds": r["talk_seconds"], "bookings": r["bookings"]}
                  for r in table]
    return {"filters": f.as_dict(), "tiles": tiles, "comparison": comparison,
            "daily_trend": [{"user_id": uid, "name": names.get(uuid.UUID(uid)), "series": sorted(s, key=lambda p: p["date"])}
                            for uid, s in trend.items()], "table": table}


# ---------------------------------------------------------------------- calls
async def calls_overview(ctx: Any, f: Filters) -> dict[str, Any]:
    users = await scope_users(ctx, f)
    conds = await call_filter(ctx, f, users)
    conds.append(Call.direction != Direction.blocked)
    row = (await ctx.db.execute(select(
        func.count(), func.count().filter(Call.direction == Direction.outgoing),
        func.count().filter(and_(Call.direction == Direction.incoming)),
        func.count().filter(Call.direction == Direction.missed),
        func.count().filter(Call.direction == Direction.rejected),
        func.count().filter(and_(Call.duration_seconds > 0, Call.duration_seconds < 10,
                                 Call.direction.in_([Direction.incoming, Direction.outgoing]))))
        .where(*conds))).one()
    z = tz(ctx.tz)
    split_rows = (await ctx.db.execute(select(Call.started_at, Call.result_tag).where(*conds))).all()
    split: dict[str, Counter] = defaultdict(Counter)
    for st, tag in split_rows:
        split[st.astimezone(z).date().isoformat()][tag or "Unknown"] += 1
    tiles = [{"key": k, "label": l, "value": v} for k, l, v in zip(
        ("total", "outgoing", "incoming", "missed", "rejected", "short"),
        ("Total calls", "Outgoing", "Incoming (answered)", "Missed", "Rejected", "Short calls (<10 s)"), row)]
    return {"filters": f.as_dict(), "tiles": tiles,
            "outcome_split": [{"date": d, "counts": dict(c)} for d, c in sorted(split.items())]}


# ---------------------------------------------------------------------- leads
FUNNEL = ["New", "Contacted", "Interested", "Site visit scheduled", "Site visit done", "Negotiation", "Booked"]


async def leads_overview(ctx: Any, f: Filters) -> dict[str, Any]:
    from app.services.leads import scope_leads
    base = await scope_leads(ctx, select(Lead))
    base = base.where(Lead.created_at >= f.start, Lead.created_at < f.end)
    if f.user_id:
        base = base.where(Lead.owner_id == f.user_id)
    if f.team_id:
        base = base.where(Lead.owner_id.in_(select(User.id).where(User.team_id == f.team_id)))
    if f.project_id:
        base = base.where(Lead.project_id == f.project_id)
    if f.source:
        base = base.where(Lead.source == f.source)
    leads = (await ctx.db.execute(base)).scalars().all()
    n = len(leads)
    order = {s: i for i, s in enumerate(FUNNEL)}
    reached = Counter()
    for l in leads:
        idx = order.get(l.status, 1 if l.first_contact_at else 0)
        if l.status in ("Lost", "Junk"):
            idx = 1 if l.first_contact_at else 0
        for i in range(idx + 1):
            reached[FUNNEL[i]] += 1
    funnel, prev = [], None
    for s in FUNNEL:
        c = reached[s]
        funnel.append({"stage": s, "count": c, "drop_off": (prev - c) if prev is not None else 0,
                       "drop_off_pct": _pct(prev - c, prev) if prev else None})
        prev = c
    lead_ids = [l.id for l in leads]
    bookings_by_src = Counter()
    if lead_ids:
        for src, cnt in (await ctx.db.execute(select(Lead.source, func.count()).join(Booking, Booking.lead_id == Lead.id)
                                              .where(Lead.id.in_(lead_ids), Booking.cancelled.is_(False))
                                              .group_by(Lead.source))).all():
            bookings_by_src[src or "Unknown"] = cnt
    src = Counter(l.source or "Unknown" for l in leads)
    lost = Counter(l.lost_reason or "Unspecified" for l in leads if l.status == "Lost")
    now = utcnow()
    ageing = Counter()
    for l in leads:
        if l.status in ("Booked", "Lost", "Junk") or l.archived:
            continue
        age = (now - l.created_at).days
        ageing["0-2" if age <= 2 else "3-7" if age <= 7 else "8-15" if age <= 15 else "15+"] += 1
    untouched = sum(1 for l in leads if l.status not in ("Booked", "Lost", "Junk") and (
        l.last_contact_at is None or now - l.last_contact_at > timedelta(days=3)))
    contacted = sum(1 for l in leads if l.first_contact_at is not None)
    bookings = sum(bookings_by_src.values())
    tiles = [{"key": "new", "label": "New leads", "value": n},
             {"key": "contacted_pct", "label": "Contacted %", "value": _pct(contacted, n),
              "colour": "green" if (_pct(contacted, n) or 0) >= 90 else "yellow" if (_pct(contacted, n) or 0) >= 70
              else "red", "colour_reason": f"{contacted} of {n} contacted"},
             {"key": "interested", "label": "Interested", "value": reached["Interested"]},
             {"key": "site_visits", "label": "Site visits", "value": reached["Site visit done"]},
             {"key": "bookings", "label": "Bookings", "value": bookings},
             {"key": "conversion_pct", "label": "Conversion %", "value": _pct(bookings, n)},
             {"key": "untouched", "label": "Untouched 3+ days", "value": untouched,
              "colour": "red" if untouched else "green", "colour_reason": f"{untouched} leads not contacted for 3+ days"}]
    return {"filters": f.as_dict(), "tiles": tiles, "funnel": funnel,
            "sources": [{"source": s, "leads": c, "bookings": bookings_by_src.get(s, 0)} for s, c in src.most_common()],
            "lost_reasons": [{"reason": r, "count": c} for r, c in lost.most_common()],
            "ageing": [{"bucket": b, "count": ageing.get(b, 0)} for b in ("0-2", "3-7", "8-15", "15+")]}


# ------------------------------------------------------------------ follow-ups
async def followups_overview(ctx: Any, f: Filters) -> dict[str, Any]:
    users = await scope_users(ctx, f)
    rows = (await ctx.db.execute(select(Followup, Lead).join(Lead, Lead.id == Followup.lead_id).where(
        Followup.tenant_id == ctx.tenant_id, Followup.user_id.in_(users) if users else False,
        Followup.due_at >= f.start, Followup.due_at < f.end, Followup.status != FollowupStatus.cancelled))).all()
    names = dict((await ctx.db.execute(select(User.id, User.name).where(User.id.in_(users)))).all()) if users else {}
    c = Counter(fu.status for fu, _ in rows)
    due = len(rows)
    disc: dict[uuid.UUID, Counter] = defaultdict(Counter)
    for fu, _ in rows:
        disc[fu.user_id][fu.status.value] += 1
    visits = (await ctx.db.execute(select(SiteVisit, Lead).join(Lead, Lead.id == SiteVisit.lead_id).where(
        SiteVisit.tenant_id == ctx.tenant_id, SiteVisit.user_id.in_(users) if users else False,
        SiteVisit.scheduled_at >= f.start, SiteVisit.scheduled_at < f.end))).all()
    feed = [{"kind": "followup", **work.followup_out(fu, ctx.tz, l, names.get(fu.user_id))} for fu, l in rows]
    feed += [{"kind": "site_visit", "due_at": iso(v.scheduled_at), "user": names.get(v.user_id), **work.visit_out(v, l)}
             for v, l in visits]
    feed.sort(key=lambda e: e.get("due_at") or "")
    on_time = _pct(c[FollowupStatus.done_on_time], due)
    tiles = [{"key": "due", "label": "Due", "value": due},
             {"key": "done_on_time", "label": "Done on time", "value": c[FollowupStatus.done_on_time],
              "colour": "green", "colour_reason": "Done on time"},
             {"key": "done_late", "label": "Done late", "value": c[FollowupStatus.done_late], "colour": "yellow",
              "colour_reason": "Done after the due time"},
             {"key": "overdue", "label": "Overdue", "value": c[FollowupStatus.overdue], "colour": "red",
              "colour_reason": "Not done"},
             {"key": "on_time_pct", "label": "On-time %", "value": on_time,
              "colour": colours.followups_on_time(on_time)[0], "colour_reason": colours.followups_on_time(on_time)[1]}]
    discipline = [{"user_id": str(u), "name": names.get(u), "on_time": d.get("done_on_time", 0),
                   "late": d.get("done_late", 0), "missed": d.get("overdue", 0), "pending": d.get("due", 0),
                   "on_time_pct": _pct(d.get("done_on_time", 0), sum(d.values()))} for u, d in disc.items()]
    return {"filters": f.as_dict(), "tiles": tiles, "calendar": feed, "discipline": discipline}


# ------------------------------------------------------------------------ wins
async def wins(ctx: Any, f: Filters, metric: str, period: str, team_vs_team: bool) -> dict[str, Any]:
    users = await scope_users(ctx, f)
    today = local_today(ctx.tz)
    names = dict((await ctx.db.execute(select(User.id, User.name).where(User.id.in_(users)))).all()) if users else {}
    six = (today.replace(day=1) - timedelta(days=160)).replace(day=1)
    month = func.date_trunc(literal_column("'month'"), Booking.booked_on)
    rows = (await ctx.db.execute(select(Booking.user_id, month, func.count(), func.sum(Booking.booking_value)).where(
        Booking.tenant_id == ctx.tenant_id, Booking.user_id.in_(users) if users else False,
        Booking.booked_on >= six, Booking.cancelled.is_(False)).group_by(Booking.user_id, month))).all()
    by_month = [{"user_id": str(u), "name": names.get(u), "month": m.strftime("%Y-%m"), "bookings": n,
                 "booking_value": float(v or 0)} for u, m, n, v in rows]
    p_from = today if period == "today" else (today - timedelta(days=today.weekday()) if period == "week"
                                              else today.replace(day=1))
    lb = await leaderboard(ctx.db, ctx.tenant, metric, p_from, today, users, by_team=team_vs_team)
    badges = (await ctx.db.execute(select(BadgeAward).where(
        BadgeAward.tenant_id == ctx.tenant_id, BadgeAward.user_id.in_(users) if users else False)
        .order_by(BadgeAward.awarded_at.desc()).limit(50))).scalars().all()
    from app.services.watchers import BADGES
    comm = (await ctx.db.execute(select(Booking.user_id, func.count(), func.sum(Booking.booking_value),
                                        func.sum(Booking.commission_amount)).where(
        Booking.tenant_id == ctx.tenant_id, Booking.user_id.in_(users) if users else False,
        Booking.booked_on >= f.d_from, Booking.booked_on <= f.d_to, Booking.cancelled.is_(False))
        .group_by(Booking.user_id))).all()
    return {"filters": f.as_dict(), "bookings_by_month": by_month,
            "leaderboard": {"metric": metric, "period": period, "team_vs_team": team_vs_team, "rows": lb},
            "badges": [{"user_id": str(b.user_id), "name": names.get(b.user_id), "badge": b.badge,
                        "label": BADGES.get(b.badge, b.badge), "period": b.period, "awarded_at": iso(b.awarded_at)}
                       for b in badges],
            "commission": [{"user_id": str(u), "name": names.get(u), "bookings": n, "booking_value": float(v or 0),
                            "commission": float(c or 0)} for u, n, v, c in comm]}


# ------------------------------------------------------------------ attendance
async def attendance(ctx: Any, f: Filters) -> dict[str, Any]:
    if f.days > 62:
        from app.errors import ApiError
        raise ApiError(400, "range_too_large", "Attendance range is limited to 62 days")
    users = await scope_users(ctx, f)
    names = dict((await ctx.db.execute(select(User.id, User.name).where(User.id.in_(users)))).all()) if users else {}
    rows = {(r.user_id, r.date): r for r in (await ctx.db.execute(select(AttendanceDay).where(
        AttendanceDay.tenant_id == ctx.tenant_id, AttendanceDay.user_id.in_(users) if users else False,
        AttendanceDay.date >= f.d_from, AttendanceDay.date <= f.d_to))).scalars()}
    leaves = {(l.user_id, l.date): l.type for l in (await ctx.db.execute(select(Leave).where(
        Leave.tenant_id == ctx.tenant_id, Leave.date >= f.d_from, Leave.date <= f.d_to))).scalars()}
    from app.models_work import Holiday
    hols = {h.date: h.name for h in (await ctx.db.execute(select(Holiday).where(
        Holiday.tenant_id == ctx.tenant_id, Holiday.date >= f.d_from, Holiday.date <= f.d_to))).scalars()}
    today = local_today(ctx.tz)
    live = await metrics.live_day(ctx.db, ctx.tenant, today) if f.d_from <= today <= f.d_to else {}
    th = thresholds(ctx.settings)
    out = []
    d = f.d_from
    while d <= f.d_to:
        for uid in users:
            r = rows.get((uid, d))
            lx = live.get(str(uid)) if d == today else None
            idle = (lx or {}).get("idle_minutes") if lx else (r.idle_minutes if r else 0)
            active = (lx or {}).get("active_minutes") if lx else (r.active_minutes if r else 0)
            off = leaves.get((uid, d)) or ("holiday: " + hols[d] if d in hols else None)
            if off is None and working_window(d, ctx.tz, ctx.tenant.working_hours) is None:
                off = "weekly off"
            col = ("grey", off) if off else colours.idle(idle or 0, th)
            out.append({"date": d.isoformat(), "user_id": str(uid), "name": names.get(uid),
                        "checkin_at": iso(r.checkin_at) if r else None,
                        "first_call_at": (lx or {}).get("first_call_at") or (iso(r.first_call_at) if r else None),
                        "last_call_at": (lx or {}).get("last_call_at") or (iso(r.last_call_at) if r else None),
                        "checkout_at": iso(r.checkout_at) if r else None,
                        "active_hours": round((active or 0) / 60, 2), "idle_minutes": idle or 0,
                        "leave_or_holiday": off, "colour": col[0], "colour_reason": col[1]})
        d += timedelta(days=1)
    return {"filters": f.as_dict(), "rows": out}


# ----------------------------------------------------------- shared customers
async def shared_customers(ctx: Any, f: Filters, decision: str | None) -> dict[str, Any]:
    users = await scope_users(ctx, f)
    stmt = select(SharedCustomerEvent, Lead).join(Lead, Lead.id == SharedCustomerEvent.lead_id).where(
        SharedCustomerEvent.tenant_id == ctx.tenant_id, SharedCustomerEvent.occurred_at >= f.start,
        SharedCustomerEvent.occurred_at < f.end)
    if ctx.role != Role.client_admin or f.team_id or f.user_id:
        stmt = stmt.where(or_(SharedCustomerEvent.original_owner_id.in_(users),
                              SharedCustomerEvent.other_user_id.in_(users)))
    if decision:
        stmt = stmt.where(SharedCustomerEvent.decision == decision)
    rows = (await ctx.db.execute(stmt.order_by(SharedCustomerEvent.occurred_at.desc()).limit(500))).all()
    names = dict((await ctx.db.execute(select(User.id, User.name).where(User.tenant_id == ctx.tenant_id))).all())
    by_lead: dict[uuid.UUID, list] = defaultdict(list)
    for ev, lead in rows:
        by_lead[lead.id].append((ev, lead))
    items = []
    for evs in by_lead.values():
        for ev, lead in evs:
            items.append({"id": str(ev.id), "lead_id": str(lead.id), "customer": lead.name or lead.phone,
                          "phone": lead.phone, "original_owner": names.get(ev.original_owner_id),
                          "original_owner_id": iso(ev.original_owner_id),
                          "other_telecallers": sorted({names.get(e.other_user_id) for e, _ in evs if
                                                       names.get(e.other_user_id)}),
                          "other_user": names.get(ev.other_user_id), "other_user_id": str(ev.other_user_id),
                          "channel": ev.channel.value, "first_touch_at": iso(ev.first_touch_at),
                          "latest_touch_at": iso(ev.occurred_at), "touches": ev.touches,
                          "decision": ev.decision.value, "decided_at": iso(ev.decided_at),
                          "colour": "yellow" if ev.decision.value == "pending" else "grey",
                          "colour_reason": "Shared customer: decision pending" if ev.decision.value == "pending"
                          else f"Decided: {ev.decision.value}"})
    return {"filters": f.as_dict(), "items": items, "pending": sum(1 for i in items if i["decision"] == "pending")}


_ = (case, LeadStatus, range_bounds_utc)
