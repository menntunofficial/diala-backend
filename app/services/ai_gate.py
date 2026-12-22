"""Who gets Diala AI: eligibility, plan gating, key presence and the per
telecaller monthly fair-use cap (2,500 analysed minutes, tenant-overridable).
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.enums import AIStatus, Plan, RecordingStatus, Severity
from app.models_calls import Call
from app.models_tenancy import Tenant, User
from app.services import alerts, inbox
from app.utils.time import day_bounds_utc, local_today

MIN_AI_SECONDS = 45
COUNTED = (AIStatus.queued, AIStatus.processing, AIStatus.done)


def month_start_utc(tenant: Tenant, now: datetime | None = None) -> datetime:
    d = local_today(tenant.timezone, now).replace(day=1)
    return day_bounds_utc(d, tenant.timezone)[0]


def cap_minutes(tenant: Tenant) -> int:
    return tenant.ai_minutes_cap if tenant.ai_minutes_cap is not None else get_settings().AI_MONTHLY_MINUTES_CAP


async def used_minutes(db: AsyncSession, tenant: Tenant, user_id: uuid.UUID, now: datetime | None = None) -> float:
    secs = (await db.execute(select(func.coalesce(func.sum(
        func.coalesce(Call.recording_seconds, Call.duration_seconds)), 0)).where(
        Call.tenant_id == tenant.id, Call.user_id == user_id, Call.ai_status.in_(COUNTED),
        Call.started_at >= month_start_utc(tenant, now)))).scalar() or 0
    return float(secs) / 60.0


async def decide(db: AsyncSession, tenant: Tenant, call: Call, *, force: bool = False) -> AIStatus:
    """Set ``call.ai_status`` and return it. ``queued`` means: enqueue analyse_call."""
    if call.recording_status != RecordingStatus.uploaded or not call.recording_s3_key:
        call.ai_status = AIStatus.not_eligible
        return call.ai_status
    if (call.recording_seconds or call.duration_seconds) < MIN_AI_SECONDS and not force:
        call.ai_status = AIStatus.not_eligible
        return call.ai_status
    if tenant.plan != Plan.pro:
        call.ai_status = AIStatus.skipped_plan
        return call.ai_status
    if not get_settings().ai_enabled:
        call.ai_status = AIStatus.skipped_no_key
        return call.ai_status
    minutes = (call.recording_seconds or call.duration_seconds) / 60.0
    if not force and await used_minutes(db, tenant, call.user_id) + minutes > cap_minutes(tenant):
        call.ai_status = AIStatus.skipped_cap
        await _cap_alert(db, tenant, call.user_id)
        return call.ai_status
    call.ai_status = AIStatus.queued
    return call.ai_status


async def _cap_alert(db: AsyncSession, tenant: Tenant, user_id: uuid.UUID) -> None:
    u = await db.get(User, user_id)
    month = local_today(tenant.timezone).strftime("%Y-%m")
    msg = (f"Diala reached this month's fair-use limit of {cap_minutes(tenant)} analysed minutes for "
           f"{u.name if u else 'a telecaller'}. Calls are still recorded; summaries resume next month.")
    created = await alerts.raise_alert(db, tenant.id, "ai_cap_reached", Severity.yellow, msg,
                                       "Monthly Diala AI minutes used up", f"ai_cap:{user_id}:{month}",
                                       user_id=user_id)
    if created:
        ids = await inbox.client_admin_ids(db, tenant.id)
        await inbox.push_many(db, tenant.id, ids, "ai_cap_reached", msg, {"user_id": str(user_id), "month": month},
                              dedupe_prefix=f"ai_cap:{user_id}:{month}")


def enqueue_after_commit(ctx_or_list: Any, tenant_id: uuid.UUID, call_id: uuid.UUID, deep: bool = False) -> None:
    from app.workers.queue import enqueue
    hooks = ctx_or_list.extras.setdefault("after_commit", []) if hasattr(ctx_or_list, "extras") else ctx_or_list
    tid, cid = str(tenant_id), str(call_id)
    hooks.append(lambda: enqueue("analyse_call", tid, cid, deep, job_id=f"ai:{cid}:{'deep' if deep else 'std'}"))
