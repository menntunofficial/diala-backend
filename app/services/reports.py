"""Diala's Morning Brief / Evening Report / Weekly Summary and the
telecaller app screens (morning plan, evening summary).

Generated server-side once per recipient per day: ``report_runs`` has a
unique (tenant, type, recipient, date, channel) so a second run, or a second
replica, inserts nothing. Channels come from ``report_preferences``
(``dashboard_inbox``, ``pdf``, ``app``; stored as a list so later channels
can be added). Nothing is pushed: dashboard inbox items and app screens are
read when opened. PDFs are rendered with WeasyPrint using Noto Devanagari
fonts so Hindi text renders correctly. Reports are skipped on a user's leave
days and on tenant holidays.
"""
from __future__ import annotations

import html
import uuid
from collections import Counter
from datetime import date, timedelta
from typing import Any

from jinja2 import Environment, select_autoescape
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.bootstrap import s3_storage
from app.config import get_settings
from app.database import tenant_session
from app.enums import AlertStatus, Direction, FollowupStatus, Period, Role, Severity, UserStatus
from app.models_calls import Call
from app.models_leads import Lead, LeadEvent
from app.models_ops import Alert, ReportPreference, ReportRun
from app.models_tenancy import Tenant, User
from app.models_work import Booking, Followup, Holiday, Leave, SiteVisit
from app.services import inbox, metrics, work
from app.services.scope import team_member_ids
from app.utils.phone import mask
from app.utils.time import day_bounds_utc, local_today, range_bounds_utc, utcnow

DIALA_INTRO = ("Hi, I'm Diala. I keep track of every call and follow-up your team handles, and tell you what needs "
               "attention, every morning and every evening.")

REPORTS: dict[str, dict[str, Any]] = {
    "morning_plan": {"title": "Your plan for today", "roles": (Role.telecaller,), "channels": ["app"],
                     "link": "app://my-day"},
    "morning_brief_manager": {"title": "Diala's Morning Brief", "roles": (Role.manager,),
                              "channels": ["dashboard_inbox"], "link": "/dashboard/home?range=yesterday"},
    "morning_brief_owner": {"title": "Diala's Morning Brief", "roles": (Role.client_admin,),
                            "channels": ["dashboard_inbox"], "link": "/dashboard/home?range=yesterday"},
    "evening_summary": {"title": "Your day", "roles": (Role.telecaller,), "channels": ["app"], "link": "app://me/today"},
    "evening_report_manager": {"title": "Diala's Evening Report", "roles": (Role.manager,),
                               "channels": ["dashboard_inbox"], "link": "/dashboard/telecallers?range=today"},
    "evening_report_owner": {"title": "Diala's Evening Report", "roles": (Role.client_admin,),
                             "channels": ["dashboard_inbox", "pdf"], "link": "/dashboard/home?range=today"},
    "weekly_summary": {"title": "Diala's Weekly Summary", "roles": (Role.client_admin,),
                       "channels": ["dashboard_inbox", "pdf"], "link": "/dashboard/leads?range=last_7_days"},
}
ALLOWED_CHANNELS = {"dashboard_inbox", "pdf", "app"}


async def _users(db: AsyncSession, tenant: Tenant, roles: tuple[Role, ...]) -> list[User]:
    return list((await db.execute(select(User).where(User.tenant_id == tenant.id, User.role.in_(roles),
                                                     User.status == UserStatus.active))).scalars())


async def _team(db: AsyncSession, tenant: Tenant, user: User) -> list[uuid.UUID]:
    if user.role == Role.telecaller:
        return [user.id]
    if user.role == Role.manager:
        ids = await team_member_ids(db, tenant.id, user.id)
    else:
        ids = list((await db.execute(select(User.id).where(User.tenant_id == tenant.id))).scalars())
    return list((await db.execute(select(User.id).where(User.id.in_(ids), User.role == Role.telecaller))).scalars())


async def _names(db: AsyncSession, tenant_id: uuid.UUID) -> dict[uuid.UUID, str]:
    return dict((await db.execute(select(User.id, User.name).where(User.tenant_id == tenant_id))).all())


