"""Cluster-wide startup leader: exactly one process per APP_VERSION performs
self-heal / seed work at boot. Fail-open: if Redis is down this process runs
the (idempotent) work itself."""
from __future__ import annotations

import logging
from typing import Awaitable, Callable

from app.config import get_settings
from app.redis_client import get_redis, lkey

log = logging.getLogger("diala.startup")


async def run_startup_once(fn: Callable[[], Awaitable[None]]) -> bool:
    version = get_settings().APP_VERSION
    try:
        won = bool(await get_redis().set(lkey("startup", version), "1", nx=True, ex=600))
    except Exception as exc:  # noqa: BLE001
        log.warning("startup leader check failed (%s); running startup work fail-open", type(exc).__name__)
        won = True
    if not won:
        return False
    try:
        await fn()
    except Exception:  # noqa: BLE001
        log.exception("startup self-heal failed")
    return True
