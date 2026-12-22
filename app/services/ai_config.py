"""AI model configuration from ``ai_model_config`` (editable by super admin,
cached 60 s) and model-name validation against Gemini's models list."""
from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select

from app.config import get_settings
from app.database import admin_session
from app.models_calls import AIModelConfig
from app.redis_client import get_redis, key, safe
from app.utils.time import utcnow

log = logging.getLogger("diala.ai.config")


async def get_config(purpose: str) -> dict[str, Any] | None:
    cached = await safe(get_redis().get(key("ai_cfg", purpose)), None)
    if cached:
        return json.loads(cached)
    async with admin_session() as db:
        m = (await db.execute(select(AIModelConfig).where(AIModelConfig.purpose == purpose))).scalars().first()
    if m is None:
        return None
    cfg = {"purpose": m.purpose, "provider": m.provider, "model": m.model, "temperature": float(m.temperature),
           "max_tokens": m.max_tokens, "thinking_budget": m.thinking_budget, "enabled": m.enabled,
           "input_price": float(m.input_price_per_m_usd), "audio_price": float(m.audio_input_price_per_m_usd),
           "output_price": float(m.output_price_per_m_usd)}
    await safe(get_redis().set(key("ai_cfg", purpose), json.dumps(cfg), ex=60))
    return cfg


async def invalidate_cache() -> None:
    r = get_redis()
    for p in ("call_analysis", "call_analysis_deep", "coaching"):
        await safe(r.delete(key("ai_cfg", p)))


async def check_model_exists(model: str) -> bool | None:
    """True/False when it can be checked, None when no API key is configured."""
    if not get_settings().ai_enabled:
        return None
    from app.integrations.gemini_client import list_model_names
    names = await list_model_names()
    return model in names or f"models/{model}" in names


async def validate_all_models() -> dict[str, bool | None]:
    out: dict[str, bool | None] = {}
    async with admin_session() as db:
        rows = (await db.execute(select(AIModelConfig))).scalars().all()
        for m in rows:
            ok = await check_model_exists(m.model)
            out[m.purpose] = ok
            if ok:
                m.validated_at = utcnow()
            elif ok is False:
                log.error("AI model %s for %s is not available; disabling this purpose", m.model, m.purpose)
                m.enabled = False
    await invalidate_cache()
    return out
