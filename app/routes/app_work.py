"""Telecaller app: leads, after-call sheet, AI pre-fill, follow-ups & calendar,
site visits, bookings (My Closes), attendance."""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy import or_, select

from app.enums import AIStatus, CreatedVia, FollowupStatus
from app.errors import ApiError
from app.models_calls import Call
from app.models_leads import Lead, Note, Tag
from app.models_work import Booking, Followup, SiteVisit
from app.routes.app_android import APP, TRACK
from app.deps import Ctx
from app.schemas.app import (AttendanceIn, BookingIn, CheckinIn, FollowupCreateIn, OutcomeIn, RescheduleIn,
                             SiteVisitIn, VisitOutcomeIn)
from app.schemas.leads import LeadCreateIn, LeadUpdateIn, NoteIn
from app.services import leads as lead_svc
from app.services import work
from app.services.listing import PageParams, iso, page_params, paginate
from app.services.reference_data import CALL_RESULT_TAGS
from app.utils.presign import upload_url
from app.utils.time import day_bounds_utc, local_today, range_bounds_utc, utcnow

router = APIRouter(prefix="/app", tags=["android"])


def ex(example: Any) -> dict:
    return {200: {"content": {"application/json": {"example": example}}}}


async def _my_lead(ctx: Ctx, lead_id: uuid.UUID) -> Lead:
    return await lead_svc.get_visible(ctx, lead_id)


# -------------------------------------------------------------------- leads
@router.get("/leads", summary="My leads with filters")
async def my_leads(p: PageParams = Depends(page_params), status: str | None = None, temperature: str | None = None,
                   project_id: uuid.UUID | None = None, source: str | None = None,
                   last_contact_from: date | None = None, last_contact_to: date | None = None,
                   untouched_days: int | None = Query(None, ge=1, le=365), q: str | None = Query(None, max_length=100),
                   ctx: Ctx = APP) -> dict:
    stmt = await lead_svc.scope_leads(ctx, select(Lead).where(Lead.archived.is_(False)))
    if status:
        stmt = stmt.where(Lead.status == status)
    if temperature:
        stmt = stmt.where(Lead.temperature == temperature.lower())
    if project_id:
        stmt = stmt.where(Lead.project_id == project_id)
    if source:
        stmt = stmt.where(Lead.source == source)
    if last_contact_from or last_contact_to:
        a, b = range_bounds_utc(last_contact_from or date(2000, 1, 1), last_contact_to or local_today(ctx.tz), ctx.tz)
        stmt = stmt.where(Lead.last_contact_at >= a, Lead.last_contact_at < b)
    if untouched_days:
        stmt = stmt.where(lead_svc.untouched_filter(untouched_days))
    if q:
        digits = "".join(c for c in q if c.isdigit())
        stmt = stmt.where(or_(Lead.name.ilike(f"%{q}%"), *( [Lead.phone.like(f"%{digits}%")] if digits else [])))
    return await paginate(ctx.db, stmt, p, {"next_followup_at": Lead.next_followup_at, "created_at": Lead.created_at,
                                            "last_contact_at": Lead.last_contact_at, "name": Lead.name, "id": Lead.id},
                          "next_followup_at", lambda x: lead_svc.lead_out(x))


@router.post("/leads", status_code=201, summary="Create a lead (owned by me; existing numbers merge)")
async def create_lead(body: LeadCreateIn, ctx: Ctx = APP) -> dict:
    data = body.model_dump(exclude_none=True, exclude={"owner_id", "assignment_rule"})
    lead, created = await lead_svc.upsert_lead(ctx.db, ctx.tenant, data, created_via=CreatedVia.manual,
                                               actor_id=ctx.user_id, owner_id=ctx.user_id)
    if not created:
        from app.services.shared import touch
        from app.enums import Channel
        await touch(ctx.db, lead, ctx.user_id, Channel.sim, utcnow())
    return {**lead_svc.lead_out(lead, full=True), "merged_into_existing": not created}


@router.get("/leads/{lead_id}", summary="Lead detail with timeline")
async def lead_detail(lead_id: uuid.UUID, ctx: Ctx = APP) -> dict:
    return await lead_svc.timeline(ctx, await _my_lead(ctx, lead_id))


