"""arq task functions. Every task is idempotent: it re-reads state from the
database and uses unique constraints / status checks, so retries and
duplicate deliveries are harmless. Enqueue with deterministic job ids."""
from __future__ import annotations

import logging
import uuid
from typing import Any

from app.database import admin_session, db_retry, tenant_session
from app.logging_config import emit_metric

log = logging.getLogger("diala.tasks")


async def _fail(job: str, exc: BaseException) -> None:
    emit_metric("JobFailures", 1, job=job)
    from app.services.ops_alerts import record_job_failure
    await record_job_failure(job)
    log.exception("job %s failed: %s", job, type(exc).__name__)


@db_retry()
async def bulk_reassign(ctx: dict, tenant_id: str, from_user: str, to_user: str, actor_id: str | None) -> dict:
    from app.services.assignment import reassign_all
    async with tenant_session(tenant_id) as db:
        return await reassign_all(db, uuid.UUID(tenant_id), uuid.UUID(from_user), uuid.UUID(to_user),
                                  uuid.UUID(actor_id) if actor_id else None)


async def process_calls(ctx: dict, tenant_id: str, user_id: str) -> int:
    from app.services.ingestion import process_user_calls
    try:
        return await process_user_calls(uuid.UUID(tenant_id), uuid.UUID(user_id))
    except Exception as exc:
        await _fail("process_calls", exc)
        raise


async def analyse_call(ctx: dict, tenant_id: str, call_id: str, deep: bool = False) -> dict:
    from app.services.ai_pipeline import analyse_call as run
    try:
        return await run(uuid.UUID(tenant_id), uuid.UUID(call_id), deep=deep)
    except Exception as exc:
        await _fail("analyse_call", exc)
        raise


async def generate_transcript(ctx: dict, tenant_id: str, call_id: str) -> dict:
    from app.services.ai_pipeline import analyse_call as run
    try:
        return await run(uuid.UUID(tenant_id), uuid.UUID(call_id), deep=True, reason="transcript_requested")
    except Exception as exc:
        await _fail("generate_transcript", exc)
        raise


async def lead_import(ctx: dict, tenant_id: str, job_id: str) -> dict:
    from app.services.lead_import import run_import
    try:
        return await run_import(uuid.UUID(tenant_id), uuid.UUID(job_id))
    except Exception as exc:
        await _fail("lead_import", exc)
        raise


async def export_job(ctx: dict, tenant_id: str, job_id: str) -> dict:
    from app.services.exports import run_export
    try:
        return await run_export(uuid.UUID(tenant_id), uuid.UUID(job_id))
    except Exception as exc:
        await _fail("export_job", exc)
        raise


async def tenant_daily_job(ctx: dict, tenant_id: str, job_key: str, local_date: str) -> Any:
    from app.workers.crons import run_tenant_job
    return await run_tenant_job(uuid.UUID(tenant_id), job_key, local_date)


async def recompute_metrics(ctx: dict, tenant_id: str, local_date: str) -> None:
    from datetime import date
    from app.services.metrics import rollup_tenant_day
    await rollup_tenant_day(uuid.UUID(tenant_id), date.fromisoformat(local_date))


FUNCTIONS = [bulk_reassign, process_calls, analyse_call, generate_transcript, lead_import, export_job, tenant_daily_job,
             recompute_metrics]
FUNCTIONS_BY_NAME = {f.__name__: f for f in FUNCTIONS}


class WorkerSettings:
    functions = FUNCTIONS
    max_jobs = 4                 # small Fargate tasks; AI jobs are I/O bound
    job_timeout = 900
    keep_result = 3600           # also keeps job ids reserved -> no duplicate enqueue
    max_tries = 3


_ = admin_session  # re-exported for tasks that need cross-tenant access
