"""Request id, structured access log, security headers, body size limit and
request timeout (pure ASGI)."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid

from app.logging_config import log_extra, request_id_var, tenant_id_var, user_id_var
from app.middleware.asgi_base import ASGIApp, Receive, Scope, Send, error_body, header, send_json

log = logging.getLogger("diala.access")
MAX_BODY_BYTES = 11 * 1024 * 1024  # imports <= 10 MB + multipart overhead

SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "strict-transport-security": "max-age=31536000; includeSubDomains",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
    "cache-control": "no-store",
}
_SEC = [(k.encode(), v.encode()) for k, v in SECURITY_HEADERS.items()]


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp, timeout_seconds: int = 60):
        self.app = app
        self.timeout = timeout_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path == "/healthz":
            await self.app(scope, receive, send)
            return
        rid = (header(scope, b"x-request-id") or uuid.uuid4().hex)[:64]
        scope.setdefault("state", {})["request_id"] = rid
        request_id_var.set(rid)
        tenant_id_var.set(None)
        user_id_var.set(None)
        cl = header(scope, b"content-length")
        if cl and cl.isdigit() and int(cl) > MAX_BODY_BYTES:
            await send_json(send, 413, error_body("payload_too_large", "Request body is too large"),
                            {"x-request-id": rid})
            return
        status = {"code": 500, "started": False}

        async def send_wrapper(msg: dict) -> None:
            if msg["type"] == "http.response.start":
                status["started"] = True
                status["code"] = msg["status"]
                hs = list(msg.get("headers") or [])
                present = {k for k, _ in hs}
                hs.append((b"x-request-id", rid.encode()))
                hs += [(k, v) for k, v in _SEC if k not in present]
                msg = {**msg, "headers": hs}
            await send(msg)

        started = time.perf_counter()
        try:
            await asyncio.wait_for(self.app(scope, receive, send_wrapper), timeout=self.timeout)
        except asyncio.TimeoutError:
            log.error("request timed out", extra=log_extra(path=path, method=scope.get("method")))
            if not status["started"]:
                await send_json(send_wrapper, 504, error_body("timeout", "The request took too long. "
                                                                         "Please try again."))
        if not path.startswith("/health"):
            log.info("request", extra=log_extra(method=scope.get("method"), path=path, status=status["code"],
                                                duration_ms=round((time.perf_counter() - started) * 1000, 1)))
