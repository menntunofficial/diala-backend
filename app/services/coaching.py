"""Diala AI insights: daily listen list (per manager, 08:30), weekly coaching
cards (per telecaller, Monday 07:00), weekly top objections, and the
dashboard AI-insights view."""
from __future__ import annotations

import json
import logging
import uuid
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.database import tenant_session
from app.enums import AIStatus, FollowupStatus, Plan, Role, UserStatus
from app.models_calls import Call, CallAIResult
from app.models_leads import Lead
from app.models_ops import ReportRun
from app.models_tenancy import Tenant, User
from app.models_work import Followup
from app.services import inbox
from app.services.listing import Filters, iso
from app.services.scope import team_member_ids
from app.utils.time import day_bounds_utc, range_bounds_utc, utcnow

log = logging.getLogger("diala.coaching")
LISTEN_SIZE = 5


def _call_brief(c: Call, names: dict, lead: Lead | None, why: str) -> dict[str, Any]:
    return {"call_id": str(c.id), "why": why, "telecaller": names.get(c.user_id), "user_id": str(c.user_id),
            "customer": lead.name if lead else None, "lead_id": iso(c.lead_id), "started_at": iso(c.started_at),
            "duration_seconds": c.duration_seconds, "sentiment": c.sentiment, "script_score": c.script_score,
            "summary": (c.summary or {}).get("summary") if c.summary else None,
            "recording_url_endpoint": f"/api/v1/org/calls/{c.id}/recording-url"}


async def listen_list(db: Any, tenant: Tenant, user_ids: list[uuid.UUID], d: date) -> list[dict[str, Any]]:
    """5 calls: lost hot leads, negative sentiment, longest, lowest script score,
    hot leads not followed up. One pick per category in priority order, then
    filled from the remaining categories; no call twice."""
    start, end = day_bounds_utc(d - timedelta(days=1), tenant.timezone)
    end = max(end, day_bounds_utc(d, tenant.timezone)[0])
    rows = (await db.execute(select(Call, Lead).outerjoin(Lead, Lead.id == Call.lead_id).where(
        Call.tenant_id == tenant.id, Call.user_id.in_(user_ids) if user_ids else False,
        Call.started_at >= start - timedelta(days=0), Call.started_at < end + timedelta(hours=12),
        Call.duration_seconds > 0))).all()
    names = dict((await db.execute(select(User.id, User.name).where(User.tenant_id == tenant.id))).all())
    now = utcnow()
    open_fu = set((await db.execute(select(Followup.lead_id).where(
        Followup.tenant_id == tenant.id, Followup.status.in_([FollowupStatus.due, FollowupStatus.done_on_time,
                                                              FollowupStatus.done_late]),
        Followup.created_at >= start))).scalars())
    cats: dict[str, list[tuple[Call, Lead | None]]] = {
        "Hot lead lost": sorted([(c, l) for c, l in rows if c.hot_lead and l is not None and l.status in ("Lost", "Junk")],
                                key=lambda x: -x[0].duration_seconds),
        "Negative sentiment": sorted([(c, l) for c, l in rows if c.sentiment == "negative"],
                                     key=lambda x: -x[0].duration_seconds),
        "Longest call": sorted(rows, key=lambda x: -x[0].duration_seconds),
        "Lowest script score": sorted([(c, l) for c, l in rows if c.script_score is not None],
                                      key=lambda x: x[0].script_score),
        "Hot lead not followed up": sorted([(c, l) for c, l in rows if c.hot_lead and l is not None
                                            and l.id not in open_fu and (l.next_followup_at is None
                                                                         or l.next_followup_at < now)],
                                           key=lambda x: x[0].started_at),
    }
    picked: list[dict[str, Any]] = []
    used: set[uuid.UUID] = set()
    progress = True
    while len(picked) < LISTEN_SIZE and progress:
        progress = False
        for why, items in cats.items():  # one per category per round, in priority order
            if len(picked) >= LISTEN_SIZE:
                break
            nxt = next(((c, l) for c, l in items if c.id not in used), None)
            if nxt is not None:
                picked.append(_call_brief(nxt[0], names, nxt[1], why))
                used.add(nxt[0].id)
                progress = True
    return picked[:LISTEN_SIZE]


