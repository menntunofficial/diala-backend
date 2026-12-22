from __future__ import annotations

import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.database import ping_db
from app.redis_client import ping_redis

router = APIRouter(tags=["health"])


@router.get("/healthz", include_in_schema=False)
async def healthz() -> dict:
    """Load balancer check: no dependency probes, constant time."""
    return {"ok": True}


@router.get("/health/live")
async def live() -> dict:
    return {"status": "live", "version": get_settings().APP_VERSION}


async def _check(coro) -> str:  # noqa: ANN001
    try:
        await asyncio.wait_for(coro, timeout=3)
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return f"fail: {type(exc).__name__}"


@router.get("/health/ready")
async def ready() -> JSONResponse:
    from app.workers.queue import get_pool, inline

    async def arq_ping() -> None:
        if inline():
            return
        pool = await get_pool()
        await pool.ping()

    db, rd, arq = await asyncio.gather(_check(ping_db()), _check(ping_redis()), _check(arq_ping()))
    checks = {"database": db, "redis": rd, "arq_pool": arq}
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse(status_code=200 if ok else 503,
                        content={"status": "ready" if ok else "not_ready", "checks": checks,
                                 "version": get_settings().APP_VERSION})
