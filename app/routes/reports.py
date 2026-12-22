"""Reports inbox for owners and managers: list, view (HTML), PDF download,
preview, preferences."""
from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.deps import ORG, Ctx, tenant_roles
from app.enums import Role
from app.errors import ApiError
from app.models_ops import ReportPreference, ReportRun
from app.services import reports as svc
from app.services.listing import PageParams, iso, page_params, paginate
from app.utils.presign import download_url
from app.utils.time import local_today

router = APIRouter(prefix="/org/reports", tags=["reports"])
ORG_DEP = Depends(tenant_roles(*ORG))
TYPES = "^(morning_brief_manager|morning_brief_owner|evening_report_manager|evening_report_owner|weekly_summary|" \
        "morning_plan|evening_summary|listen_list)$"


def run_out(r: ReportRun) -> dict[str, Any]:
    return {"id": str(r.id), "report_type": r.report_type, "title": (r.payload or {}).get("title"),
            "voice": (r.payload or {}).get("voice"), "period_date": iso(r.period_date), "channel": r.channel,
            "recipient_id": str(r.recipient_id), "status": r.status, "has_pdf": bool(r.pdf_s3_key),
            "sent_at": iso(r.sent_at), "read_at": iso(r.read_at)}


async def _run(ctx: Ctx, run_id: uuid.UUID) -> ReportRun:
    r = await ctx.db.get(ReportRun, run_id)
    if r is None or r.tenant_id != ctx.tenant_id or (r.recipient_id != ctx.user_id and ctx.role != Role.client_admin):
        raise ApiError(404, "not_found", "Report not found")
    return r


@router.get("", summary="Report runs in my report inbox")
async def list_runs(p: PageParams = Depends(page_params), report_type: str | None = Query(None, pattern=TYPES),
                    date_from: date | None = None, date_to: date | None = None, ctx: Ctx = ORG_DEP) -> dict:
    stmt = select(ReportRun).where(ReportRun.tenant_id == ctx.tenant_id, ReportRun.recipient_id == ctx.user_id)
    if report_type:
        stmt = stmt.where(ReportRun.report_type == report_type)
    if date_from:
        stmt = stmt.where(ReportRun.period_date >= date_from)
    if date_to:
        stmt = stmt.where(ReportRun.period_date <= date_to)
    return await paginate(ctx.db, stmt, p, {"period_date": ReportRun.period_date, "sent_at": ReportRun.sent_at,
                                            "id": ReportRun.id}, "-period_date", run_out)


@router.get("/preview", summary="Preview a report for a date without saving it")
async def preview(report_type: str = Query(pattern=TYPES), on: date | None = None, as_html: bool = False,
                  ctx: Ctx = ORG_DEP) -> Any:
    if report_type not in svc.REPORTS:
        raise ApiError(400, "invalid_type", "This report has no preview")
    payload = await svc.build_report(ctx.db, ctx.tenant, ctx.user, report_type, on or local_today(ctx.tz))
    if as_html:
        return HTMLResponse(svc.render_html(payload, ctx.tenant.name))
    return payload


class PreferenceIn(BaseModel):
    report_type: str = Field(pattern=TYPES)
    channels: list[str] = ["dashboard_inbox"]
    enabled: bool = True


@router.get("/preferences")
async def get_prefs(ctx: Ctx = ORG_DEP) -> list[dict]:
    prefs = {p.report_type: p for p in (await ctx.db.execute(select(ReportPreference).where(
        ReportPreference.user_id == ctx.user_id))).scalars()}
    out = []
    for t, meta in svc.REPORTS.items():
        if ctx.role not in meta["roles"]:
            continue
        p = prefs.get(t)
        out.append({"report_type": t, "title": meta["title"], "channels": p.channels if p else meta["channels"],
                    "enabled": p.enabled if p else True})
    return out


@router.put("/preferences", summary="Set channels for a report (dashboard_inbox, pdf)")
async def set_pref(body: PreferenceIn, ctx: Ctx = ORG_DEP) -> dict:
    bad = set(body.channels) - {"dashboard_inbox", "pdf"}
    if bad:
        raise ApiError(400, "invalid_channel", f"Channels available here: dashboard_inbox, pdf (got {sorted(bad)})")
    await ctx.db.execute(insert(ReportPreference).values(
        id=uuid.uuid4(), tenant_id=ctx.tenant_id, user_id=ctx.user_id, report_type=body.report_type,
        channels=body.channels, enabled=body.enabled).on_conflict_do_update(
        index_elements=["user_id", "report_type"], set_={"channels": body.channels, "enabled": body.enabled}))
    return body.model_dump()


@router.get("/{run_id}", summary="Report content (JSON)")
async def get_run(run_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    r = await _run(ctx, run_id)
    if r.recipient_id == ctx.user_id and r.read_at is None:
        from app.utils.time import utcnow
        r.read_at = utcnow()
    return {**run_out(r), "payload": r.payload}


@router.get("/{run_id}/html", response_class=HTMLResponse, summary="Report rendered as HTML for the inbox view",
            responses={200: {"content": {"text/html": {"example": "<!doctype html><html>...<h1>Diala's Evening "
                                                                  "Report</h1><div class=\"voice\">Good evening Asha. "
                                                                  "Today: 412 calls...</div>...</html>"}}}})
async def get_html(run_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> HTMLResponse:
    r = await _run(ctx, run_id)
    return HTMLResponse(svc.render_html(r.payload, ctx.tenant.name))


@router.get("/{run_id}/pdf", summary="Pre-signed link to the PDF (rendered on first request if needed)")
async def get_pdf(run_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    r = await _run(ctx, run_id)
    if not r.pdf_s3_key:
        r.pdf_s3_key = await svc.store_pdf(ctx.tenant, r)
    return download_url("exports", r.pdf_s3_key, f"diala-{r.report_type}-{r.period_date}.pdf")
