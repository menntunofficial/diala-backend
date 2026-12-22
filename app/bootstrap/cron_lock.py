"""Cluster-wide once-only lock for cron runs.

Every replica runs its own scheduler; before a job body executes it must win
``SET cron:once:{job_key}:{time_bucket} NX EX``. The bucket is the scheduled
slot (``floor(now / period)``) so a run scheduled at 09:00 on two replicas maps
to the same key and executes exactly once. If Redis is unreachable the run is
skipped (fail closed) - jobs are idempotent and the next slot catches up.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable

from app.logging_config import emit_metric
from app.redis_client import get_redis, lkey

log = logging.getLogger("diala.cron")


def time_bucket(period_seconds: int, now: float | None = None) -> int:
    now = time.time() if now is None else now
    return int(now // period_seconds)


async def acquire_once(job_key: str, bucket: int, ttl: int) -> bool:
    try:
        return bool(await get_redis().set(lkey("cron:once", job_key, bucket), "1", nx=True, ex=max(ttl, 60)))
    except Exception as exc:  # noqa: BLE001
        log.warning("cron lock unavailable for %s: %s (skipping run)", job_key, type(exc).__name__)
        return False


async def run_once(job_key: str, period_seconds: int, fn: Callable[[], Awaitable[Any]],
                   now: float | None = None) -> bool:
    """Run ``fn`` if this replica wins the slot. Returns True when it ran."""
    bucket = time_bucket(period_seconds, now)
    if not await acquire_once(job_key, bucket, ttl=period_seconds * 2):
        return False
    started = time.monotonic()
    try:
        await fn()
        emit_metric("CronRun", 1, job=job_key)
    except Exception:
        emit_metric("JobFailures", 1, job=job_key)
        log.exception("cron job %s failed", job_key)
        from app.services.ops_alerts import record_job_failure
        await record_job_failure(job_key)
        return True
    finally:
        log.info("cron %s finished in %.2fs", job_key, time.monotonic() - started)
    return True
