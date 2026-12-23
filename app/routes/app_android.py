"""Telecaller Android app: config, consent, setup check, heartbeat, call-log
sync, recording upload + matching, My Day, Me, inbox, attendance, WebSocket."""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select

from app.bootstrap import s3_storage
from app.config import get_settings
from app.deps import Ctx, get_ctx
from app.enums import ConsentType, RecordingStatus, Role
from app.errors import ApiError
from app.models_calls import Call, RecordingDiagnostic
from app.models_tenancy import Consent, SupportedDeviceModel
from app.schemas.app import (ConsentIn, HeartbeatIn, RecordingCompleteIn, SetupCheckIn, SyncIn, UnmatchedIn,
                             UploadUrlIn)
from app.services import ai_gate, ingestion
from app.services.tenant_settings import MONITORING_CONSENT_TEXT, MONITORING_CONSENT_VERSION, effective
from app.utils.phone import normalize
from app.utils.presign import recording_key, upload_url
from app.utils.time import utcnow

router = APIRouter(prefix="/app", tags=["android"])


def ex(example: Any) -> dict:
    return {200: {"content": {"application/json": {"example": example}}}}


async def app_ctx(ctx: Ctx = Depends(get_ctx)) -> Ctx:
    if ctx.role != Role.telecaller or ctx.client != "app" or ctx.device is None:
        raise ApiError(403, "app_only", "This endpoint is for the Diala Android app")
    return ctx


async def _consented(ctx: Ctx) -> bool:
    from app.redis_client import get_redis, key, safe
    ck = key("consent", ctx.user_id, MONITORING_CONSENT_VERSION)
    if await safe(get_redis().get(ck), None):
        return True
    ok = (await ctx.db.execute(select(Consent.id).where(
        Consent.user_id == ctx.user_id, Consent.consent_type == ConsentType.employee_monitoring,
        Consent.text_version == MONITORING_CONSENT_VERSION))).first() is not None
    if ok:
        await safe(get_redis().set(ck, "1", ex=86400))
    return ok


async def tracking_ctx(ctx: Ctx = Depends(app_ctx)) -> Ctx:
    if not await _consented(ctx):
        raise ApiError(403, "consent_required", "Please read and accept what Diala tracks before continuing")
    return ctx


async def ingest_ctx(ctx: Ctx = Depends(tracking_ctx)) -> Ctx:
    if ctx.device.setup_passed_at is None:  # type: ignore[union-attr]
        raise ApiError(403, "setup_required", "Finish the phone setup check before tracking starts")
    return ctx


APP = Depends(app_ctx)
TRACK = Depends(tracking_ctx)
INGEST = Depends(ingest_ctx)


# ---------------------------------------------------------------- config
@router.get("/config", responses=ex({"working_hours": {"mon": {"start": "09:30", "end": "18:30", "off": False}},
                                      "timezone": "Asia/Kolkata", "work_sim": {"number": "+919812300001"},
                                      "whatsapp_enabled": False, "recording": {"paths": ["MIUI/sound_recorder/call_rec"]}}))
