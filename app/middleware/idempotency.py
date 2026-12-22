"""``Idempotency-Key`` support for POST requests (pure ASGI).

The first request with a key reserves it (``SET NX``) and stores the final
status + body for 24 h. A retry with the same key and the same body gets the
stored response replayed (header ``Idempotent-Replay: true``); a retry while
the first is still running gets ``409 idempotency_in_progress``; reuse of a
key with a different body gets ``422 idempotency_key_reused``.
Keys are scoped per caller (user id or IP) and path.
"""
from __future__ import annotations

import hashlib
import json

from app.middleware.asgi_base import ASGIApp, Receive, Scope, Send, error_body, header, send_json
from app.middleware.rate_limiter import classify
from app.redis_client import get_redis, lkey, safe

TTL = 24 * 3600
MAX_STORE = 1_000_000
_DOWN = object()


class IdempotencyMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        key = header(scope, b"idempotency-key") if scope["type"] == "http" else None
        if not key or scope.get("method") != "POST" or not scope.get("path", "").startswith("/api/"):
            await self.app(scope, receive, send)
            return
        if len(key) > 200:
            await send_json(send, 400, error_body("bad_idempotency_key", "Idempotency-Key is too long"))
            return
        chunks = []
        while True:
            msg = await receive()
            chunks.append(msg.get("body", b""))
            if not msg.get("more_body"):
                break
        body = b"".join(chunks)
        sent = {"done": False}

        async def replay_receive() -> dict:
            if not sent["done"]:
                sent["done"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        body_hash = hashlib.sha256(body).hexdigest()
        _, who = classify(scope)
        rkey = lkey("idem", who, hashlib.sha256(f"{scope['path']}|{key}".encode()).hexdigest())
        r = get_redis()
        reserved = await safe(r.set(rkey, json.dumps({"state": "processing", "hash": body_hash}), nx=True, ex=TTL),
                              _DOWN)
        if reserved is _DOWN:  # redis down: process normally
            await self.app(scope, replay_receive, send)
            return
        if not reserved:
            raw = await safe(r.get(rkey), None)
            stored = json.loads(raw) if raw else {}
            if stored.get("hash") != body_hash:
                await send_json(send, 422, error_body("idempotency_key_reused",
                                                      "This Idempotency-Key was used with a different body"))
            elif stored.get("state") == "processing":
                await send_json(send, 409, error_body("idempotency_in_progress",
                                                      "The original request is still being processed"))
            else:
                content = stored.get("body", "").encode()
                await send({"type": "http.response.start", "status": stored.get("status", 200), "headers": [
                    (b"content-type", (stored.get("media_type") or "application/json").encode()),
                    (b"content-length", str(len(content)).encode()), (b"idempotent-replay", b"true")]})
                await send({"type": "http.response.body", "body": content})
            return
        start: dict = {}
        parts: list[bytes] = []

        async def capture(msg: dict) -> None:
            if msg["type"] == "http.response.start":
                start.update(msg)
            elif msg["type"] == "http.response.body":
                parts.append(msg.get("body", b""))
            await send(msg)
        try:
            await self.app(scope, replay_receive, capture)
        except Exception:
            await safe(r.delete(rkey))
            raise
        content = b"".join(parts)
        status = start.get("status", 500)
        if status >= 500 or len(content) > MAX_STORE:
            await safe(r.delete(rkey))  # let the client retry
            return
        ctype = next((v.decode() for k, v in start.get("headers", []) if k == b"content-type"), "application/json")
        await safe(r.set(rkey, json.dumps({"state": "done", "hash": body_hash, "status": status,
                                           "body": content.decode("utf-8", "replace"), "media_type": ctype}), ex=TTL))
