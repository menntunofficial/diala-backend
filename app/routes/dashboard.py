"""Owner / manager dashboards. Every endpoint accepts the global filters:
``range`` (today|yesterday|this_week|this_month|last_7_days|last_30_days) or
``date_from``/``date_to`` (tenant timezone), ``team_id``, ``user_id``,
``project_id``, ``source``. Managers only ever see their own team."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Response

from app.deps import ORG, Ctx, tenant_roles
from app.schemas import dashboard as M
from app.services import dashboard as svc
from app.services.listing import RawFilters, global_filters, resolve_filters

router = APIRouter(prefix="/org/dashboard", tags=["dashboard"])
ORG_DEP = Depends(tenant_roles(*ORG))
TILE = {"key": "calls_made", "label": "Calls made", "value": 412, "previous": 380, "change": 32, "change_pct": 8.4,
        "colour": "green", "colour_reason": "412 of 400 calls (103%)"}


def ex(example: Any) -> dict:
    return {200: {"content": {"application/json": {"example": example}}}}


@router.get("/home", response_model=M.HomeOut, responses=ex({"tiles": [TILE], "red_alerts": [{"message": "Diala noticed Ravi never returned "
                                                                               "the missed call from Rahul."}],
                                    "calls_by_hour": [{"hour": 10, "today": 42, "avg_4w_same_weekday": 37.5}],
                                    "telecaller_status": [{"name": "Ravi", "status": "Active", "colour": "green",
                                                           "calls_made": 38, "target": 100}],
                                    "leaderboard": {"metric": "connected", "top": [], "bottom": []}}),
            summary="KPI tiles vs yesterday, red alerts, calls by hour, telecaller status now, leaderboard")
async def home(f: RawFilters = Depends(global_filters), leaderboard_metric: str | None = None,
               ctx: Ctx = ORG_DEP) -> Response:
    """Cached for 20 s per tenant + visible scope + filters (single-flight), so
    a room full of owners refreshing at 09:30 computes it once."""
    import hashlib
    import json
    from app.redis_client import cached_bytes, key
    flt = resolve_filters(f, ctx.tz)
    scope = "all" if ctx.role.value == "client_admin" or ctx.support_mode else str(ctx.user_id)
    h = hashlib.sha1(json.dumps([flt.as_dict(), leaderboard_metric], sort_keys=True).encode()).hexdigest()[:16]
    await ctx.db.commit()  # give the connection back while waiting on the cache

    async def build() -> dict:
        # validated once against the response model, then cached as bytes
        return M.HomeOut.model_validate(await svc.home(ctx, flt, leaderboard_metric)).model_dump(mode="json")
    raw = await cached_bytes(key("dash_home", ctx.tenant_id, scope, h), 20, build)
    return Response(content=raw, media_type="application/json")


@router.get("/telecallers", response_model=M.TelecallersOut, summary="Telecaller tiles, comparison, daily trend, full metric table with cell colours")
async def telecallers(f: RawFilters = Depends(global_filters), ctx: Ctx = ORG_DEP) -> dict:
    return await svc.telecallers(ctx, resolve_filters(f, ctx.tz))


@router.get("/calls", response_model=M.CallsOut, summary="Call tiles and outcome split per day (call log table: GET /org/calls)")
async def calls(f: RawFilters = Depends(global_filters), ctx: Ctx = ORG_DEP) -> dict:
    return await svc.calls_overview(ctx, resolve_filters(f, ctx.tz))


@router.get("/leads", response_model=M.LeadsOut, summary="Lead tiles, funnel, sources, lost reasons, ageing (table: GET /org/leads)")
async def leads(f: RawFilters = Depends(global_filters), ctx: Ctx = ORG_DEP) -> dict:
    return await svc.leads_overview(ctx, resolve_filters(f, ctx.tz, default_range="this_month"))


@router.get("/followups", response_model=M.FollowupsOut, summary="Follow-up tiles, calendar feed, discipline per telecaller")
async def followups(f: RawFilters = Depends(global_filters), ctx: Ctx = ORG_DEP) -> dict:
    return await svc.followups_overview(ctx, resolve_filters(f, ctx.tz, default_range="this_week"))


@router.get("/ai-insights", response_model=M.AIInsightsOut, summary="Listen list, hot-lead flags, top objections, coaching cards, script score trend")
async def ai_insights(f: RawFilters = Depends(global_filters), ctx: Ctx = ORG_DEP) -> dict:
    from app.deps import require_pro
    from app.services.coaching import ai_insights as build
    require_pro(ctx)
    return await build(ctx, resolve_filters(f, ctx.tz, default_range="last_7_days"))


@router.get("/wins", response_model=M.WinsOut, summary="Bookings by telecaller and month, leaderboards, badges, commission")
async def wins(f: RawFilters = Depends(global_filters),
               metric: str = Query("bookings", pattern="^(bookings|booking_value|site_visits|connected|talk_time|"
                                                       "followups_on_time|fastest_return|calls_made)$"),
               period: str = Query("month", pattern="^(today|week|month)$"), team_vs_team: bool = False,
               ctx: Ctx = ORG_DEP) -> dict:
    return await svc.wins(ctx, resolve_filters(f, ctx.tz, default_range="this_month"), metric, period, team_vs_team)


@router.get("/attendance", response_model=M.AttendanceOut, summary="Per day per telecaller: check-in, first/last call, check-out, active, idle, leave")
async def attendance(f: RawFilters = Depends(global_filters), ctx: Ctx = ORG_DEP) -> dict:
    return await svc.attendance(ctx, resolve_filters(f, ctx.tz, default_range="this_week"))


@router.get("/shared-customers", response_model=M.SharedOut, summary="Customers touched by more than one telecaller")
async def shared(f: RawFilters = Depends(global_filters),
                 decision: str | None = Query(None, pattern="^(pending|keep|handover|co_own)$"),
                 ctx: Ctx = ORG_DEP) -> dict:
    return await svc.shared_customers(ctx, resolve_filters(f, ctx.tz, default_range="last_30_days"), decision)
