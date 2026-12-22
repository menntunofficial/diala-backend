"""Minimum Android app version gate.

Every ``/api/v1/app/*`` request (and Android login) must carry
``X-App-Version`` (integer versionCode). Below the minimum ->
``426 app_update_required`` with the minimum and where to get the update.
Minimum = max(MIN_ANDROID_APP_VERSION env, newest published release's
``min_supported``), cached in Redis for 60 s.
"""
from __future__ import annotations

from sqlalchemy import func, select

from app.config import get_settings
from app.middleware.asgi_base import ASGIApp, Receive, Scope, Send, error_body, header, send_json
from app.redis_client import get_redis, key, safe

EXEMPT = ("/api/v1/auth/app/version-check",)


async def minimum_version() -> int:
    cached = await safe(get_redis().get(key("app_min_version")), None)
    if cached:
        return int(cached)
    from app.database import admin_session
    from app.models_tenancy import AppRelease
    floor = get_settings().MIN_ANDROID_APP_VERSION
    try:
        async with admin_session() as db:
            rel_min = (await db.execute(select(func.max(AppRelease.min_supported))
                                        .where(AppRelease.published.is_(True)))).scalar()
    except Exception:  # noqa: BLE001
        rel_min = None
    value = max(floor, rel_min or 0)
    await safe(get_redis().set(key("app_min_version"), value, ex=60))
    return value


async def invalidate_minimum() -> None:
    await safe(get_redis().delete(key("app_min_version")))


class VersionGateMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        is_app = path.startswith("/api/v1/app/") or (path == "/api/v1/auth/login" and header(scope, b"x-device-id"))
        if not is_app or path.startswith(EXEMPT) or scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return
        raw = header(scope, b"x-app-version") or ""
        minimum = await minimum_version()
        if not raw.isdigit() or int(raw) < minimum:
            await send_json(send, 426, error_body("app_update_required", "Please update the Diala app to continue",
                                                  {"min_version": minimum,
                                                   "version_check": "/api/v1/auth/app/version-check"}))
            return
        await self.app(scope, receive, send)