async def config(ctx: Ctx = APP) -> dict:
    s = effective(ctx.tenant.settings)
    dev = ctx.device
    models = (await ctx.db.execute(select(SupportedDeviceModel).where(
        SupportedDeviceModel.manufacturer.ilike(dev.manufacturer or "")))).scalars().all()
    exact = next((m for m in models if m.model.lower() == (dev.model or "").lower()), None)
    m = exact or next((m for m in models if m.model == "*"), None)
    from app.models_leads import LeadStatus, Project, Tag
    projects = (await ctx.db.execute(select(Project).where(Project.active.is_(True)).order_by(Project.name))).scalars().all()
    statuses = (await ctx.db.execute(select(LeadStatus).order_by(LeadStatus.order, LeadStatus.name))).scalars().all()
    tags = (await ctx.db.execute(select(Tag).where(Tag.category.in_(("call_result", "lost_reason")))
                                 .order_by(Tag.order, Tag.name))).scalars().all()
    return {
        "tenant": {"id": str(ctx.tenant_id), "name": ctx.tenant.name},
        "timezone": ctx.tz, "working_hours": ctx.tenant.working_hours,
        "track_working_hours_only": s["track_working_hours_only"],
        "work_sim": {"number": ctx.user.work_sim_number, "subscription_id": ctx.user.work_sim_subscription_id},
        "thresholds": s["alert_thresholds"], "summary_language": ctx.tenant.summary_language.value,
        "language": ctx.user.language or ctx.tenant.summary_language.value,
        "recording": {"supported": m.is_supported if m else None, "paths": m.recording_paths if m else [],
                      "filename_patterns": m.filename_patterns if m else [], "notes": m.notes if m else
                      "This phone model is not in Diala's list yet; recordings will be searched in common folders."},
        "recording_consent_line": s["recording_consent_line"],
        "consent": {"version": MONITORING_CONSENT_VERSION, "accepted": await _consented(ctx)},
        "setup_passed": dev.setup_passed_at is not None,
        "leaderboard_visible": s["leaderboard_visible_to_telecallers"],
        "whatsapp_enabled": get_settings().WHATSAPP_ENABLED,
        "heartbeat_seconds": 900, "sync_batch_max": ingestion.MAX_BATCH,
        "ai_suggestion_poll": {"interval_seconds": 5, "max_seconds": 120},
        "projects": [{"id": str(p.id), "name": p.name, "location": p.location} for p in projects],
        "lead_statuses": [{"name": x.name, "colour": x.colour, "is_closed": x.is_closed} for x in statuses],
        "result_tags": [t.name for t in tags if t.category == "call_result"],
        "lost_reasons": [t.name for t in tags if t.category == "lost_reason"],
        "diala_intro": "Hi, I'm Diala. I keep track of every call and follow-up your team handles, and tell you "
                       "what needs attention, every morning and every evening.",
    }


# --------------------------------------------------------------- consent
@router.get("/consent", responses=ex({"version": "v1", "text": "Diala, your team's AI, tracks calls ...",
                                       "accepted": False}))
async def consent_text(ctx: Ctx = APP) -> dict:
    return {"version": MONITORING_CONSENT_VERSION, "text": MONITORING_CONSENT_TEXT, "accepted": await _consented(ctx)}


@router.post("/consent", summary="Accept the employee-monitoring consent (required before tracking)")
async def accept_consent(body: ConsentIn, ctx: Ctx = APP) -> dict:
    if body.text_version != MONITORING_CONSENT_VERSION:
        raise ApiError(409, "consent_version_changed", "The consent text changed; please read it again",
                       {"version": MONITORING_CONSENT_VERSION})
    from sqlalchemy.dialects.postgresql import insert
    await ctx.db.execute(insert(Consent).values(
        id=uuid.uuid4(), tenant_id=ctx.tenant_id, user_id=ctx.user_id, consent_type=ConsentType.employee_monitoring,
        text_version=body.text_version, accepted_at=utcnow(), device_id=ctx.device_id).on_conflict_do_nothing())
    return {"accepted": True, "version": body.text_version}


@router.get("/tracking-info", summary="What is tracked (shown in Me)")
async def tracking_info(ctx: Ctx = APP) -> dict:
    s = effective(ctx.tenant.settings)
    return {"tracked": ["Calls on your work SIM only: number, time, duration, direction",
                        "The dialer's recording of those calls", "Phone health: permissions, recorder, battery, storage",
                        "Your attendance check-in / check-out and site-visit check-in location"],
            "not_tracked": ["Your personal SIM", "Messages, photos, other apps", "Location outside site-visit "
                                                                              "check-in"],
            "working_hours_only": s["track_working_hours_only"], "work_sim": ctx.user.work_sim_number,
            "consent_text": MONITORING_CONSENT_TEXT, "consent_version": MONITORING_CONSENT_VERSION}


# ----------------------------------------------------------- setup / health
@router.post("/setup-check", responses=ex({"passed": False, "failed_checks": ["recorder_enabled"]}),
             summary="Device setup checklist; tracking starts only when it passes")