@router.patch("/leads/{lead_id}", summary="Update status / temperature / fields (lost reason validated)")
async def update_lead(lead_id: uuid.UUID, body: LeadUpdateIn, ctx: Ctx = APP) -> dict:
    lead = await _my_lead(ctx, lead_id)
    await lead_svc.update_lead(ctx.db, ctx, lead, body.model_dump(exclude_unset=True))
    return lead_svc.lead_out(lead, full=True)


@router.post("/notes", status_code=201, summary="Add a note to one of my leads or calls (optional @mentions)")
async def app_note(body: NoteIn, ctx: Ctx = APP) -> dict:
    from app.routes.org_misc import create_note
    return await create_note(body, ctx)


# ------------------------------------------------------ after-call sheet
def _suggestion(call: Call) -> dict | None:
    if call.ai_status != AIStatus.done or not call.ai_suggestion:
        return None
    return call.ai_suggestion


async def _my_call(ctx: Ctx, call_id: uuid.UUID) -> Call:
    call = await ctx.db.get(Call, call_id)
    if call is None or call.user_id != ctx.user_id:
        raise ApiError(404, "not_found", "Call not found")
    return call


@router.get("/calls/{call_id}/recording-url", responses=ex({"url": "https://...presigned...", "expires_in": 900}),
            summary="Pre-signed GET URL for one of my own call recordings (15 min, read-only, audited)")
async def my_recording_url(call_id: uuid.UUID, ctx: Ctx = APP) -> dict:
    from app.enums import RecordingStatus
    from app.services import audit as A
    from app.utils.presign import download_url
    call = await _my_call(ctx, call_id)
    if call.recording_status != RecordingStatus.uploaded or not call.recording_s3_key:
        raise ApiError(404, "no_recording", "No recording for this call")
    await A.audit_ctx(ctx, A.RECORDING_PLAYED, target_type="call", target_id=call.id)
    return download_url("recordings", call.recording_s3_key)


@router.post("/calls/{call_id}/outcome", responses=ex({"call_id": "c0a8...", "result_tag": "Connected",
                                                        "lead": {"status": "Interested", "temperature": "hot"},
                                                        "followup": {"due_at": "2026-12-18T06:30:00Z"},
                                                        "ai_suggestion": None, "ai_status": "processing"}),
             summary="After-call sheet: result tag, status, temperature, next follow-up, note")
async def call_outcome(call_id: uuid.UUID, body: OutcomeIn, ctx: Ctx = TRACK) -> dict:
    call = await _my_call(ctx, call_id)
    if call.lead_id is None:
        raise ApiError(409, "no_lead", "This call has no lead")
    lead = await ctx.db.get(Lead, call.lead_id)
    if body.result_tag:
        custom = set((await ctx.db.execute(select(Tag.name).where(Tag.tenant_id == ctx.tenant_id,
                                                                  Tag.category == "call_result"))).scalars())
        if body.result_tag not in CALL_RESULT_TAGS | custom:
            raise ApiError(400, "invalid_result_tag", "Unknown call result")
        if call.duration_seconds == 0 and body.result_tag == "Connected":
            raise ApiError(400, "invalid_result_tag", "An unanswered call cannot be marked Connected")
        call.result_tag = body.result_tag
    upd: dict[str, Any] = {k: v for k, v in {"status": body.status, "temperature": body.temperature,
                                             "lost_reason": body.lost_reason}.items() if v is not None}
    allowed_fields = {"budget_min", "budget_max", "bhk", "location_pref", "purpose", "name", "email"}
    if body.fields:
        bad = set(body.fields) - allowed_fields
        if bad:
            raise ApiError(400, "invalid_fields", f"Cannot set {sorted(bad)} here")
        upd.update(body.fields)
    if upd:
        await lead_svc.update_lead(ctx.db, ctx, lead, upd)  # type: ignore[arg-type]
    fu_out = None
    if body.next_followup_at:
        open_fus = (await ctx.db.execute(select(Followup).where(
            Followup.lead_id == lead.id, Followup.user_id == ctx.user_id,  # type: ignore[union-attr]
            Followup.status.in_([FollowupStatus.due, FollowupStatus.overdue]),
            Followup.due_at <= utcnow() + timedelta(hours=12)))).scalars().all()
        for f in open_fus:
            await work.complete_followup(ctx.db, ctx.tenant, f, ctx.user_id, call.started_at
                                         + timedelta(seconds=call.duration_seconds))
        nf = await work.create_followup(ctx.db, ctx.tenant, lead, ctx.user_id, body.followup_type,  # type: ignore
                                        body.next_followup_at, body.note, ctx.user_id, source_call_id=call.id)
        fu_out = work.followup_out(nf, ctx.tz, lead)
    if body.note:
        ctx.db.add(Note(id=uuid.uuid4(), tenant_id=ctx.tenant_id, lead_id=lead.id, call_id=call.id,  # type: ignore
                        author_id=ctx.user_id, body=body.note, mentions=[]))
        call.outcome_note = body.note
    call.outcome_submitted_at = utcnow()
    return {"call_id": str(call.id), "result_tag": call.result_tag, "lead": lead_svc.lead_out(lead),  # type: ignore
            "followup": fu_out, "ai_suggestion": _suggestion(call), "ai_status": call.ai_status.value}