async def build_listen_lists(tenant_id: uuid.UUID, d: date) -> int:
    async with tenant_session(tenant_id) as db:
        tenant = await db.get(Tenant, tenant_id)
        managers = (await db.execute(select(User).where(User.tenant_id == tenant_id, User.role.in_(
            [Role.manager, Role.client_admin]), User.status == UserStatus.active))).scalars().all()
        n = 0
        for m in managers:
            team = await team_member_ids(db, tenant_id, m.id) if m.role == Role.manager else list(
                (await db.execute(select(User.id).where(User.tenant_id == tenant_id,
                                                        User.role == Role.telecaller))).scalars())
            items = await listen_list(db, tenant, [u for u in team if u != m.id], d)  # type: ignore[arg-type]
            payload = {"title": "Today's listen list", "voice": f"Diala picked {len(items)} calls worth a listen today.",
                       "items": items}
            res = await db.execute(insert(ReportRun).values(
                id=uuid.uuid4(), tenant_id=tenant_id, report_type="listen_list", recipient_id=m.id, period_date=d,
                channel="dashboard_inbox", status="generated", payload=payload, sent_at=utcnow())
                .on_conflict_do_nothing().returning(ReportRun.id))
            if res.scalar() is not None:
                await inbox.push(db, tenant_id, m.id, "listen_list", payload["voice"], {"date": d.isoformat()},
                                 dedupe_key=f"listen:{m.id}:{d}")
                n += 1
        return n


# --------------------------------------------------------------- coaching
class ObjectionTip(BaseModel):
    objection: str
    suggested_handling: str


class CoachingCard(BaseModel):
    what_worked: list[str]
    where_customers_dropped: list[str]
    top_objections: list[ObjectionTip]
    one_thing_to_try: str


COACH_INSTRUCTION = """You are Diala, a friendly sales coach for Indian real-estate telecallers. From the call \
summaries and statistics given, write a short weekly coaching card in {language}: what worked in won calls, where \
customers dropped, the top objections with a practical suggested way to handle each, and one thing to try next \
week. Be specific, kind and brief. Never invent facts beyond the data. Return JSON only."""


async def _stats_card(calls: list[tuple[Call, Lead | None]]) -> dict[str, Any]:
    obj = Counter(o.strip().lower() for c, _ in calls for o in (c.objections or []) if o)
    checks = Counter()
    n = 0
    for c, _ in calls:
        cl = (c.summary or {}).get("script_checklist") or {}
        if cl:
            n += 1
            for k, v in cl.items():
                if not v:
                    checks[k] += 1
    worked = [f"{sum(1 for c, l in calls if l and l.status == 'Booked')} calls led to bookings"]
    dropped = [f"'{k.replace('_', ' ')}' was missed in {v} of {n} analysed calls" for k, v in checks.most_common(3)]
    return {"what_worked": worked, "where_customers_dropped": dropped,
            "top_objections": [{"objection": o, "suggested_handling": "Acknowledge, ask what matters most, and offer "
                                                                      "a site visit to see the value"}
                               for o, _ in obj.most_common(3)],
            "one_thing_to_try": "Ask for a site visit in every connected call longer than two minutes.",
            "source": "stats"}


async def weekly_coaching(tenant_id: uuid.UUID, d: date) -> int:
    async with tenant_session(tenant_id) as db:
        tenant = await db.get(Tenant, tenant_id)
        start, end = range_bounds_utc(d - timedelta(days=7), d - timedelta(days=1), tenant.timezone)  # type: ignore
        users = (await db.execute(select(User).where(User.tenant_id == tenant_id, User.role == Role.telecaller,
                                                     User.status == UserStatus.active))).scalars().all()
        use_ai = tenant.plan == Plan.pro and get_settings().ai_enabled  # type: ignore[union-attr]
        from app.services.ai_config import get_config
        cfg = await get_config("coaching") if use_ai else None
        n = 0
        for u in users:
            calls = (await db.execute(select(Call, Lead).outerjoin(Lead, Lead.id == Call.lead_id).where(
                Call.user_id == u.id, Call.started_at >= start, Call.started_at < end,
                Call.ai_status == AIStatus.done))).all()
            if not calls:
                continue
            card: dict[str, Any] | None = None
            if cfg and cfg["enabled"]:
                won = [c for c, l in calls if l and l.status == "Booked"]
                lost = [c for c, l in calls if l and l.status in ("Lost", "Junk")]
                data = {"calls_analysed": len(calls), "avg_script_score": round(sum(c.script_score or 0 for c, _ in calls)
                                                                                / len(calls), 1),
                        "won_call_summaries": [(c.summary or {}).get("summary") for c in won[:10]],
                        "lost_call_summaries": [(c.summary or {}).get("summary") for c in lost[:10]],
                        "objections": Counter(o for c, _ in calls for o in (c.objections or [])).most_common(10),
                        "checklist_misses": Counter(k for c, _ in calls for k, v in (
                            (c.summary or {}).get("script_checklist") or {}).items() if not v).most_common()}
                from app.integrations import gemini_client
                from app.services.ai_pipeline import LANG_NAMES
                lang = LANG_NAMES.get(tenant.summary_language.value, "English")  # type: ignore[union-attr]
                for _ in range(2):
                    try:
                        res = await gemini_client.generate_json(
                            cfg, instruction=COACH_INSTRUCTION.format(language=lang),
                            prompt=json.dumps(data, ensure_ascii=False, default=str), schema=CoachingCard)
                        card = {**CoachingCard.model_validate_json(res.text).model_dump(), "source": "Diala AI"}
                        break
                    except (ValidationError, ValueError):
                        continue
                    except Exception:  # noqa: BLE001
                        log.exception("coaching generation failed")
                        break
            if card is None:
                card = await _stats_card(calls)
            payload = {"title": "Diala's weekly coaching", "week_ending": (d - timedelta(days=1)).isoformat(),
                       "telecaller": u.name, "user_id": str(u.id), **card}
            res = await db.execute(insert(ReportRun).values(
                id=uuid.uuid4(), tenant_id=tenant_id, report_type="coaching", recipient_id=u.id, period_date=d,
                channel="app", status="generated", payload=payload, sent_at=utcnow())
                .on_conflict_do_nothing().returning(ReportRun.id))
            if res.scalar() is not None:
                await inbox.push(db, tenant_id, u.id, "coaching", "Diala has your coaching card for this week",
                                 {"date": d.isoformat()}, dedupe_key=f"coach:{u.id}:{d}")
                n += 1
        return n