async def setup_check(body: SetupCheckIn, ctx: Ctx = TRACK) -> dict:
    data = body.model_dump()
    failed = ingestion.evaluate_setup(data)
    dev = ctx.device
    dev.setup_result = {k: v for k, v in data.items()}
    dev.permissions = body.permissions
    dev.recorder_enabled, dev.battery_optimisation_off, dev.autostart_ok = (
        body.recorder_enabled, body.battery_optimisation_off, body.autostart_ok)
    if not failed and dev.setup_passed_at is None:
        dev.setup_passed_at = utcnow()
    if failed:
        dev.setup_passed_at = None
    return {"passed": not failed, "failed_checks": failed, "setup_passed_at": dev.setup_passed_at.isoformat()
            if dev.setup_passed_at else None}


@router.post("/heartbeat", responses=ex({"server_time": "2026-12-17T05:30:01Z", "next_heartbeat_seconds": 900,
                                          "tamper_flags": [], "setup_passed": True}),
             summary="Every 15 minutes: permissions, recorder, battery, storage, pending uploads, version")
async def heartbeat(body: HeartbeatIn, ctx: Ctx = TRACK) -> dict:
    return await ingestion.heartbeat(ctx.db, ctx, body.model_dump(exclude_none=True))


@router.get("/health-checklist", summary="Phone health checklist for the Me screen")
async def health_checklist(ctx: Ctx = APP) -> dict:
    from app.services.platform import device_colour
    d = ctx.device
    colour, reason = device_colour(d, utcnow())
    perms = d.permissions or {}
    items = [
        {"item": "Call log permission", "ok": bool(perms.get("call_log"))},
        {"item": "Phone permission", "ok": bool(perms.get("phone_state"))},
        {"item": "Storage permission", "ok": bool(perms.get("storage"))},
        {"item": "Dialer call recording on", "ok": bool(d.recorder_enabled)},
        {"item": "Battery optimisation off for Diala", "ok": bool(d.battery_optimisation_off)},
        {"item": "Autostart allowed", "ok": bool(d.autostart_ok)},
        {"item": "Free storage above 500 MB", "ok": (d.storage_free_mb or 0) >= 500},
        {"item": "Recordings uploaded", "ok": (d.recordings_pending or 0) <= 5},
    ]
    return {"colour": colour, "colour_reason": reason, "items": items, "tamper_flags": d.tamper_flags,
            "capture_rate_7d": float(d.capture_rate_7d) if d.capture_rate_7d is not None else None}


# -------------------------------------------------------------- call sync
@router.post("/calls/sync", responses=ex({"accepted": 2, "duplicates": 0, "rejected": [
    {"device_call_id": "cl-9", "reason": "not_work_sim"}], "calls": [
    {"device_call_id": "cl-88231", "call_id": "c0a8...", "lead_id": "5d1f...", "recording_expected": True,
     "duplicate": False}], "server_time": "2026-12-17T05:30:01Z"}),
    summary="Idempotent batch upsert of call-log entries (work SIM only)")
async def calls_sync(body: SyncIn, ctx: Ctx = INGEST) -> dict:
    entries = [ingestion.SyncEntry(**c.model_dump()) for c in body.calls]
    return await ingestion.sync_calls(ctx.db, ctx, entries)


# ------------------------------------------------------------ recordings
@router.post("/recordings/upload-url", responses=ex({"url": "https://diala-recordings.s3...", "method": "PUT",
                                                      "headers": {"Content-Type": "audio/mp4"},
                                                      "s3_key": "t/.../rec/2026/12/17/.../c0a8.m4a",
                                                      "expires_in": 900}),
             summary="Pre-signed S3 PUT URL for a call's recording")
async def recording_upload_url(body: UploadUrlIn, ctx: Ctx = INGEST) -> dict:
    call = await ctx.db.get(Call, body.call_id)
    if call is None or call.user_id != ctx.user_id:
        raise ApiError(404, "not_found", "Call not found")
    ext = body.file_name.rsplit(".", 1)[-1].lower() if "." in body.file_name else "m4a"
    if ext not in {"m4a", "mp3", "aac", "amr", "wav", "3gp", "ogg", "opus", "mp4", "awb"}:
        raise ApiError(415, "unsupported_audio", "Unsupported recording format")
    return upload_url("recordings", recording_key(ctx.tenant_id, ctx.user_id, call.id, ext, call.started_at),
                      body.content_type)