@router.get("/calls/{call_id}/ai-suggestion", responses={
    200: {"content": {"application/json": {"example": {"available": True, "suggestion": {
        "summary": "Customer wants 2BHK in Wakad under 75L; site visit Saturday.", "suggested_result_tag": "Connected",
        "status": "Site visit scheduled", "temperature": "hot", "next_followup_at": "2026-12-20T05:30:00Z",
        "field_suggestions": {"budget_max": 7500000, "bhk": "2", "location_pref": "Wakad"}}}}}},
    202: {"content": {"application/json": {"example": {"available": False, "status": "processing",
                                                       "retry_after_seconds": 5}}}}},
    summary="Diala AI pre-fill for the after-call sheet (poll every 5 s, up to 2 min)")
async def ai_suggestion(call_id: uuid.UUID, ctx: Ctx = APP) -> Any:
    from app.deps import require_pro
    require_pro(ctx)
    call = await _my_call(ctx, call_id)
    if call.ai_status in (AIStatus.queued, AIStatus.processing) or (
            call.ai_status == AIStatus.not_eligible and call.recording_status.value == "pending"
            and call.duration_seconds >= 45):
        return JSONResponse(status_code=202, content={"available": False, "status": call.ai_status.value,
                                                      "retry_after_seconds": 5})
    s = _suggestion(call)
    if s is None:
        return {"available": False, "status": call.ai_status.value,
                "reason": {"skipped_cap": "Monthly Diala AI limit reached", "skipped_plan": "Diala AI is on the Pro plan",
                           "skipped_no_key": "Diala AI is not switched on yet", "failed": "Diala AI could not read "
                                                                                       "this call",
                           "not_eligible": "Only calls of 45 seconds or more with a recording are analysed"
                           }.get(call.ai_status.value)}
    return {"available": True, "suggestion": s}


# ------------------------------------------------------ follow-ups & calendar
async def _names_leads(ctx: Ctx, ids: set[uuid.UUID]) -> dict[uuid.UUID, Lead]:
    if not ids:
        return {}
    return {l.id: l for l in (await ctx.db.execute(select(Lead).where(Lead.id.in_(ids)))).scalars()}