def _fmt_secs(s: float) -> str:
    s = int(s or 0)
    return f"{s // 3600}h {(s % 3600) // 60}m" if s >= 3600 else f"{s // 60}m"


async def _day_totals(db: AsyncSession, tenant: Tenant, d: date, users: list[uuid.UUID]
                      ) -> tuple[dict[str, dict], dict[str, Any]]:
    per = await metrics.range_metrics(db, tenant, d, d, users, local_today(tenant.timezone))
    return per, metrics.totals(per)


async def _calls_target(db: AsyncSession, tenant: Tenant, users: list[uuid.UUID], d: date) -> float | None:
    us = (await db.execute(select(User).where(User.id.in_(users)))).scalars().all() if users else []
    vals = [await work.target_for(db, tenant, u, Period.day, "calls_made", d) for u in us]
    vals = [float(v) for v in vals if v is not None]
    return sum(vals) if vals else None


# ------------------------------------------------------------ builders
async def build_report(db: AsyncSession, tenant: Tenant, user: User, rtype: str, d: date) -> dict[str, Any]:
    meta = REPORTS[rtype]
    team = await _team(db, tenant, user)
    names = await _names(db, tenant.id)
    sections: list[dict[str, Any]] = []
    voice = ""
    yday = d - timedelta(days=1)
    start, end = day_bounds_utc(d, tenant.timezone)

    if rtype == "morning_plan":
        from app.services import metrics as m
        fus = (await db.execute(select(Followup, Lead).join(Lead, Lead.id == Followup.lead_id).where(
            Followup.user_id == user.id, Followup.status.in_([FollowupStatus.due, FollowupStatus.overdue]),
            Followup.due_at < end).order_by(Followup.due_at))).all()
        overdue = [(f, l) for f, l in fus if f.status == FollowupStatus.overdue or f.due_at < start]
        today_f = [(f, l) for f, l in fus if (f, l) not in overdue]
        cb = (await db.execute(select(Call).where(Call.user_id == user.id, Call.direction.in_(
            [Direction.missed, Direction.rejected]), Call.returned_at.is_(None),
            Call.started_at >= start - timedelta(days=2)))).scalars().all()
        visits = (await db.execute(select(SiteVisit, Lead).join(Lead, Lead.id == SiteVisit.lead_id).where(
            SiteVisit.user_id == user.id, SiteVisit.scheduled_at >= start, SiteVisit.scheduled_at < end,
            SiteVisit.cancelled.is_(False)))).all()
        new_leads = (await db.execute(select(func.count()).select_from(Lead).where(
            Lead.owner_id == user.id, Lead.first_contact_at.is_(None), Lead.archived.is_(False)))).scalar() or 0
        _, yt = await _day_totals(db, tenant, yday, [user.id])
        target = await _calls_target(db, tenant, [user.id], yday)
        to_make = len(fus) + len(cb) + new_leads
        voice = (f"Good morning {user.name}! Diala lined up {to_make} calls for today: {len(overdue)} overdue "
                 f"follow-ups, {len(today_f)} follow-ups due, {len(cb)} callbacks and {new_leads} new leads.")
        sections = [
            {"title": "Today's calls to make", "kind": "stats", "items": {"Overdue follow-ups": len(overdue),
                                                                          "Follow-ups due today": len(today_f),
                                                                          "Callbacks pending": len(cb),
                                                                          "New leads": new_leads}},
            {"title": "Overdue follow-ups", "kind": "table", "columns": ["Customer", "Was due"],
             "rows": [[l.name or mask(l.phone), f.due_at.isoformat()] for f, l in overdue[:20]]},
            {"title": "Site visits today", "kind": "table", "columns": ["Customer", "Time"],
             "rows": [[l.name or mask(l.phone), v.scheduled_at.isoformat()] for v, l in visits]},
            {"title": "Yesterday vs target", "kind": "stats",
             "items": {"Calls made": yt["calls_made"], "Target": target, "Connected": yt["connected"],
                       "Talk time": _fmt_secs(yt["talk_seconds"])}}]
        _ = m

    elif rtype in ("morning_brief_manager", "morning_brief_owner"):
        per, tot = await _day_totals(db, tenant, yday, team)
        target = await _calls_target(db, tenant, team, yday)
        fus = (await db.execute(select(Followup.user_id, Followup.status, func.count()).where(
            Followup.tenant_id == tenant.id, Followup.user_id.in_(team) if team else False,
            or_due_today(start, end)).group_by(Followup.user_id, Followup.status))).all()
        visits_today = (await db.execute(select(func.count()).select_from(SiteVisit).where(
            SiteVisit.tenant_id == tenant.id, SiteVisit.user_id.in_(team) if team else False,
            SiteVisit.scheduled_at >= start, SiteVisit.scheduled_at < end))).scalar() or 0
        if rtype == "morning_brief_manager":
            overdue = Counter()
            due = Counter()
            for uid, st, n in fus:
                (overdue if st == FollowupStatus.overdue else due)[uid] += n
            untouched = (await db.execute(select(Lead).where(
                Lead.tenant_id == tenant.id, Lead.owner_id.in_(team) if team else False, Lead.archived.is_(False),
                Lead.status.notin_(["Booked", "Lost", "Junk"]),
                func.coalesce(Lead.last_contact_at, Lead.created_at) < utcnow() - timedelta(days=3))
                .order_by(Lead.created_at).limit(10))).scalars().all()
            hot = (await db.execute(select(Lead).where(Lead.tenant_id == tenant.id, Lead.owner_id.in_(team) if team
                                                       else False, Lead.hot_flag.is_(True),
                                                       Lead.status.notin_(["Booked", "Lost", "Junk"])).limit(10)
                                    )).scalars().all()
            voice = (f"Good morning {user.name}. Diala noticed your team made {tot['calls_made']} calls yesterday"
                     f"{f' against a target of {int(target)}' if target else ''}, with "
                     f"{sum(overdue.values())} follow-ups overdue and {len(hot)} hot leads to chase.")
            sections = [
                {"title": "Yesterday's team result", "kind": "stats", "items": {
                    "Calls made": tot["calls_made"], "Connected": tot["connected"],
                    "Connect rate": f"{tot['connect_rate'] * 100:.0f}%", "Talk time": _fmt_secs(tot["talk_seconds"]),
                    "Site visits done": tot["site_visits_done"], "Bookings": tot["bookings"]}},
                {"title": "Today's follow-ups and visits", "kind": "stats",
                 "items": {"Follow-ups due today": sum(due.values()), "Site visits today": visits_today}},
                {"title": "Overdue per telecaller", "kind": "table", "columns": ["Telecaller", "Overdue"],
                 "rows": [[names.get(u), n] for u, n in overdue.most_common()]},
                {"title": "Leads untouched 3+ days", "kind": "table", "columns": ["Customer", "Owner"],
                 "rows": [[l.name or mask(l.phone), names.get(l.owner_id)] for l in untouched]},
                {"title": "Hot leads to chase", "kind": "table", "columns": ["Customer", "Owner", "Status"],
                 "rows": [[l.name or mask(l.phone), names.get(l.owner_id), l.status] for l in hot]}]
        else:
            ranked = sorted(per.items(), key=lambda kv: kv[1]["connected"], reverse=True)
            best = names.get(uuid.UUID(ranked[0][0])) if ranked else None
            weakest = names.get(uuid.UUID(ranked[-1][0])) if len(ranked) > 1 else None
            red = (await db.execute(select(Alert).where(
                Alert.tenant_id == tenant.id, Alert.severity == Severity.red, Alert.status == AlertStatus.open,
                Alert.created_at < start).order_by(Alert.created_at.desc()).limit(10))).scalars().all()
            voice = (f"Good morning {user.name}. Yesterday your team made {tot['calls_made']} calls, connected "
                     f"{tot['connected']}, did {tot['site_visits_done']} site visits and booked {tot['bookings']}. "
                     f"Diala noticed {len(red)} red alerts not acted on.")
            sections = [
                {"title": "Yesterday", "kind": "stats", "items": {
                    "Calls made": tot["calls_made"], "Connect rate": f"{tot['connect_rate'] * 100:.0f}%",
                    "Site visits": tot["site_visits_done"], "Bookings": tot["bookings"],
                    "Booking value": f"INR {tot['booking_value']:,.0f}"}},
                {"title": "Telecallers", "kind": "stats", "items": {"Best": best, "Needs help": weakest}},
                {"title": "Red alerts not acted on", "kind": "list", "items": [a.message for a in red]}]

    elif rtype == "evening_summary":
        _, tot = await _day_totals(db, tenant, d, [user.id])
        from app.services.watchers import leaderboard
        lb = await leaderboard(db, tenant, "connected", d, d)
        rank = next((r["rank"] for r in lb if r.get("user_id") == str(user.id)), None)
        tomorrow_end = day_bounds_utc(d + timedelta(days=1), tenant.timezone)[1]
        pending = (await db.execute(select(func.count()).select_from(Followup).where(
            Followup.user_id == user.id, Followup.status.in_([FollowupStatus.due, FollowupStatus.overdue]),
            Followup.due_at < tomorrow_end))).scalar() or 0
        voice = (f"Well done today, {user.name}. You made {tot['calls_made']} calls and talked for "
                 f"{_fmt_secs(tot['talk_seconds'])}" + (f", rank #{rank} in the team" if rank else "") + ".")
        sections = [{"title": "Today", "kind": "stats", "items": {
            "Calls": tot["calls_made"], "Connected": tot["connected"], "Talk time": _fmt_secs(tot["talk_seconds"]),
            "Follow-ups done / due": f"{tot['followups_done_on_time'] + tot['followups_done_late']} / "
                                     f"{tot['followups_due']}",
            "Site visits": tot["site_visits_done"], "Closes": tot["bookings"], "Rank": rank}},
            {"title": "Pending for tomorrow", "kind": "stats", "items": {"Follow-ups": pending}}]

    elif rtype in ("evening_report_manager", "evening_report_owner"):
        per, tot = await _day_totals(db, tenant, d, team)
        red = (await db.execute(select(Alert).where(
            Alert.tenant_id == tenant.id, Alert.severity == Severity.red, Alert.created_at >= start,
            Alert.created_at < end, *( [Alert.user_id.in_(team)] if rtype == "evening_report_manager" and team
                                       else [])).order_by(Alert.created_at.desc()).limit(20))).scalars().all()
        if rtype == "evening_report_manager":
            from app.services.coaching import listen_list
            top3 = (await listen_list(db, tenant, team, d))[:3]
            voice = (f"Here's today, {user.name}. Your team made {tot['calls_made']} calls; Diala raised "
                     f"{len(red)} red alerts and picked {len(top3)} calls for you to listen to.")
            sections = [
                {"title": "Per telecaller", "kind": "table",
                 "columns": ["Telecaller", "Calls", "Connected", "Talk", "Missed not returned", "Follow-ups missed",
                             "Idle (min)", "Script score"],
                 "rows": [[names.get(uuid.UUID(u)), x["calls_made"], x["connected"], _fmt_secs(x["talk_seconds"]),
                           x["missed_not_returned"], x["followups_overdue"], x["idle_minutes"],
                           x["script_score_avg"]] for u, x in sorted(per.items(), key=lambda kv: -kv[1]["calls_made"])]},
                {"title": "Red alerts", "kind": "list", "items": [a.message for a in red]},
                {"title": "Top 3 calls to listen to", "kind": "table", "columns": ["Telecaller", "Why", "Duration"],
                 "rows": [[c["telecaller"], c["why"], _fmt_secs(c["duration_seconds"])] for c in top3]}]
        else:
            target = await _calls_target(db, tenant, team, d)
            ev = (await db.execute(select(LeadEvent.payload).where(
                LeadEvent.tenant_id == tenant.id, LeadEvent.type == "status_change", LeadEvent.occurred_at >= start,
                LeadEvent.occurred_at < end))).scalars().all()
            pipeline = Counter(p.get("to") for p in ev)
            new_leads = (await db.execute(select(func.count()).select_from(Lead).where(
                Lead.tenant_id == tenant.id, Lead.created_at >= start, Lead.created_at < end))).scalar() or 0
            from app.services.watchers import leaderboard
            lb = await leaderboard(db, tenant, "connected", d, d)
            present = sum(1 for x in per.values() if x["calls_made"] or x["connected"])
            on_leave = (await db.execute(select(func.count()).select_from(Leave).where(
                Leave.tenant_id == tenant.id, Leave.date == d))).scalar() or 0
            voice = (f"Good evening {user.name}. Today: {tot['calls_made']} calls"
                     f"{f' of {int(target)} targeted' if target else ''}, {tot['bookings']} bookings worth "
                     f"INR {tot['booking_value']:,.0f}, {new_leads} new leads.")
            sections = [
                {"title": "Totals vs target", "kind": "stats", "items": {
                    "Calls made": tot["calls_made"], "Target": target, "Connected": tot["connected"],
                    "Talk time": _fmt_secs(tot["talk_seconds"]), "Site visits": tot["site_visits_done"]}},
                {"title": "Pipeline change", "kind": "stats",
                 "items": {"New leads": new_leads, **{k: v for k, v in pipeline.items() if k}}},
                {"title": "Bookings", "kind": "stats", "items": {"Bookings": tot["bookings"],
                                                                 "Value": f"INR {tot['booking_value']:,.0f}"}},
                {"title": "Leaderboard (connected calls)", "kind": "table", "columns": ["#", "Telecaller", "Connected"],
                 "rows": [[r["rank"], r["name"], r["value"]] for r in lb[:10]]},
                {"title": "Attendance", "kind": "stats", "items": {"Working today": present, "On leave": on_leave,
                                                                   "Telecallers": len(team)}},
                {"title": "Red alerts", "kind": "list", "items": [a.message for a in red]}]

    elif rtype == "weekly_summary":
        w_from, w_to = d - timedelta(days=7), d - timedelta(days=1)
        a, b = range_bounds_utc(w_from, w_to, tenant.timezone)
        per, tot = await metrics.range_metrics(db, tenant, w_from, w_to, team, local_today(tenant.timezone)), None
        tot = metrics.totals(per)
        from app.services.dashboard import FUNNEL
        leads = (await db.execute(select(Lead).where(Lead.tenant_id == tenant.id, Lead.created_at >= a,
                                                     Lead.created_at < b))).scalars().all()
        open_value = (await db.execute(select(func.coalesce(func.sum(Lead.budget_max), 0)).where(
            Lead.tenant_id == tenant.id, Lead.archived.is_(False),
            Lead.status.in_(["Interested", "Site visit scheduled", "Site visit done", "Negotiation"])))).scalar()
        funnel = Counter(l.status for l in leads)
        ranked = sorted(per.items(), key=lambda kv: (kv[1]["bookings"], kv[1]["connected"]), reverse=True)
        coach = (await db.execute(select(ReportRun.payload).where(
            ReportRun.tenant_id == tenant.id, ReportRun.report_type == "coaching", ReportRun.period_date >= w_from)
        )).scalars().all()
        voice = (f"Here's your week, {user.name}: {tot['bookings']} bookings, {len(leads)} new leads and an open "
                 f"pipeline worth INR {float(open_value or 0):,.0f}.")
        sections = [
            {"title": "Week at a glance", "kind": "stats", "items": {
                "Bookings": tot["bookings"], "Booking value": f"INR {tot['booking_value']:,.0f}",
                "Pipeline value": f"INR {float(open_value or 0):,.0f}", "Calls made": tot["calls_made"],
                "Connect rate": f"{tot['connect_rate'] * 100:.0f}%"}},
            {"title": "Funnel (leads created this week)", "kind": "table", "columns": ["Stage", "Leads"],
             "rows": [[s, funnel.get(s, 0)] for s in FUNNEL]},
            {"title": "Sources", "kind": "table", "columns": ["Source", "Leads"],
             "rows": [[s or "Unknown", n] for s, n in Counter(l.source for l in leads).most_common()]},
            {"title": "Lost reasons", "kind": "table", "columns": ["Reason", "Leads"],
             "rows": [[r or "Unspecified", n] for r, n in Counter(l.lost_reason for l in leads
                                                                  if l.status == "Lost").most_common()]},
            {"title": "Top performers", "kind": "list", "items": [
                f"{names.get(uuid.UUID(u))}: {x['bookings']} bookings, {x['connected']} connected"
                for u, x in ranked[:3]]},
            {"title": "Needs support", "kind": "list", "items": [
                f"{names.get(uuid.UUID(u))}: {x['bookings']} bookings, {x['connected']} connected"
                for u, x in ranked[-3:][::-1]] if len(ranked) > 3 else []},
            {"title": "Coaching highlights", "kind": "list", "items": [
                f"{c.get('telecaller')}: {c.get('one_thing_to_try')}" for c in coach[:5]]}]

    first = (await db.execute(select(ReportRun.id).where(ReportRun.recipient_id == user.id).limit(1))).first() is None
    return {"type": rtype, "title": meta["title"], "date": d.isoformat(), "recipient": user.name,
            "voice": voice, "intro": DIALA_INTRO if first else None, "sections": sections,
            "link": (get_settings().DASHBOARD_BASE_URL + meta["link"]) if meta["link"].startswith("/") else meta["link"],
            "generated_at": utcnow().isoformat(), "from": "Diala, your team's AI"}


