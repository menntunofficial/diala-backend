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


def client_ip(scope: Scope) -> str:
    fwd = header(scope, b"x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    c = scope.get("client")
    return c[0] if c else "unknown"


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
