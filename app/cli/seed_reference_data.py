"""Re-apply reference data (idempotent): plans, AI model defaults, supported
device models, and per-tenant system statuses/tags.

    python -m app.cli.seed_reference_data
"""
from __future__ import annotations

import asyncio
import sys
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.database import admin_session, dispose_engine
from app.logging_config import configure_logging
from app.models_calls import AIModelConfig
from app.models_tenancy import PlanConfig, SupportedDeviceModel, Tenant
from app.services.reference_data import seed_tenant_lookups
from migrations._initial_support import AI_MODELS, DEVICE_MODELS, PLANS


async def seed() -> dict[str, int]:
    async with admin_session() as db:
        for p in PLANS:
            await db.execute(insert(PlanConfig).values(**{**p, "price_per_seat_inr": Decimal(str(
                p["price_per_seat_inr"])), "active": True}).on_conflict_do_nothing(index_elements=["code"]))
        for m in AI_MODELS:
            vals = {k: (Decimal(str(v)) if isinstance(v, float) else v) for k, v in m.items()}
            await db.execute(insert(AIModelConfig).values(**vals, enabled=True)
                             .on_conflict_do_nothing(index_elements=["purpose"]))
        for d in DEVICE_MODELS:
            await db.execute(insert(SupportedDeviceModel).values(
                manufacturer=d["manufacturer"], model=d["model"], recording_paths=d["recording_paths"],
                filename_patterns=d["filename_patterns"], notes=d["notes"],
                is_supported=d.get("is_supported", True)).on_conflict_do_nothing(
                index_elements=["manufacturer", "model"]))
        tids = list((await db.execute(select(Tenant.id))).scalars())
        for tid in tids:
            await seed_tenant_lookups(db, tid)
    return {"plans": len(PLANS), "ai_models": len(AI_MODELS), "device_models": len(DEVICE_MODELS),
            "tenants": len(tids)}


async def main() -> int:
    configure_logging()
    try:
        print("seeded:", await seed())
    finally:
        await dispose_engine()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
