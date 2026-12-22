"""Cron job bodies. Called by the scheduler through ``cron_lock.run_once``
(exactly once per slot across replicas). Each iterates tenants and works in
the tenant's own timezone; per-tenant failures are isolated and counted.
"""
from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable

from sqlalchemy import select

from app.bootstrap.schedulers import TENANT_DAILY, resolve
from app.database import admin_session, tenant_session
from app.enums import TenantStatus
from app.logging_config import emit_metric
from app.models_tenancy import Tenant
from app.redis_client import get_redis, lkey, safe
from app.services import watchers
from app.utils.time import local_now, local_today, parse_hhmm, utcnow, working_window

log = logging.getLogger("diala.crons")
LIVE = (TenantStatus.trial, TenantStatus.active, TenantStatus.past_due)


async def live_tenants(include_suspended: bool = False) -> list[uuid.UUID]:
    statuses = list(LIVE) + ([TenantStatus.suspended] if include_suspended else [])
    async with admin_session() as db:
        return list((await db.execute(select(Tenant.id).where(Tenant.status.in_(statuses)))).scalars())


async def for_each_tenant(job: str, fn: Callable[[Any, Tenant], Awaitable[Any]]) -> dict[str, Any]:
    done, failed = 0, 0
    for tid in await live_tenants():
        try:
            async with tenant_session(tid) as db:
                tenant = await db.get(Tenant, tid)
                await fn(db, tenant)
            done += 1
        except Exception:  # noqa: BLE001
            failed += 1
            log.exception("%s failed for tenant %s", job, tid)
            from app.services.ops_alerts import record_job_failure
            await record_job_failure(job)
    emit_metric("CronTenants", done, job=job)
    return {"tenants": done, "failed": failed}


# ---------------------------------------------------------------- intervals
async def process_pending_calls() -> dict[str, int]:
    """Safety net: synced calls whose processing job was lost or coalesced."""
    from datetime import timedelta as _td

    from app.models_calls import Call
    from app.services.ingestion import process_user_calls
    async with admin_session() as db:
        pairs = (await db.execute(select(Call.tenant_id, Call.user_id).where(
            Call.processed_at.is_(None), Call.created_at < utcnow() - _td(minutes=1)).distinct())).all()
    n = 0
    for tid, uid in pairs:
        try:
            n += await process_user_calls(tid, uid)
        except Exception:  # noqa: BLE001
            log.exception("processing pending calls failed for %s", uid)
    return {"users": len(pairs), "calls": n}


async def recording_missing_check() -> Any:
    return await for_each_tenant("recording_missing_check", watchers.recording_missing_check)


async def heartbeat_watch() -> Any:
    return await for_each_tenant("heartbeat_watch", watchers.heartbeat_watch)


async def missed_call_watch() -> Any:
    return await for_each_tenant("missed_call_watch", watchers.missed_call_watch)


async def followup_status() -> Any:
    from app.services.work import mark_overdue
    return await for_each_tenant("followup_status", mark_overdue)


async def idle_watch() -> Any:
    return await for_each_tenant("idle_watch", watchers.idle_watch)


async def speed_to_lead_watch() -> Any:
    return await for_each_tenant("speed_to_lead_watch", watchers.speed_to_lead_watch)


async def rollup_metrics_today() -> Any:
    from app.services.metrics import rollup_day

    async def run(db: Any, t: Tenant) -> None:
        await rollup_day(db, t, local_today(t.timezone))
    return await for_each_tenant("rollup_metrics_today", run)


# ------------------------------------------------------ per-tenant dailies
def due_local(job_key: str, hhmm: str, weekday: int | None, tenant: Tenant, now: datetime) -> date | None:
    """Local date this job is due for, if its local time has passed today."""
    ln = local_now(tenant.timezone, now)
    d = ln.date()
    if weekday is not None and d.weekday() != weekday:
        return None
    if hhmm == "@end":
        win = working_window(d, tenant.timezone, tenant.working_hours)
        if win is None or now < win[1]:
            return None
        return d
    from app.services.tenant_settings import effective
    times = effective(tenant.settings).get("report_times", {})
    hhmm = times.get(job_key, hhmm)
    if ln.time() >= parse_hhmm(hhmm):
        # do not run very late catch-ups of morning items in the evening
        if job_key.startswith("morning") and ln.hour >= 14:
            return None
        return d
    return None


async def tenant_daily_dispatch(now: datetime | None = None) -> dict[str, int]:
    """Every 5 min: start each tenant's daily jobs whose local time has passed
    and that have not completed for that local date."""
    now = now or utcnow()
    started = 0
    async with admin_session() as db:
        tenants = (await db.execute(select(Tenant).where(Tenant.status.in_(LIVE)))).scalars().all()
    for t in tenants:
        for job_key, hhmm, weekday, _ in TENANT_DAILY:
            d = due_local(job_key, hhmm, weekday, t, now)
            if d is None:
                continue
            done_key = lkey("tjob:done", job_key, t.id, d)
            if await safe(get_redis().exists(done_key), 1):
                continue
            await run_tenant_job(t.id, job_key, d.isoformat())
            started += 1
    return {"started": started}


