"""Ops alerts to SNS topics: errors, billing, tenants, devices, daily-digest.

Non-blocking (scheduled as background tasks) and rate-limited per
(topic, dedupe key) through Redis so an error storm sends one e-mail per
window. Failed-job counters feed the hourly ops digest.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Literal

from app.config import get_settings
from app.integrations import sns_client
from app.redis_client import get_redis, lkey, safe

log = logging.getLogger("diala.ops")
Topic = Literal["errors", "billing", "tenants", "devices", "daily_digest"]
_pending: set[asyncio.Task] = set()


def _arn(topic: Topic) -> str | None:
    s = get_settings()
    return {"errors": s.SNS_TOPIC_ERRORS, "billing": s.SNS_TOPIC_BILLING, "tenants": s.SNS_TOPIC_TENANTS,
            "devices": s.SNS_TOPIC_DEVICES, "daily_digest": s.SNS_TOPIC_DAILY_DIGEST}[topic]


async def send(topic: Topic, subject: str, message: str, *, dedupe_key: str | None = None,
               window_seconds: int = 900) -> bool:
    """Publish now (awaitable). Returns False when rate-limited or not sent."""
    if dedupe_key:
        ok = await safe(get_redis().set(lkey("ops", topic, dedupe_key), "1", nx=True, ex=window_seconds), True)
        if not ok:
            return False
    env = get_settings().APP_ENV
    return await sns_client.publish(_arn(topic), f"[Diala {env}] {subject}", message)


def notify(topic: Topic, subject: str, message: str, *, dedupe_key: str | None = None,
           window_seconds: int = 900) -> None:
    """Fire-and-forget publish that never blocks or raises into the caller."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(send(topic, subject, message, dedupe_key=dedupe_key, window_seconds=window_seconds))
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def record_job_failure(job: str) -> None:
    r = get_redis()
    await safe(r.hincrby(lkey("ops", "job_failures"), job, 1))
    await safe(r.expire(lkey("ops", "job_failures"), 7200))
    count = await safe(r.hget(lkey("ops", "job_failures"), job), 0)
    if count and int(count) >= 5:
        notify("errors", f"Job failure spike: {job}", f"{job} failed {count} times in the last hour.",
               dedupe_key=f"spike:{job}", window_seconds=3600)


async def record_error(exc_type: str, where: str) -> None:
    await safe(get_redis().hincrby(lkey("ops", "errors"), f"{exc_type}@{where}", 1))
    await safe(get_redis().expire(lkey("ops", "errors"), 7200))
    notify("errors", f"Unhandled error: {exc_type}", f"{exc_type} at {where}. See CloudWatch logs.",
           dedupe_key=f"err:{exc_type}:{where}", window_seconds=900)


async def pop_hourly_counters() -> tuple[dict[str, str], dict[str, str]]:
    r = get_redis()
    pipe = r.pipeline()
    pipe.hgetall(lkey("ops", "job_failures"))
    pipe.hgetall(lkey("ops", "errors"))
    pipe.delete(lkey("ops", "job_failures"), lkey("ops", "errors"))
    res = await safe(pipe.execute(), [{}, {}, 0])
    return res[0] or {}, res[1] or {}