def or_due_today(start: Any, end: Any) -> Any:
    from sqlalchemy import or_
    return or_(Followup.status == FollowupStatus.overdue, Followup.due_at.between(start, end))


# ---------------------------------------------------------------- PDF
_env = Environment(autoescape=select_autoescape(["html"]))
TEMPLATE = _env.from_string("""<!doctype html><html><head><meta charset="utf-8"><style>
@page { size: A4; margin: 18mm 14mm; }
body { font-family: "Noto Sans", "Noto Sans Devanagari", sans-serif; font-size: 11pt; color: #1f2933; }
h1 { font-size: 18pt; margin: 0 0 4pt; color: #3d2c8d; } .sub { color: #6b7280; margin-bottom: 10pt; }
.voice { background: #f3f0ff; border-left: 4px solid #6d5dd3; padding: 8pt 10pt; margin: 8pt 0 12pt; }
h2 { font-size: 12.5pt; margin: 14pt 0 6pt; } table { border-collapse: collapse; width: 100%; }
td, th { border-bottom: 1px solid #e5e7eb; padding: 4pt 6pt; text-align: left; } th { background: #f9fafb; }
.stats td:first-child { color: #4b5563; width: 55%; } .foot { margin-top: 16pt; color: #9ca3af; font-size: 9pt; }
</style></head><body>
<h1>{{ r.title }}</h1><div class="sub">{{ tenant }} &middot; {{ r.date }} &middot; for {{ r.recipient }}</div>
{% if r.intro %}<p>{{ r.intro }}</p>{% endif %}<div class="voice">{{ r.voice }}</div>
{% for s in r.sections %}<h2>{{ s.title }}</h2>
{% if s.kind == 'stats' %}<table class="stats">{% for k, v in s['items'].items() %}<tr><td>{{ k }}</td><td>{{ v if v is not none else '-' }}</td></tr>{% endfor %}</table>
{% elif s.kind == 'table' %}<table><tr>{% for c in s.columns %}<th>{{ c }}</th>{% endfor %}</tr>
{% for row in s.rows %}<tr>{% for c in row %}<td>{{ c if c is not none else '-' }}</td>{% endfor %}</tr>{% endfor %}
{% if not s.rows %}<tr><td colspan="{{ s.columns|length }}">Nothing here today.</td></tr>{% endif %}</table>
{% else %}{% if s['items'] %}<ul>{% for i in s['items'] %}<li>{{ i }}</li>{% endfor %}</ul>{% else %}<p>Nothing here today.</p>{% endif %}{% endif %}
{% endfor %}<div class="foot">Diala, your team's AI &middot; open the dashboard: {{ r.link }}</div></body></html>""")


