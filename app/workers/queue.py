"""Enqueue arq jobs. Every gunicorn worker keeps its own arq pool.

Job ids make enqueueing idempotent (arq refuses a second job with the same id
while the first is queued/running or its result is kept). ``ARQ_INLINE=true``
(tests, local scripts) runs the job function in-process instead.
"""
from __future__ import annotations

import logging
import os
from typing import Any

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings

from app.config import get_settings

log = logging.getLogger("diala.queue")
QUEUE_NAME = "diala:queue"
_pool: ArqRedis | None = None


def redis_settings() -> RedisSettings:
    s = get_settings()
    rs = RedisSettings.from_dsn(s.redis_url)
    rs.conn_timeout = 5
    rs.conn_retries = 3
    return rs


async def get_pool() -> ArqRedis:
    global _pool
    if _pool is None:
        _pool = await create_pool(redis_settings(), default_queue_name=QUEUE_NAME)
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.aclose()
    _pool = None


def inline() -> bool:
    return os.environ.get("ARQ_INLINE", "false").lower() == "true"


async def enqueue(function: str, *args: Any, job_id: str | None = None, defer_by: float | None = None,
                  **kwargs: Any) -> str | None:
    if inline():
        from app.workers.tasks import FUNCTIONS_BY_NAME
        await FUNCTIONS_BY_NAME[function]({"inline": True}, *args, **kwargs)
        return job_id or function
    pool = await get_pool()
    job = await pool.enqueue_job(function, *args, _job_id=job_id, _defer_by=defer_by, **kwargs)
    if job is None:
        log.info("job %s already queued (id=%s)", function, job_id)
        return None
    return job.job_id


async def queue_depth() -> int:
    pool = await get_pool()
    return int(await pool.zcard(QUEUE_NAME))
