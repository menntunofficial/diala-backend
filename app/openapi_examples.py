"""OpenAPI examples for every endpoint.

Examples are real request/response pairs recorded while the test suite runs
(``OPENAPI_RECORD_EXAMPLES=1``), sanitised (long strings, tokens and lists
trimmed) and stored in ``app/openapi_examples.json``. ``install`` merges them
into the generated schema for any operation that has no hand-written example.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

EXAMPLES_FILE = Path(__file__).with_name("openapi_examples.json")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SECRETISH = ("token", "password", "secret", "api_key", "otpauth", "qr_svg", "url")


def sanitise(v: Any, key: str = "", depth: int = 0) -> Any:
    if depth > 6:
        return "..."
    if isinstance(v, dict):
        return {k: sanitise(x, k, depth + 1) for k, x in list(v.items())[:40]}
    if isinstance(v, list):
        return [sanitise(x, key, depth + 1) for x in v[:2]]
    if isinstance(v, str):
        if any(s in key.lower() for s in _SECRETISH) and len(v) > 12:
            return v[:10] + "..."
        return v if len(v) <= 160 else v[:157] + "..."
    return v


class ExampleRecorder:
    """Test-only ASGI middleware collecting one success + one error example
    per (method, route template)."""
    store: dict[str, dict[str, Any]] = {}

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        req: list[bytes] = []

        async def rec_receive() -> dict:
            msg = await receive()
            if msg.get("type") == "http.request":
                req.append(msg.get("body", b""))
            return msg
        status: dict[str, Any] = {}
        body: list[bytes] = []

        async def rec_send(msg: dict) -> None:
            if msg["type"] == "http.response.start":
                status["code"] = msg["status"]
                status["ctype"] = next((v for k, v in msg.get("headers", []) if k == b"content-type"), b"")
            elif msg["type"] == "http.response.body":
                body.append(msg.get("body", b""))
            await send(msg)
        await self.app(scope, rec_receive, rec_send)
        route = scope.get("route")
        if route is None or b"json" not in status.get("ctype", b""):
            return
        k = f"{scope['method'].lower()} {getattr(route, 'path', scope['path'])}"
        slot = "ok" if status.get("code", 500) < 400 else "error"
        entry = self.store.setdefault(k, {})
        if slot in entry and not (slot == "ok" and entry[slot].get("status") == 204):
            return
        try:
            resp = json.loads(b"".join(body) or b"null")
            rq = json.loads(b"".join(req)) if req and b"".join(req).strip().startswith((b"{", b"[")) else None
        except ValueError:
            return
        entry[slot] = {"status": status.get("code"), "request": sanitise(rq) if rq is not None else None,
                       "response": sanitise(resp)}

    @classmethod
    def dump(cls, path: Path = EXAMPLES_FILE) -> None:
        old: dict[str, Any] = {}
        if path.exists():
            old = json.loads(path.read_text())
        for k, v in cls.store.items():
            old.setdefault(k, {}).update(v)
        path.write_text(json.dumps(dict(sorted(old.items())), indent=1, ensure_ascii=False, default=str))


def install(app: FastAPI) -> None:
    def custom() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(title=app.title, version=app.version, description=app.description,
                             routes=app.routes, tags=app.openapi_tags)
        recorded = json.loads(EXAMPLES_FILE.read_text()) if EXAMPLES_FILE.exists() else {}
        for path, ops in schema.get("paths", {}).items():
            for method, op in ops.items():
                rec = recorded.get(f"{method} {path}", {})
                ok, err = rec.get("ok"), rec.get("error")
                responses = op.setdefault("responses", {})
                if ok:
                    code = str(ok["status"])
                    r = responses.setdefault(code, {"description": "Successful Response"})
                    c = r.setdefault("content", {}).setdefault("application/json", {})
                    if "example" not in c and "examples" not in c:
                        c["example"] = ok["response"]
                    rb = op.get("requestBody", {}).get("content", {}).get("application/json")
                    if rb is not None and ok.get("request") is not None and "example" not in rb:
                        rb["example"] = ok["request"]
                if err:
                    r = responses.setdefault(str(err["status"]), {"description": "Error"})
                    r.setdefault("content", {}).setdefault("application/json", {}).setdefault("example",
                                                                                            err["response"])
                if "204" in responses:
                    responses["204"]["description"] = "Done. No response body (example: empty)."
                responses.setdefault("default", {
                    "description": "Error envelope", "content": {"application/json": {"example": {
                        "error": {"code": "not_found", "message": "Lead not found", "details": None}}}}})
        app.openapi_schema = schema
        return schema
    app.openapi = custom  # type: ignore[method-assign]


def recording_enabled() -> bool:
    return os.environ.get("OPENAPI_RECORD_EXAMPLES", "").lower() in ("1", "true")