@router.post("/recordings/complete", responses=ex({"call_id": "c0a8...", "matched": True,
                                                    "matched_by": "call_id", "ai_status": "queued"}),
             summary="Confirm an upload; the server checks the match (number, +-90 s, closest duration)")
async def recording_complete(body: RecordingCompleteIn, ctx: Ctx = INGEST) -> dict:
    prefix = f"t/{ctx.tenant_id}/rec/"
    if not body.s3_key.startswith(prefix) or f"/{ctx.user_id}/" not in body.s3_key:
        raise ApiError(400, "invalid_key", "This upload key does not belong to you")
    head = await s3_storage.head("recordings", body.s3_key)
    if head is None:
        raise ApiError(400, "not_uploaded", "Upload the file with the pre-signed URL first")
    phone = ingestion.phone_from_filename(body.file_name)
    cands = await ingestion.candidate_calls(ctx.db, ctx.tenant_id, ctx.user_id, body.file_timestamp)
    claimed = None
    if body.call_id:
        claimed = await ctx.db.get(Call, body.call_id)
        if claimed is not None and claimed.user_id == ctx.user_id and claimed.recording_s3_key == body.s3_key:
            return {"call_id": str(claimed.id), "matched": True, "matched_by": "already_completed",
                    "ai_status": claimed.ai_status.value}
    pool = list(cands)
    if (claimed is not None and claimed.user_id == ctx.user_id and claimed not in pool
            and claimed.recording_status in (RecordingStatus.pending, RecordingStatus.missing)):
        pool.append(claimed)
    # the server decides: number + +-90 s window, closest duration among all fitting calls
    chosen = ingestion.match_recording(pool, body.file_timestamp, phone, body.duration_seconds)
    matched_by = None if chosen is None else ("call_id" if claimed is not None and chosen.id == claimed.id
                                              else "timestamp_match")
    if chosen is None:
        ctx.db.add(RecordingDiagnostic(id=uuid.uuid4(), tenant_id=ctx.tenant_id, user_id=ctx.user_id,
                                       device_id=ctx.device.id, file_name=body.file_name,
                                       file_timestamp=body.file_timestamp, size_bytes=body.size_bytes,
                                       duration_seconds=body.duration_seconds, reason="no_matching_call",
                                       candidates=[{"call_id": str(c.id), "started_at": c.started_at.isoformat(),
                                                    "duration": c.duration_seconds} for c in cands]))
        await ctx.db.commit()
        raise ApiError(409, "recording_unmatched", "No call matches this recording (number and time)")
    chosen.recording_s3_key = body.s3_key
    chosen.recording_status = RecordingStatus.uploaded
    chosen.recording_seconds = body.duration_seconds or chosen.duration_seconds
    chosen.recording_size_bytes = body.size_bytes
    chosen.recording_file_name = body.file_name[:255]
    chosen.recording_uploaded_at = utcnow()
    status = await ai_gate.decide(ctx.db, ctx.tenant, chosen)
    if status.value == "queued":
        ai_gate.enqueue_after_commit(ctx, ctx.tenant_id, chosen.id)
    await ingestion.recompute_capture(ctx.db, ctx.device)
    from app.services.alerts import resolve_by_key
    await resolve_by_key(ctx.db, ctx.tenant_id, f"recording_missing:{chosen.id}")
    return {"call_id": str(chosen.id), "matched": True, "matched_by": matched_by, "ai_status": status.value}


@router.post("/recordings/unmatched", status_code=201, summary="Report a recording file the app could not match")
async def recording_unmatched(body: UnmatchedIn, ctx: Ctx = TRACK) -> dict:
    d = RecordingDiagnostic(id=uuid.uuid4(), tenant_id=ctx.tenant_id, user_id=ctx.user_id, device_id=ctx.device.id,
                            **body.model_dump())
    ctx.db.add(d)
    return {"id": str(d.id), "recorded": True}


