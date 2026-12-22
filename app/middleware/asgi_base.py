"""Helpers for pure ASGI middleware (cheaper than BaseHTTPMiddleware: no extra
task per request, no response re-streaming)."""
from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def header(scope: Scope, name: bytes) -> str | None:
    for k, v in scope.get("headers") or []:
        if k == name:
            return v.decode("latin-1")
    return None


async def send_json(send: Send, status: int, body: dict[str, Any], headers: dict[str, str] | None = None) -> None:
    raw = json.dumps(body).encode()
    hs = [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())]
    hs += [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    await send({"type": "http.response.start", "status": status, "headers": hs})
    await send({"type": "http.response.body", "body": raw})


def error_body(code: str, message: str, details: Any = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details}}


def trusted_proxy_hops() -> int:
    """Proxies in front of the app that append to X-Forwarded-For (1 = the AWS ALB)."""
    import os
    try:
        return max(0, int(os.environ.get("TRUSTED_PROXY_HOPS", "1")))
    except ValueError:
        return 1


def ip_from_forwarded(fwd: str | None, peer: str | None) -> str | None:
    """Pick the client IP that our own proxy recorded. Clients can put anything at
    the start of X-Forwarded-For; the ALB *appends* the real address, so with N
    trusted proxies the real client is the N-th entry from the right."""
    hops = trusted_proxy_hops()
    if fwd and hops > 0:
        parts = [p.strip() for p in fwd.split(",") if p.strip()]
        if parts:
            return parts[-hops] if len(parts) >= hops else parts[0]
    return peer


def client_ip(scope: Scope) -> str:
    c = scope.get("client")
    return ip_from_forwarded(header(scope, b"x-forwarded-for"), c[0] if c else None) or "unknown"


def claims(scope: Scope) -> dict[str, Any] | None:
    """Decode the bearer token once per request (cached in scope state)."""
    state = scope.setdefault("state", {})
    if "jwt_claims" in state:
        return state["jwt_claims"]
    auth = header(scope, b"authorization") or ""
    out = None
    if auth.lower().startswith("bearer "):
        from app.utils.jwt_handler import TokenError, decode_access_token
        try:
            out = decode_access_token(auth[7:].strip())
        except TokenError:
            out = None
    state["jwt_claims"] = out
    return out
