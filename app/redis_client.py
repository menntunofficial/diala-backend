"""Redis (ElastiCache, TLS + AUTH) client with pooling, retry, circuit breaker
and graceful degradation.

* ``get_redis()`` – shared ``redis.asyncio.Redis`` built from one pool.
* ``key(*parts)`` – namespaced cache key ``diala:{CACHE_NAMESPACE|v{APP_VERSION}}:...``
  so a deploy with a new version never reads stale cache shapes.
  Locks/counters that must survive deploys use ``lkey`` (no version).
* ``safe(coro, default)`` – run a Redis op; on failure/open circuit return the
  default instead of failing the request (cache and counters are optional).
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, TypeVar

import redis.asyncio as aioredis
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff
from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError

from app.config import get_settings
from app.middleware.circuit_breaker import CircuitOpenError, breaker

log = logging.getLogger("diala.redis")
T = TypeVar("T")

_client: aioredis.Redis | None = None
_cb = breaker("redis", failure_threshold=5, reset_timeout=15)


def get_redis() -> aioredis.Redis:
    global _client
    if _client is None:
        s = get_settings()
        pool = aioredis.BlockingConnectionPool.from_url(
            s.redis_url,
            max_connections=s.REDIS_MAX_CONNECTIONS,
            timeout=5,
            socket_timeout=5,
            socket_connect_timeout=5,
            health_check_interval=30,
            decode_responses=True,
            retry=Retry(ExponentialBackoff(cap=1.0, base=0.05), 3),
            retry_on_error=[RedisConnectionError, RedisTimeoutError],
        )
        _client = aioredis.Redis(connection_pool=pool)
    return _client


async def close_redis() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        await _client.connection_pool.disconnect()
    _client = None


def key(*parts: Any) -> str:
    return "diala:" + get_settings().cache_ns + ":" + ":".join(str(p) for p in parts)


def lkey(*parts: Any) -> str:
    """Version-independent key (locks, idempotency, rate limits)."""
    return "diala:" + ":".join(str(p) for p in parts)


async def safe(op: Awaitable[T], default: Any = None) -> T | Any:
    """Await a Redis op with graceful degradation."""
    if not _cb.allow():
        if hasattr(op, "close"):
            op.close()  # type: ignore[union-attr]
        return default
    try:
        result = await op
    except (RedisConnectionError, RedisTimeoutError, OSError, CircuitOpenError) as exc:
        _cb.record_failure()
        log.warning("redis degraded: %s", type(exc).__name__)
        return default
    _cb.record_success()
    return result


async def ping_redis() -> bool:
    return bool(await get_redis().ping())


_DOWN = object()


async def cached_bytes(cache_key: str, ttl: int, builder: "Any", wait_seconds: float = 10.0) -> bytes:
    """Like ``cached_json`` but returns the serialised JSON bytes so cache hits
    skip validation and serialisation entirely."""
    import asyncio
    import orjson
    r = get_redis()
    rb = await safe(r.get(cache_key), None)
    if rb:
        return rb.encode() if isinstance(rb, str) else rb
    got = await safe(r.set(cache_key + ":lock", "1", nx=True, ex=30), _DOWN)
    if got is _DOWN or got:
        try:
            raw = orjson.dumps(await builder(), default=str)
            await safe(r.set(cache_key, raw.decode(), ex=ttl))
            return raw
        finally:
            if got is not _DOWN:
                await safe(r.delete(cache_key + ":lock"))
    deadline = asyncio.get_running_loop().time() + wait_seconds
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.03)
        rb = await safe(r.get(cache_key), None)
        if rb:
            return rb.encode() if isinstance(rb, str) else rb
    return orjson.dumps(await builder(), default=str)


async def cached_json(cache_key: str, ttl: int, builder: "Any", wait_seconds: float = 10.0) -> Any:
    """Read-through cache with single-flight: one caller computes, concurrent
    callers wait for its result instead of all hitting the database."""
    import asyncio
    import json as _json
    r = get_redis()
    hit = await safe(r.get(cache_key), None)
    if hit:
        return _json.loads(hit)
    got = await safe(r.set(cache_key + ":lock", "1", nx=True, ex=30), _DOWN)
    if got is _DOWN or got:
        try:
            data = await builder()
            await safe(r.set(cache_key, _json.dumps(data, default=str), ex=ttl))
            return data
        finally:
            if got is not _DOWN:
                await safe(r.delete(cache_key + ":lock"))
    deadline = asyncio.get_running_loop().time() + wait_seconds
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.05)
        hit = await safe(r.get(cache_key), None)
        if hit:
            return _json.loads(hit)
    return await builder()