def render_html(report: dict[str, Any], tenant_name: str) -> str:
    return TEMPLATE.render(r=report, tenant=tenant_name)


def render_pdf(report: dict[str, Any], tenant_name: str) -> bytes:
    from weasyprint import HTML
    return HTML(string=render_html(report, tenant_name)).write_pdf()


async def store_pdf(tenant: Tenant, run: ReportRun) -> str:
    import asyncio
    pdf = await asyncio.to_thread(render_pdf, run.payload, tenant.name)
    key = f"t/{tenant.id}/reports/{run.report_type}/{run.period_date}/{run.recipient_id}.pdf"
    await s3_storage.put_bytes("exports", key, pdf, "application/pdf")
    return key


# ------------------------------------------------------------ generation
async def channels_for(db: AsyncSession, user: User, rtype: str) -> list[str]:
    pref = (await db.execute(select(ReportPreference).where(ReportPreference.user_id == user.id,
                                                            ReportPreference.report_type == rtype))).scalars().first()
    if pref is not None:
        return [c for c in (pref.channels or []) if c in ALLOWED_CHANNELS] if pref.enabled else []
    return list(REPORTS[rtype]["channels"])


async def skip_reason(db: AsyncSession, tenant: Tenant, user: User, d: date) -> str | None:
    if (await db.execute(select(Holiday.id).where(Holiday.tenant_id == tenant.id, Holiday.date == d))).first():
        return "holiday"
    if (await db.execute(select(Leave.id).where(Leave.tenant_id == tenant.id, Leave.user_id == user.id,
                                                Leave.date == d))).first():
        return "leave"
    return None


