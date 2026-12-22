"""Startup self-heal, run once per APP_VERSION by the startup leader.

* every tenant has its system statuses/tags (new system tags added in a
  release are back-filled)
* AI model names in ``ai_model_config`` are checked against Gemini's model
  list; unknown names are disabled with an error log (only when a key exists)
* the app-version cache is invalidated
"""
from __future__ import annotations

import logging

from sqlalchemy import select

from app.config import get_settings
from app.database import admin_session
from app.models_tenancy import Tenant
from app.services.reference_data import seed_tenant_lookups

log = logging.getLogger("diala.selfheal")


async def self_heal() -> None:
    async with admin_session() as db:
        tenant_ids = list((await db.execute(select(Tenant.id))).scalars())
        for tid in tenant_ids:
            await seed_tenant_lookups(db, tid)
    log.info("self-heal: lookups verified for %d tenants", len(tenant_ids))
    if get_settings().ai_enabled:
        try:
            from app.services.ai_config import validate_all_models
            await validate_all_models()
        except Exception:  # noqa: BLE001
            log.exception("AI model validation failed")
    from app.middleware.version_gate import invalidate_minimum
    await invalidate_minimum()