@router.get("/followups", summary="My follow-ups (day / week / month)")
async def my_followups(view: str = Query("day", pattern="^(day|week|month)$"), on: date | None = None,
                       status: FollowupStatus | None = None, ctx: Ctx = APP) -> dict:
    d = on or local_today(ctx.tz)
    start = d if view == "day" else (d - timedelta(days=d.weekday()) if view == "week" else d.replace(day=1))
    end = start if view == "day" else (start + timedelta(days=6) if view == "week" else
                                       (start.replace(month=start.month % 12 + 1, year=start.year + start.month // 12)
                                        - timedelta(days=1)))
    a, b = range_bounds_utc(start, end, ctx.tz)
    stmt = select(Followup).where(Followup.tenant_id == ctx.tenant_id, Followup.user_id == ctx.user_id)
    if status:
        stmt = stmt.where(Followup.status == status)
    else:
        stmt = stmt.where(or_(Followup.due_at.between(a, b), Followup.status == FollowupStatus.overdue))
    rows = (await ctx.db.execute(stmt.order_by(Followup.due_at))).scalars().all()
    leads = await _names_leads(ctx, {f.lead_id for f in rows})
    return {"view": view, "from": start.isoformat(), "to": end.isoformat(),
            "items": [work.followup_out(f, ctx.tz, leads.get(f.lead_id)) for f in rows]}


@router.get("/calendar", summary="Calendar: follow-ups and site visits, coloured by status")
async def calendar(view: str = Query("week", pattern="^(day|week|month)$"), on: date | None = None,
                   ctx: Ctx = APP) -> dict:
    fus = await my_followups(view=view, on=on, status=None, ctx=ctx)
    a, b = range_bounds_utc(date.fromisoformat(fus["from"]), date.fromisoformat(fus["to"]), ctx.tz)
    visits = (await ctx.db.execute(select(SiteVisit).where(SiteVisit.tenant_id == ctx.tenant_id,
                                                           SiteVisit.user_id == ctx.user_id,
                                                           SiteVisit.scheduled_at.between(a, b)))).scalars().all()
    leads = await _names_leads(ctx, {v.lead_id for v in visits})
    events = [{"kind": "followup", **f} for f in fus["items"] if f["type"] != "site_visit"]
    events += [{"kind": "site_visit", "at": v["scheduled_at"], **v} for v in
               (work.visit_out(x, leads.get(x.lead_id)) for x in visits)]
    events.sort(key=lambda e: e.get("due_at") or e.get("at") or "")
    return {"view": view, "from": fus["from"], "to": fus["to"], "events": events}


@router.post("/followups", status_code=201)
async def create_followup(body: FollowupCreateIn, ctx: Ctx = APP) -> dict:
    lead = await _my_lead(ctx, body.lead_id)
    f = await work.create_followup(ctx.db, ctx.tenant, lead, ctx.user_id, body.type, body.due_at, body.note,
                                   ctx.user_id)
    return work.followup_out(f, ctx.tz, lead)


async def _my_fu(ctx: Ctx, fid: uuid.UUID) -> Followup:
    f = await ctx.db.get(Followup, fid)
    if f is None or f.user_id != ctx.user_id:
        raise ApiError(404, "not_found", "Follow-up not found")
    return f


@router.post("/followups/{followup_id}/reschedule")
async def reschedule(followup_id: uuid.UUID, body: RescheduleIn, ctx: Ctx = APP) -> dict:
    f = await work.reschedule(ctx.db, ctx.tenant, await _my_fu(ctx, followup_id), body.due_at, ctx.user_id, body.note)
    return work.followup_out(f, ctx.tz)


@router.post("/followups/{followup_id}/complete")
async def complete(followup_id: uuid.UUID, body: RescheduleIn | None = None, ctx: Ctx = APP) -> dict:
    f = await work.complete_followup(ctx.db, ctx.tenant, await _my_fu(ctx, followup_id), ctx.user_id,
                                     note=body.note if body else None)
    return work.followup_out(f, ctx.tz)


# ------------------------------------------------------------- site visits
@router.post("/site-visits", status_code=201)
async def create_visit(body: SiteVisitIn, ctx: Ctx = APP) -> dict:
    lead = await _my_lead(ctx, body.lead_id)
    v = await work.create_visit(ctx.db, ctx.tenant, lead, ctx.user_id, body.scheduled_at, body.project_id,
                                ctx.user_id)
    return work.visit_out(v, lead)


async def _my_visit(ctx: Ctx, vid: uuid.UUID) -> SiteVisit:
    v = await ctx.db.get(SiteVisit, vid)
    if v is None or v.user_id != ctx.user_id:
        raise ApiError(404, "not_found", "Visit not found")
    return v


@router.post("/site-visits/{visit_id}/photo-upload-url", summary="Pre-signed PUT URL for the check-in photo")
async def visit_photo_url(visit_id: uuid.UUID, ctx: Ctx = APP) -> dict:
    v = await _my_visit(ctx, visit_id)
    return upload_url("media", f"t/{ctx.tenant_id}/visits/{v.id}/{uuid.uuid4().hex[:8]}.jpg", "image/jpeg")


@router.post("/site-visits/{visit_id}/checkin", summary="Check in at the site (GPS + optional photo)")
async def visit_checkin(visit_id: uuid.UUID, body: CheckinIn, ctx: Ctx = APP) -> dict:
    v = await work.checkin_visit(ctx.db, ctx.tenant, await _my_visit(ctx, visit_id), body.lat, body.lng,
                                 body.photo_s3_key, ctx.user_id)
    return work.visit_out(v)


@router.post("/site-visits/{visit_id}/outcome")
async def visit_outcome(visit_id: uuid.UUID, body: VisitOutcomeIn, ctx: Ctx = APP) -> dict:
    v = await _my_visit(ctx, visit_id)
    v.outcome, v.outcome_note = body.outcome, body.note
    lead = await ctx.db.get(Lead, v.lead_id)
    if body.outcome == "negotiation" and lead is not None:
        lead.status = "Negotiation"
    if body.outcome == "no_show":
        v.cancelled = v.checkin_at is None
    if body.next_followup_at and lead is not None:
        await work.create_followup(ctx.db, ctx.tenant, lead, ctx.user_id, "call", body.next_followup_at, body.note,
                                   ctx.user_id)
    from app.services.assignment import add_event
    await add_event(ctx.db, ctx.tenant_id, v.lead_id, "site_visit_outcome", ctx.user_id,
                    {"visit_id": str(v.id), "outcome": body.outcome})
    return work.visit_out(v, lead)


# ---------------------------------------------------------- bookings / closes
@router.post("/bookings", status_code=201, summary="Record a booking (commission computed by the tenant's slab)")
async def create_booking(body: BookingIn, ctx: Ctx = APP) -> dict:
    lead = await _my_lead(ctx, body.lead_id)
    b = await work.create_booking(ctx.db, ctx.tenant, lead, ctx.user_id, body.model_dump(), ctx.user_id)
    return work.booking_out(b)


@router.get("/me/closes", responses=ex({"period": "month", "bookings": 3, "booking_value": 21500000.0,
                                         "commission": 24000.0, "target": {"bookings": 4, "achieved_pct": 75.0}}),
            summary="My Closes: bookings, value, commission, target vs achieved")
async def my_closes(period: str = Query("month", pattern="^(week|month)$"), ctx: Ctx = APP) -> dict:
    from app.enums import Period
    today = local_today(ctx.tz)
    start = work.period_start(today, Period(period))
    rows = (await ctx.db.execute(select(Booking).where(Booking.tenant_id == ctx.tenant_id,
                                                       Booking.user_id == ctx.user_id, Booking.booked_on >= start,
                                                       Booking.booked_on <= today, Booking.cancelled.is_(False))
                                 .order_by(Booking.booked_on.desc()))).scalars().all()
    value = sum(float(b.booking_value) for b in rows)
    tgt_b = await work.target_for(ctx.db, ctx.tenant, ctx.user, Period(period), "bookings", today)
    tgt_v = await work.target_for(ctx.db, ctx.tenant, ctx.user, Period(period), "booking_value", today)
    return {"period": period, "from": start.isoformat(), "to": today.isoformat(), "bookings": len(rows),
            "booking_value": value, "commission": sum(float(b.commission_amount) for b in rows),
            "target": {"bookings": float(tgt_b) if tgt_b is not None else None,
                       "booking_value": float(tgt_v) if tgt_v is not None else None,
                       "achieved_pct": round(len(rows) / float(tgt_b) * 100, 1) if tgt_b else None},
            "items": [work.booking_out(b) for b in rows]}


# ---------------------------------------------------------------- attendance
@router.post("/attendance/check-in")
async def check_in(body: AttendanceIn, ctx: Ctx = TRACK) -> dict:
    a = await work.attendance_mark(ctx.db, ctx.tenant, ctx.user_id, "checkin", body.lat, body.lng)
    return {"date": a.date.isoformat(), "checkin_at": iso(a.checkin_at), "checkout_at": iso(a.checkout_at)}


@router.post("/attendance/check-out")
async def check_out(body: AttendanceIn | None = None, ctx: Ctx = TRACK) -> dict:
    a = await work.attendance_mark(ctx.db, ctx.tenant, ctx.user_id, "checkout")
    return {"date": a.date.isoformat(), "checkin_at": iso(a.checkin_at), "checkout_at": iso(a.checkout_at)}


_ = (datetime, day_bounds_utc)
