"""Calls for owners / managers: call log, detail, recording playback URL,
transcript (on demand, audited), recording deletion (client admin)."""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import select

from app.bootstrap import s3_storage
from app.deps import ORG, Ctx, require_pro, tenant_roles
from app.enums import AIStatus, Direction, RecordingStatus, TranscriptStatus
from app.errors import ApiError
from app.models_calls import Call, CallAIResult
from app.models_leads import Lead
from app.services import audit as A
from app.services.leads import user_names
from app.services.listing import PageParams, RawFilters, global_filters, iso, page_params, paginate, resolve_filters
from app.services.policy import Cap
from app.services.scope import narrow, visible_user_ids
from app.utils.presign import download_url

router = APIRouter(prefix="/org/calls", tags=["calls"])
ORG_DEP = Depends(tenant_roles(*ORG))


def ex(example: Any) -> dict:
    return {200: {"content": {"application/json": {"example": example}}}}


def call_out(c: Call, names: dict, lead: Lead | None = None) -> dict:
    summary = (c.summary or {}).get("summary") if c.summary else None
    colour, reason = ("green", "Connected") if c.duration_seconds > 0 and c.direction in (
        Direction.incoming, Direction.outgoing) else ("red", "Missed") if c.direction in (
        Direction.missed, Direction.rejected) else ("yellow", c.result_tag or "Not answered")
    if c.hot_lead:
        colour, reason = "purple", "Diala AI flagged a hot lead"
    return {"id": str(c.id), "started_at": iso(c.started_at), "telecaller": names.get(c.user_id),
            "user_id": str(c.user_id), "lead_id": iso(c.lead_id), "customer": lead.name if lead else None,
            "customer_phone": c.customer_phone, "direction": c.direction.value, "channel": c.channel.value,
            "duration_seconds": c.duration_seconds, "ring_seconds": c.ring_seconds, "result_tag": c.result_tag,
            "lead_status": lead.status if lead else None, "is_callback": c.is_callback,
            "returned_in_minutes": c.returned_in_minutes, "recording_status": c.recording_status.value,
            "recording_url_endpoint": f"/api/v1/org/calls/{c.id}/recording-url"
            if c.recording_status == RecordingStatus.uploaded else None,
            "summary": summary, "sentiment": c.sentiment, "script_score": c.script_score,
            "temperature_suggested": c.temperature_suggested, "next_step": c.next_step, "objections": c.objections,
            "ai_status": c.ai_status.value, "transcript_status": c.transcript_status.value,
            "colour": colour, "colour_reason": reason}


async def _visible_call(ctx: Ctx, call_id: uuid.UUID, cap: Cap = Cap.own_records) -> Call:
    c = await ctx.db.get(Call, call_id)
    if c is None or c.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Call not found")
    ids = await visible_user_ids(ctx, cap)
    if ids is not None and c.user_id not in ids:
        raise ApiError(404, "not_found", "Call not found")
    return c


@router.get("", responses=ex({"items": [{"id": "c0a8...", "started_at": "2026-12-17T05:12:03Z",
                                          "telecaller": "Ravi", "customer": "Rahul", "direction": "outgoing",
                                          "duration_seconds": 184, "result_tag": "Connected",
                                          "lead_status": "Interested", "summary": "Wants 2BHK under 75L",
                                          "sentiment": "positive", "script_score": 82,
                                          "recording_url_endpoint": "/api/v1/org/calls/c0a8.../recording-url"}],
                                 "page": 1, "size": 50, "total": 1, "has_more": False}),
            summary="Call log with filters (global filters + direction, result, duration)")
async def list_calls(p: PageParams = Depends(page_params), f: RawFilters = Depends(global_filters),
                     direction: Direction | None = None, result_tag: str | None = None,
                     min_duration: int | None = Query(None, ge=0), has_recording: bool | None = None,
                     hot_lead: bool | None = None, lead_id: uuid.UUID | None = None, ctx: Ctx = ORG_DEP) -> dict:
    flt = resolve_filters(f, ctx.tz)
    stmt = select(Call).where(Call.tenant_id == ctx.tenant_id, Call.started_at >= flt.start, Call.started_at < flt.end)
    ids = await narrow(ctx, await visible_user_ids(ctx, Cap.others_records), f.team_id, f.user_id)
    if ids is not None:
        stmt = stmt.where(Call.user_id.in_(ids))
    if f.project_id or f.source:
        sub = select(Lead.id).where(Lead.tenant_id == ctx.tenant_id)
        if f.project_id:
            sub = sub.where(Lead.project_id == f.project_id)
        if f.source:
            sub = sub.where(Lead.source == f.source)
        stmt = stmt.where(Call.lead_id.in_(sub))
    if direction:
        stmt = stmt.where(Call.direction == direction)
    if result_tag:
        stmt = stmt.where(Call.result_tag == result_tag)
    if min_duration is not None:
        stmt = stmt.where(Call.duration_seconds >= min_duration)
    if has_recording is not None:
        stmt = stmt.where((Call.recording_status == RecordingStatus.uploaded) if has_recording
                          else (Call.recording_status != RecordingStatus.uploaded))
    if hot_lead is not None:
        stmt = stmt.where(Call.hot_lead.is_(hot_lead))
    if lead_id:
        stmt = stmt.where(Call.lead_id == lead_id)
    names = await user_names(ctx.db, ctx.tenant_id)
    out = await paginate(ctx.db, stmt, p, {"started_at": Call.started_at, "duration_seconds": Call.duration_seconds,
                                           "script_score": Call.script_score, "id": Call.id}, "-started_at",
                         lambda c: c)
    lead_ids = {c.lead_id for c in out["items"] if c.lead_id}
    leads = {l.id: l for l in (await ctx.db.execute(select(Lead).where(Lead.id.in_(lead_ids)))).scalars()} \
        if lead_ids else {}
    out["items"] = [call_out(c, names, leads.get(c.lead_id)) for c in out["items"]]
    return out