_ = normalize


# ================================================================ My Day / Me
from datetime import timedelta  # noqa: E402

from fastapi import Query, WebSocket, WebSocketDisconnect  # noqa: E402
from sqlalchemy import func, update  # noqa: E402

from app.enums import AlertStatus, Direction, FollowupStatus, Period  # noqa: E402
from app.models_leads import Lead  # noqa: E402
from app.models_ops import Alert, InboxItem, ReportRun  # noqa: E402
from app.models_work import Followup  # noqa: E402
from app.services import metrics as metric_svc  # noqa: E402
from app.services import work  # noqa: E402
from app.services.colours import calls_vs_target  # noqa: E402
from app.services.listing import iso, page_params, paginate, PageParams  # noqa: E402
from app.services.tenant_settings import thresholds  # noqa: E402
from app.utils.time import day_bounds_utc, local_today  # noqa: E402


def _lead_brief(l: Lead | None) -> dict | None:
    if l is None:
        return None
    return {"id": str(l.id), "name": l.name, "phone": l.phone, "status": l.status, "temperature": l.temperature,
            "best_time_to_call": l.best_time_to_call}


async def build_my_day(ctx: Ctx) -> dict:
    db, today = ctx.db, local_today(ctx.tz)
    start, end = day_bounds_utc(today, ctx.tz)
    now = utcnow()
    live = (await metric_svc.live_day(db, ctx.tenant, today)).get(str(ctx.user_id), {})
    th = thresholds(ctx.tenant.settings)
    targets = {m: await work.target_for(db, ctx.tenant, ctx.user, Period.day, m, today)
               for m in ("calls_made", "connected", "talk_seconds", "followups_done_on_time")}
    made = live.get("calls_made", 0)
    col = calls_vs_target(made, float(targets["calls_made"]) if targets["calls_made"] else None, th)
    progress = {"calls_made": made, "calls_target": float(targets["calls_made"]) if targets["calls_made"] else None,
                "connected": live.get("connected", 0), "talk_seconds": live.get("talk_seconds", 0),
                "followups_due": live.get("followups_due", 0),
                "followups_done": live.get("followups_done_on_time", 0) + live.get("followups_done_late", 0),
                "colour": col[0], "colour_reason": col[1]}
    win = working_window(today, ctx.tz, ctx.tenant.working_hours)
    if win and targets["calls_made"] and made < float(targets["calls_made"]) and now < win[1]:
        hours_left = max(0.0, (win[1] - now).total_seconds() / 3600)
        behind = int(float(targets["calls_made"]) - made)
        progress["nudge"] = f"You're {behind} calls behind target, {hours_left:.0f} hours left"
    todo: list[dict] = []
    fus = (await db.execute(select(Followup, Lead).join(Lead, Lead.id == Followup.lead_id).where(
        Followup.user_id == ctx.user_id, or_(Followup.status == FollowupStatus.overdue, and_(
            Followup.status == FollowupStatus.due, Followup.due_at < end))).order_by(Followup.due_at))).all()
    for f, l in fus:
        kind = "overdue_followup" if f.status == FollowupStatus.overdue else "followup_today"
        c, r = work.followup_colour(f, ctx.tz, now)
        todo.append({"kind": kind, "priority": 1 if kind == "overdue_followup" else 2, "followup_id": str(f.id),
                     "due_at": iso(f.due_at), "type": f.type.value, "note": f.note, "lead": _lead_brief(l),
                     "colour": c, "colour_reason": r})
    missed = (await db.execute(select(Call, Lead).outerjoin(Lead, Lead.id == Call.lead_id).where(
        Call.user_id == ctx.user_id, Call.direction.in_([Direction.missed, Direction.rejected]),
        Call.returned_at.is_(None), Call.started_at >= now - timedelta(days=2)).order_by(Call.started_at))).all()
    for c, l in missed:
        kind = "callback_to_return" if c.is_callback else "missed_call"
        mins = int((now - c.started_at).total_seconds() // 60)
        colour = "red" if mins > th["missed_return"]["yellow_max_min"] else "yellow"
        todo.append({"kind": kind, "priority": 3 if kind == "missed_call" else 4, "call_id": str(c.id),
                     "at": iso(c.started_at), "waiting_minutes": mins, "phone": c.customer_phone,
                     "lead": _lead_brief(l), "colour": colour,
                     "colour_reason": f"Waiting {mins} min" if kind == "missed_call" else "Customer called back"})
    new = (await db.execute(select(Lead).where(Lead.owner_id == ctx.user_id, Lead.first_contact_at.is_(None),
                                               Lead.archived.is_(False), Lead.status == "New")
                            .order_by(Lead.created_at).limit(50))).scalars().all()
    for l in new:
        todo.append({"kind": "new_lead", "priority": 5, "lead": _lead_brief(l), "created_at": iso(l.created_at),
                     "colour": "blue", "colour_reason": "New lead, not contacted yet"})
    todo.sort(key=lambda t: (t["priority"], t.get("due_at") or t.get("at") or t.get("created_at") or ""))
    banners = [{"type": "alert", "severity": a.severity.value, "message": a.message, "colour": a.severity.value}
               for a in (await db.execute(select(Alert).where(Alert.user_id == ctx.user_id,
                                                              Alert.status == AlertStatus.open)
                                          .order_by(Alert.created_at.desc()).limit(5))).scalars()]
    banners += [{"type": i.type, "message": i.title, "payload": i.payload, "colour": "yellow"}
                for i in (await db.execute(select(InboxItem).where(
                    InboxItem.user_id == ctx.user_id, InboxItem.read_at.is_(None),
                    InboxItem.type.in_(["returning_customer", "shared_customer", "reassign_warning"]))
                    .order_by(InboxItem.created_at.desc()).limit(5))).scalars()]
    plan = (await db.execute(select(ReportRun).where(ReportRun.recipient_id == ctx.user_id,
                                                     ReportRun.report_type == "morning_plan",
                                                     ReportRun.period_date == today))).scalars().first()
    return {"date": today.isoformat(), "greeting": "Good morning! Here's your day, from Diala.",
            "progress": progress, "todo": todo, "banners": banners,
            "morning_plan": plan.payload if plan else None}


@router.get("/my-day", responses=ex({"progress": {"calls_made": 38, "calls_target": 100, "colour": "red",
                                                  "nudge": "You're 62 calls behind target, 4 hours left"},
                                     "todo": [{"kind": "overdue_followup", "lead": {"name": "Rahul"}},
                                              {"kind": "missed_call", "waiting_minutes": 22}],
                                     "banners": [{"type": "alert", "message": "Diala noticed ..."}]}),
            summary="Progress vs targets, ordered to-do and banners")
async def my_day(ctx: Ctx = APP) -> dict:
    return await build_my_day(ctx)


@router.get("/me/performance", summary="My performance this week / month with daily series")
async def performance(period: str = Query("week", pattern="^(week|month)$"), ctx: Ctx = APP) -> dict:
    today = local_today(ctx.tz)
    start = today - timedelta(days=today.weekday()) if period == "week" else today.replace(day=1)
    per = await metric_svc.range_metrics(ctx.db, ctx.tenant, start, today, [ctx.user_id], today)
    me = per.get(str(ctx.user_id)) or metric_svc.finish({k: 0 for k in metric_svc.COUNTER_FIELDS} |
                                                        {"booking_value": 0.0})
    from app.models_ops import MetricsDailyUser
    series = [{"date": r.date.isoformat(), "calls_made": r.calls_made, "connected": r.connected,
               "talk_seconds": r.talk_seconds} for r in (await ctx.db.execute(select(MetricsDailyUser).where(
                   MetricsDailyUser.user_id == ctx.user_id, MetricsDailyUser.date >= start,
                   MetricsDailyUser.date < today).order_by(MetricsDailyUser.date))).scalars()]
    return {"period": period, "from": start.isoformat(), "to": today.isoformat(),
            "metrics": {k: (float(v) if isinstance(v, float) else v) for k, v in me.items() if not k.startswith("_")},
            "series": series}


@router.get("/me/leaderboard", summary="Leaderboard (if the tenant shows it to telecallers)")
async def my_leaderboard(metric: str = Query("connected"), period: str = Query("week", pattern="^(today|week|month)$"),
                         ctx: Ctx = APP) -> dict:
    if not effective(ctx.tenant.settings)["leaderboard_visible_to_telecallers"]:
        raise ApiError(403, "leaderboard_hidden", "Your company has not enabled the leaderboard")
    from app.services.watchers import leaderboard
    today = local_today(ctx.tz)
    start = today if period == "today" else (today - timedelta(days=today.weekday()) if period == "week"
                                             else today.replace(day=1))
    rows = await leaderboard(ctx.db, ctx.tenant, metric, start, today)
    me = next((r for r in rows if r.get("user_id") == str(ctx.user_id)), None)
    return {"metric": metric, "period": period, "rows": rows[:20], "me": me}


@router.get("/me/today", summary="Evening summary (Me -> Today)")
async def me_today(ctx: Ctx = APP) -> dict:
    today = local_today(ctx.tz)
    run = (await ctx.db.execute(select(ReportRun).where(ReportRun.recipient_id == ctx.user_id,
                                                        ReportRun.report_type == "evening_summary",
                                                        ReportRun.period_date == today))).scalars().first()
    if run is not None:
        if run.read_at is None:
            run.read_at = utcnow()
        return run.payload
    from app.services.reports import build_report
    return await build_report(ctx.db, ctx.tenant, ctx.user, "evening_summary", today)


@router.get("/inbox", summary="In-app inbox: notes, mentions, reassignments, shared customers, nudges")
async def app_inbox(p: PageParams = Depends(page_params), unread: bool = False, ctx: Ctx = APP) -> dict:
    from app.routes.org_misc import inbox_out
    stmt = select(InboxItem).where(InboxItem.user_id == ctx.user_id)
    if unread:
        stmt = stmt.where(InboxItem.read_at.is_(None))
    out = await paginate(ctx.db, stmt, p, {"created_at": InboxItem.created_at, "id": InboxItem.id}, "-created_at",
                         inbox_out)
    out["unread"] = (await ctx.db.execute(select(func.count()).select_from(InboxItem).where(
        InboxItem.user_id == ctx.user_id, InboxItem.read_at.is_(None)))).scalar()
    return out


@router.post("/inbox/read")
async def app_inbox_read(ids: list[uuid.UUID] | None = None, ctx: Ctx = APP) -> dict:
    stmt = update(InboxItem).where(InboxItem.user_id == ctx.user_id, InboxItem.read_at.is_(None))
    if ids:
        stmt = stmt.where(InboxItem.id.in_(ids))
    res = await ctx.db.execute(stmt.values(read_at=utcnow()))
    return {"marked": res.rowcount}


@router.websocket("/ws")
async def app_ws(websocket: WebSocket, token: str = Query(...), device_id: str = Query(...)) -> None:
    """Optional live channel: pushes ``ai_suggestion`` events for the
    telecaller's calls while the app is open (no push notifications)."""
    import asyncio
    import json as _json

    from app.redis_client import get_redis, lkey
    from app.utils.jwt_handler import TokenError, decode_access_token
    try:
        claims = decode_access_token(token)
    except TokenError:
        await websocket.close(code=4401)
        return
    if claims.get("role") != "telecaller" or claims.get("cl") != "app" or claims.get("dev") != device_id:
        await websocket.close(code=4403)
        return
    await websocket.accept()
    pubsub = get_redis().pubsub()
    await pubsub.subscribe(lkey("ws", "user", claims["sub"]))
    try:
        while True:
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=20)
            if msg and msg.get("type") == "message":
                await websocket.send_text(msg["data"])
            else:
                await websocket.send_text(_json.dumps({"type": "ping"}))
            await asyncio.sleep(0)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        await pubsub.unsubscribe()
        await pubsub.aclose()


from sqlalchemy import and_, or_  # noqa: E402

from app.utils.time import working_window  # noqa: E402