async def generate_for_user(db: AsyncSession, tenant: Tenant, user: User, rtype: str, d: date) -> int:
    if await skip_reason(db, tenant, user, d):
        return 0
    chans = await channels_for(db, user, rtype)
    if not chans:
        return 0
    payload = None
    created = 0
    for ch in chans:
        exists = (await db.execute(select(ReportRun.id).where(
            ReportRun.tenant_id == tenant.id, ReportRun.report_type == rtype, ReportRun.recipient_id == user.id,
            ReportRun.period_date == d, ReportRun.channel == ch))).first()
        if exists:
            continue
        if payload is None:
            payload = await build_report(db, tenant, user, rtype, d)
        res = await db.execute(insert(ReportRun).values(
            id=uuid.uuid4(), tenant_id=tenant.id, report_type=rtype, recipient_id=user.id, period_date=d, channel=ch,
            status="generated", payload=payload, sent_at=utcnow()).on_conflict_do_nothing().returning(ReportRun.id))
        rid = res.scalar()
        if rid is None:
            continue  # another replica won the race
        created += 1
        if ch == "pdf":
            run = await db.get(ReportRun, rid)
            run.pdf_s3_key = await store_pdf(tenant, run)  # type: ignore[arg-type]
        if ch == "dashboard_inbox":
            await inbox.push(db, tenant.id, user.id, "report", f"{payload['title']} for {d.isoformat()}",
                             {"report_run_id": str(rid), "report_type": rtype, "date": d.isoformat(),
                              "voice": payload["voice"]}, dedupe_key=f"report:{rtype}:{user.id}:{d}")
    return created


async def generate_for_tenant(tenant_id: uuid.UUID, rtype: str, d: date) -> int:
    async with tenant_session(tenant_id) as db:
        tenant = await db.get(Tenant, tenant_id)
        users = await _users(db, tenant, REPORTS[rtype]["roles"])  # type: ignore[arg-type]
    n = 0
    for u in users:
        async with tenant_session(tenant_id) as db:
            tenant = await db.get(Tenant, tenant_id)
            user = await db.get(User, u.id)
            n += await generate_for_user(db, tenant, user, rtype, d)  # type: ignore[arg-type]
    return n


def as_html_text(report: dict[str, Any]) -> str:
    return html.escape(report.get("voice") or "")
