"""Amazon SNS publisher (task role credentials)."""
from __future__ import annotations

import asyncio
import logging
from functools import lru_cache
from typing import Any

import boto3

from app.config import get_settings
from app.middleware.circuit_breaker import breaker

log = logging.getLogger("diala.sns")
_cb = breaker("sns", failure_threshold=5, reset_timeout=60)


@lru_cache(maxsize=1)
def _client() -> Any:
    return boto3.client("sns", region_name=get_settings().AWS_REGION)


async def publish(topic_arn: str | None, subject: str, message: str) -> bool:
    if not topic_arn:
        log.info("sns topic not configured; skipped: %s", subject)
        return False
    if not _cb.allow():
        return False
    try:
        await asyncio.wait_for(asyncio.to_thread(
            _client().publish, TopicArn=topic_arn, Subject=subject[:99], Message=message[:200_000]), timeout=10)
    except Exception as exc:  # noqa: BLE001
        _cb.record_failure()
        log.warning("sns publish failed: %s", type(exc).__name__)
        return False
    _cb.record_success()
    return True
