"""Redis fixed-window rate limiter (pure ASGI).

* login: 10 / minute / IP
* Android sync, recordings, heartbeat: 600 / minute / user (batches)
* lead-capture webhook: 300 / minute / key
* everything else: 120 / minute / user (IP when anonymous)
Fails open if Redis is unavailable.
"""
from __future__ import annotations

import os
import time

from app.middleware.asgi_base import ASGIApp, Receive, Scope, Send, claims, client_ip, error_body, send_json
from app.redis_client import get_redis, lkey, safe


def _limits() -> dict[str, int]:
    return {
        "login": int(os.environ.get("RATE_LIMIT_LOGIN_PER_MIN", 10)),
        "sync": int(os.environ.get("RATE_LIMIT_SYNC_PER_MIN", 600)),
        "webhook": int(os.environ.get("RATE_LIMIT_WEBHOOK_PER_MIN", 300)),
        "general": int(os.environ.get("RATE_LIMIT_GENERAL_PER_MIN", 120)),
    }


SYNC_PREFIXES = ("/api/v1/app/calls/sync", "/api/v1/app/recordings", "/api/v1/app/heartbeat")


def classify(scope: Scope) -> tuple[str, str]:
    path = scope.get("path", "")
    ip = client_ip(scope)
    if path == "/api/v1/auth/login":
        return "login", f"ip:{ip}"
    if path.startswith("/api/v1/webhooks/leads/"):
        return "webhook", "key:" + path.rsplit("/", 1)[-1][:16]
    c = claims(scope)
    who = f"u:{c['sub']}" if c else f"ip:{ip}"
    if path.startswith(SYNC_PREFIXES):
        return "sync", who
    return "general", who


class RateLimitMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (scope["type"] != "http" or not scope.get("path", "").startswith("/api/")
                or scope.get("method") == "OPTIONS"
                or os.environ.get("RATE_LIMIT_ENABLED", "true").lower() == "false"):
            await self.app(scope, receive, send)
            return
        bucket, who = classify(scope)
        limit = _limits()[bucket]
        k = lkey("rl", bucket, who, int(time.time() // 60))
        pipe = get_redis().pipeline(transaction=False)
        pipe.incr(k)
        pipe.expire(k, 70)
        res = await safe(pipe.execute(), None)
        if res is not None and int(res[0]) > limit:
            await send_json(send, 429, error_body("rate_limited", "Too many requests, please slow down",
                                                  {"limit_per_minute": limit, "bucket": bucket}),
                            {"retry-after": str(60 - int(time.time()) % 60)})
            return
        await self.app(scope, receive, send)