@router.get("/{call_id}")
async def get_call(call_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    c = await _visible_call(ctx, call_id)
    lead = await ctx.db.get(Lead, c.lead_id) if c.lead_id else None
    out = call_out(c, await user_names(ctx.db, ctx.tenant_id), lead)
    out["ai"] = c.summary
    return out


@router.get("/{call_id}/recording-url", responses=ex({"url": "https://...presigned...", "expires_in": 900}),
            summary="Pre-signed GET URL for the recording (15 min, read-only, audited)")
async def recording_url(call_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    c = await _visible_call(ctx, call_id, Cap.play_recordings)
    if c.recording_status != RecordingStatus.uploaded or not c.recording_s3_key:
        raise ApiError(404, "no_recording", "No recording for this call")
    await A.audit_ctx(ctx, A.RECORDING_PLAYED, target_type="call", target_id=c.id)
    return download_url("recordings", c.recording_s3_key)


@router.get("/{call_id}/transcript", summary="Full transcript (shown only on demand, audited)")
async def get_transcript(call_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    c = await _visible_call(ctx, call_id, Cap.play_recordings)
    res = (await ctx.db.execute(select(CallAIResult).where(CallAIResult.call_id == c.id)
                                .order_by(CallAIResult.created_at.desc()))).scalars().first()
    if res is None or not res.transcript:
        raise ApiError(404, "no_transcript", "No transcript yet",
                       {"transcript_status": c.transcript_status.value, "ai_status": c.ai_status.value})
    await A.audit_ctx(ctx, A.TRANSCRIPT_VIEWED, target_type="call", target_id=c.id)
    return {"call_id": str(c.id), "language": res.language, "generated_by": "Diala AI",
            "deep": res.purpose == "call_analysis_deep", "turns": res.transcript,
            "unclear_segments": (res.result or {}).get("unclear_segments", []), "created_at": iso(res.created_at)}


@router.post("/{call_id}/transcript", status_code=202,
             summary="Re-run Diala AI with the deeper model (e.g. if a client disputes the transcript)")
async def request_transcript(call_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    if ctx.support_mode:
        raise ApiError(403, "support_access_read_only", "Support access is read-only")
    c = await _visible_call(ctx, call_id, Cap.play_recordings)
    require_pro(ctx)
    if c.recording_status != RecordingStatus.uploaded:
        raise ApiError(409, "no_recording", "This call has no recording")
    from app.config import get_settings
    if not get_settings().ai_enabled:
        raise ApiError(503, "ai_disabled", "Diala AI is not switched on yet")
    c.transcript_status = TranscriptStatus.requested
    c.deep_requested = True
    c.ai_status = AIStatus.queued
    from app.workers.queue import enqueue
    tid, cid, nonce = str(ctx.tenant_id), str(c.id), uuid.uuid4().hex[:8]
    ctx.extras.setdefault("after_commit", []).append(
        lambda: enqueue("generate_transcript", tid, cid, job_id=f"transcript:{cid}:{nonce}"))
    return {"call_id": cid, "status": "queued"}


@router.delete("/{call_id}/recording", status_code=204, response_class=Response, response_model=None,
               summary="Delete a recording (client admin, audited)")
async def delete_recording(call_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> None:
    if ctx.support_mode or ctx.scope(Cap.delete_recording) == "none":
        raise ApiError(403, "forbidden", "Only client admins can delete recordings")
    c = await _visible_call(ctx, call_id)
    if c.recording_s3_key:
        await s3_storage.delete("recordings", c.recording_s3_key)
    c.recording_s3_key = None
    c.recording_status = RecordingStatus.deleted
    await A.audit_ctx(ctx, A.DELETE, target_type="recording", target_id=c.id)