async def top_objections(db: Any, tenant_id: uuid.UUID, user_ids: list[uuid.UUID], start: Any, end: Any,
                         limit: int = 10) -> list[dict[str, Any]]:
    rows = (await db.execute(select(Call.objections).where(
        Call.tenant_id == tenant_id, Call.user_id.in_(user_ids) if user_ids else False, Call.started_at >= start,
        Call.started_at < end, Call.ai_status == AIStatus.done))).scalars().all()
    c = Counter(o.strip().lower() for objs in rows for o in (objs or []) if o and o.strip())
    return [{"objection": o, "count": n} for o, n in c.most_common(limit)]


async def ai_insights(ctx: Any, f: Filters) -> dict[str, Any]:
    from app.services.dashboard import scope_users
    users = await scope_users(ctx, f)
    db = ctx.db
    today = f.d_to
    run = (await db.execute(select(ReportRun).where(ReportRun.recipient_id == ctx.user_id,
                                                    ReportRun.report_type == "listen_list",
                                                    ReportRun.period_date == today))).scalars().first()
    listen = run.payload["items"] if run else await listen_list(db, ctx.tenant, users, today)
    names = dict((await db.execute(select(User.id, User.name).where(User.tenant_id == ctx.tenant_id))).all())
    hot = (await db.execute(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.hot_flag.is_(True),
                                               Lead.owner_id.in_(users) if users else False,
                                               Lead.status.notin_(["Booked", "Lost", "Junk"]))
                            .order_by(Lead.last_contact_at.desc().nulls_last()).limit(50))).scalars().all()
    week_start, _ = range_bounds_utc(today - timedelta(days=6), today, ctx.tz)
    _, end = range_bounds_utc(today, today, ctx.tz)
    objections = await top_objections(db, ctx.tenant_id, users, week_start, end)
    cards = (await db.execute(select(ReportRun).where(ReportRun.tenant_id == ctx.tenant_id,
                                                      ReportRun.report_type == "coaching",
                                                      ReportRun.recipient_id.in_(users) if users else False,
                                                      ReportRun.period_date >= today - timedelta(days=7))
                              .order_by(ReportRun.period_date.desc()))).scalars().all()
    z_day = func.date(func.timezone(ctx.tz, Call.started_at))
    trend = (await db.execute(select(z_day, func.avg(Call.script_score), func.count()).where(
        Call.tenant_id == ctx.tenant_id, Call.user_id.in_(users) if users else False, Call.started_at >= f.start,
        Call.started_at < f.end, Call.script_score.is_not(None)).group_by(z_day).order_by(z_day))).all()
    return {"filters": f.as_dict(), "listen_list": listen,
            "hot_leads": [{"lead_id": str(l.id), "name": l.name, "phone": l.phone, "owner": names.get(l.owner_id),
                           "status": l.status, "colour": "purple", "colour_reason": "Diala AI hot-lead flag",
                           "last_contact_at": iso(l.last_contact_at)} for l in hot],
            "top_objections": objections, "coaching_cards": [c.payload for c in cards],
            "script_score_trend": [{"date": d.isoformat(), "avg_score": round(float(a), 1), "calls": n}
                                   for d, a, n in trend]}


_ = CallAIResult
