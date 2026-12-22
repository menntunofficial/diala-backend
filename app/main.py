"""Diala API application factory."""
from __future__ import annotations

import asyncio
import importlib
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import ORJSONResponse

from app.config import get_settings, warn_disabled_features
from app.errors import install_handlers
from app.logging_config import configure_logging
from app.middleware.idempotency import IdempotencyMiddleware
from app.middleware.rate_limiter import RateLimitMiddleware
from app.middleware.request_context import RequestContextMiddleware
from app.middleware.version_gate import VersionGateMiddleware

log = logging.getLogger("diala.main")

ROUTERS = [
    "app.routes.health",
    "app.routes.auth",
    "app.routes.admin",
    "app.routes.org_users",
    "app.routes.org_settings",
    "app.routes.leads",
    "app.routes.webhooks",
    "app.routes.app_android",
    "app.routes.app_work",
    "app.routes.org_misc",
    "app.routes.dashboard",
    "app.routes.calls",
    "app.routes.reports",
]

OPENAPI_TAGS = [
    {"name": "health", "description": "Load balancer and readiness checks"},
    {"name": "auth", "description": "Login, tokens, 2FA, passwords, device registration"},
    {"name": "super-admin", "description": "Menntun console: tenants, plans, subscriptions, fleet, releases"},
    {"name": "org-users", "description": "Client admin / manager: users, teams, devices, leave"},
    {"name": "org-settings", "description": "Tenant settings, lookups, targets, commission, keys"},
    {"name": "dashboard", "description": "Owner and manager dashboards (global filters)"},
    {"name": "leads", "description": "Leads, import, assignment, timeline, search, shared customers"},
    {"name": "calls", "description": "Calls, recordings, transcripts"},
    {"name": "org", "description": "Alerts, notes, inbox, exports, audit, subscription, exit"},
    {"name": "reports", "description": "Diala's Morning Brief / Evening Report / Weekly Summary"},
    {"name": "android", "description": "Telecaller Android app: ingestion, My Day, leads, calendar, me"},
    {"name": "webhooks", "description": "Lead-capture API for websites and portals"},
]


async def _startup_work() -> None:
    from app.services.bootstrap_tasks import self_heal
    await self_heal()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    warn_disabled_features(settings)
    if settings.RUN_MIGRATIONS_ON_STARTUP:
        from app.cli.migrate import run as run_migrate
        await asyncio.to_thread(run_migrate, ["upgrade", "head"])
    from app.bootstrap.startup_leader import run_startup_once
    try:
        await run_startup_once(_startup_work)
    except Exception:  # noqa: BLE001
        log.exception("startup work failed")
    workers = []
    if settings.ENABLE_BACKGROUND:
        from app.bootstrap.arq_worker_leader import ArqWorkerLeader
        from app.bootstrap.scheduler_leader import SchedulerLeader
        workers = [ArqWorkerLeader(), SchedulerLeader()]
        for w in workers:
            w.start()
    app.state.background = workers
    log.info("diala api started", extra={"extra_fields": {"version": settings.APP_VERSION,
                                                          "env": settings.APP_ENV}})
    try:
        yield
    finally:
        for w in workers:
            await w.stop()
        from app.database import dispose_engine
        from app.redis_client import close_redis
        from app.workers.queue import close_pool
        await close_pool()
        await close_redis()
        await dispose_engine()


def create_app() -> FastAPI:
    configure_logging()
    settings = get_settings()
    app = FastAPI(
        title="Diala API",
        version=settings.APP_VERSION,
        description="Diala, your team's AI: telecalling tracking, Diala AI call insights, dashboards and reports.",
        openapi_tags=OPENAPI_TAGS,
        default_response_class=ORJSONResponse,
        lifespan=lifespan,
        docs_url="/api/docs" if settings.APP_ENV != "production" else None,
        openapi_url="/api/openapi.json",
    )
    install_handlers(app)
    # order: last added = outermost
    app.add_middleware(IdempotencyMiddleware)
    app.add_middleware(VersionGateMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(CORSMiddleware, allow_origins=settings.CORS_ORIGINS or [], allow_credentials=True,
                       allow_methods=["*"], allow_headers=["*"],
                       expose_headers=["X-Request-Id", "Idempotent-Replay", "Retry-After"])
    app.add_middleware(RequestContextMiddleware, timeout_seconds=settings.REQUEST_TIMEOUT_SECONDS)
    from app import openapi_examples
    if openapi_examples.recording_enabled():
        app.add_middleware(openapi_examples.ExampleRecorder)
    for mod_name in ROUTERS:
        mod = importlib.import_module(mod_name)
        prefix = "" if mod_name.endswith(".health") else "/api/v1"
        app.include_router(mod.router, prefix=prefix)
    openapi_examples.install(app)
    return app


app = create_app()  # gunicorn: app.main:app
