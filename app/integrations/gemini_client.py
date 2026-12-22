"""The only module that talks to Google Gemini (Gemini Developer API,
``google-genai`` async client, paid-tier key from Secrets Manager).

* timeouts (GEMINI_TIMEOUT_SECONDS), retries with exponential backoff on
  429 / 5xx / timeouts, a circuit breaker
* token + cost accounting from the prices in ``ai_model_config``
* audio inline when the request stays under ~18 MB, otherwise Files API
  upload and deletion right after the response
* never logs prompts, audio or transcripts (token counts only)
Nothing else in the codebase imports the SDK.
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from dataclasses import dataclass, field
from typing import Any

from app.config import get_settings
from app.logging_config import emit_metric
from app.middleware.circuit_breaker import CircuitOpenError, breaker

log = logging.getLogger("diala.gemini")
INLINE_LIMIT_BYTES = 18 * 1024 * 1024
RETRIES = 4
_cb = breaker("gemini", failure_threshold=6, reset_timeout=60)
_client: Any = None


class GeminiUnavailable(RuntimeError):
    pass


@dataclass
class GeminiResult:
    text: str
    model: str
    tokens_in: int = 0
    audio_tokens: int = 0
    tokens_out: int = 0
    thinking_tokens: int = 0
    latency_ms: int = 0
    cost_usd: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)

    def cost_inr(self) -> float:
        return round(self.cost_usd * get_settings().USD_INR_RATE, 4)


def _sdk() -> Any:
    global _client
    if _client is None:
        s = get_settings()
        if not s.ai_enabled:
            raise GeminiUnavailable("GEMINI_API_KEY not configured")
        from google import genai
        from google.genai import types
        _client = genai.Client(api_key=s.GEMINI_API_KEY,
                               http_options=types.HttpOptions(timeout=s.GEMINI_TIMEOUT_SECONDS * 1000))
    return _client


def reset_client() -> None:
    global _client
    _client = None


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, asyncio.TimeoutError):
        return True
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    return code in (408, 429, 500, 502, 503, 504)


async def _with_retries(fn: Any, what: str) -> Any:
    if not _cb.allow():
        raise CircuitOpenError("gemini")
    timeout = get_settings().GEMINI_TIMEOUT_SECONDS + 10
    for attempt in range(RETRIES):
        try:
            res = await asyncio.wait_for(fn(), timeout=timeout)
            _cb.record_success()
            return res
        except Exception as exc:  # noqa: BLE001
            if not _retryable(exc) or attempt == RETRIES - 1:
                _cb.record_failure()
                log.warning("gemini %s failed: %s", what, type(exc).__name__)
                raise
            delay = min(30.0, (2 ** attempt) + random.random())
            log.info("gemini %s retry %d in %.1fs (%s)", what, attempt + 1, delay, type(exc).__name__)
            await asyncio.sleep(delay)
    raise RuntimeError("unreachable")


async def list_model_names() -> set[str]:
    client = _sdk()

    async def go() -> set[str]:
        names: set[str] = set()
        pager = await client.aio.models.list()
        async for m in pager:
            n = getattr(m, "name", "") or ""
            names.add(n)
            names.add(n.removeprefix("models/"))
        return names
    return await _with_retries(go, "models.list")


def _usage(resp: Any) -> tuple[int, int, int, int]:
    u = getattr(resp, "usage_metadata", None)
    if u is None:
        return 0, 0, 0, 0
    prompt = int(getattr(u, "prompt_token_count", 0) or 0)
    out = int(getattr(u, "candidates_token_count", 0) or 0)
    think = int(getattr(u, "thoughts_token_count", 0) or 0)
    audio = 0
    for d in getattr(u, "prompt_tokens_details", None) or []:
        if str(getattr(d, "modality", "")).upper().endswith("AUDIO"):
            audio += int(getattr(d, "token_count", 0) or 0)
    return prompt, audio, out, think


def price(cfg: dict[str, Any], prompt: int, audio: int, out: int, think: int) -> float:
    text_in = max(prompt - audio, 0)
    return (text_in * cfg["input_price"] + audio * cfg["audio_price"] + (out + think) * cfg["output_price"]) / 1e6


async def generate_json(cfg: dict[str, Any], *, instruction: str, prompt: str, schema: Any,
                        audio_path: str | None = None, audio_mime: str = "audio/flac") -> GeminiResult:
    """One generate_content call returning strict JSON (``response_schema``)."""
    from google.genai import types
    client = _sdk()
    contents: list[Any] = []
    uploaded = None
    if audio_path is not None:
        size = os.path.getsize(audio_path)
        if size + len(prompt.encode()) < INLINE_LIMIT_BYTES:
            with open(audio_path, "rb") as fh:
                contents.append(types.Part.from_bytes(data=fh.read(), mime_type=audio_mime))
        else:
            uploaded = await _with_retries(lambda: client.aio.files.upload(
                file=audio_path, config=types.UploadFileConfig(mime_type=audio_mime)), "files.upload")
            contents.append(uploaded)
    contents.append(prompt)
    think = cfg.get("thinking_budget")
    gen_cfg = types.GenerateContentConfig(
        system_instruction=instruction, temperature=float(cfg.get("temperature", 0.2)),
        max_output_tokens=int(cfg.get("max_tokens", 8192)), response_mime_type="application/json",
        response_schema=schema,
        thinking_config=types.ThinkingConfig(thinking_budget=int(think)) if think is not None else None)
    started = time.monotonic()
    try:
        resp = await _with_retries(lambda: client.aio.models.generate_content(
            model=cfg["model"], contents=contents, config=gen_cfg), "generate_content")
    finally:
        if uploaded is not None:
            try:
                await client.aio.files.delete(name=uploaded.name)
            except Exception:  # noqa: BLE001
                log.warning("could not delete uploaded Gemini file")
    latency = int((time.monotonic() - started) * 1000)
    prompt_t, audio_t, out_t, think_t = _usage(resp)
    cost = price(cfg, prompt_t, audio_t, out_t, think_t)
    log.info("gemini call done", extra={"extra_fields": {"model": cfg["model"], "tokens_in": prompt_t,
                                                         "audio_tokens": audio_t, "tokens_out": out_t,
                                                         "thinking_tokens": think_t, "latency_ms": latency,
                                                         "cost_usd": round(cost, 6)}})
    emit_metric("AICostUSD", round(cost, 6), "None", purpose=cfg.get("purpose", "unknown"))
    return GeminiResult(text=getattr(resp, "text", "") or "", model=cfg["model"], tokens_in=prompt_t,
                        audio_tokens=audio_t, tokens_out=out_t, thinking_tokens=think_t, latency_ms=latency,
                        cost_usd=cost)