async def run_tenant_job(tenant_id: uuid.UUID, job_key: str, local_date: str) -> Any:
    """Once per tenant per local date (Redis lock while running + done marker)."""
    r = get_redis()
    run_key = lkey("tjob:run", job_key, tenant_id, local_date)
    done_key = lkey("tjob:done", job_key, tenant_id, local_date)
    if await safe(r.exists(done_key), 1):
        return None
    if not await safe(r.set(run_key, "1", nx=True, ex=1800), False):
        return None
    target = next(t for k, _, _, t in TENANT_DAILY if k == job_key)
    try:
        result = await resolve(target)(tenant_id, date.fromisoformat(local_date))  # type: ignore[call-arg]
        await safe(r.set(done_key, "1", ex=3 * 86400))
        return result
    except Exception:  # noqa: BLE001
        log.exception("tenant job %s failed for %s", job_key, tenant_id)
        from app.services.ops_alerts import record_job_failure
        await record_job_failure(job_key)
        return None
    finally:
        await safe(r.delete(run_key))


async def _with(tenant_id: uuid.UUID, fn: Callable[[Any, Tenant], Awaitable[Any]]) -> Any:
    async with tenant_session(tenant_id) as db:
        t = await db.get(Tenant, tenant_id)
        return await fn(db, t)  # type: ignore[arg-type]


async def t_rollup_finalise(tenant_id: uuid.UUID, d: date) -> Any:
    from app.services.metrics import rollup_day
    yday = d - timedelta(days=1)

    async def run(db: Any, t: Tenant) -> Any:
        await watchers.missed_call_watch(db, t)  # marks yesterday's unreturned missed calls
        return await rollup_day(db, t, yday, finalise=True)
    return await _with(tenant_id, run)


async def t_badges(tenant_id: uuid.UUID, d: date) -> Any:
    return await _with(tenant_id, lambda db, t: watchers.badges(db, t))


async def t_auto_reassign(tenant_id: uuid.UUID, d: date) -> Any:
    return await _with(tenant_id, lambda db, t: watchers.auto_reassign(db, t))


async def t_best_time_refresh(tenant_id: uuid.UUID, d: date) -> Any:
    return await _with(tenant_id, lambda db, t: watchers.best_time_refresh(db, t))


async def t_weekly_coaching(tenant_id: uuid.UUID, d: date) -> Any:
    from app.services.coaching import weekly_coaching
    return await weekly_coaching(tenant_id, d)


async def t_listen_list(tenant_id: uuid.UUID, d: date) -> Any:
    from app.services.coaching import build_listen_lists
    return await build_listen_lists(tenant_id, d)


async def t_morning_plan(tenant_id: uuid.UUID, d: date) -> Any:
    from app.services.reports import generate_for_tenant
    return await generate_for_tenant(tenant_id, "morning_plan", d)


async def t_morning_brief_manager(tenant_id: uuid.UUID, d: date) -> Any:
    from app.services.reports import generate_for_tenant
    return await generate_for_tenant(tenant_id, "morning_brief_manager", d)


async def t_morning_brief_owner(tenant_id: uuid.UUID, d: date) -> Any:
    from app.services.reports import generate_for_tenant
    return await generate_for_tenant(tenant_id, "morning_brief_owner", d)


async def t_weekly_summary(tenant_id: uuid.UUID, d: date) -> Any:
    from app.services.reports import generate_for_tenant
    return await generate_for_tenant(tenant_id, "weekly_summary", d)


async def t_evening_summary(tenant_id: uuid.UUID, d: date) -> Any:
    from app.services.reports import generate_for_tenant
    return await generate_for_tenant(tenant_id, "evening_summary", d)


async def t_evening_report_manager(tenant_id: uuid.UUID, d: date) -> Any:
    from app.services.reports import generate_for_tenant
    return await generate_for_tenant(tenant_id, "evening_report_manager", d)


async def t_evening_report_owner(tenant_id: uuid.UUID, d: date) -> Any:
    from app.services.reports import generate_for_tenant
    return await generate_for_tenant(tenant_id, "evening_report_owner", d)


# ------------------------------------------------------------- platform jobs
async def usage_rollup() -> Any:
    from app.services.usage import usage_rollup as run
    return await run()


async def tenant_health() -> Any:
    from app.services.usage import tenant_health as run
    return await run()


async def retention() -> Any:
    from app.services.retention import run_retention
    return await run_retention()


async def subscription_reminders() -> Any:
    from app.services.digest import subscription_reminders as run
    return await run()


async def super_admin_digest() -> Any:
    from app.services.digest import send_digest
    return await send_digest()


async def ops_alert_digest() -> Any:
    from app.services.digest import ops_alert_digest as run
    return await run()
