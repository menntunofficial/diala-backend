"""Checkpoint 16: rate limits, idempotency, timeouts, circuit breakers,
input validation, PII scrubbing, security headers, tenant isolation over HTTP."""
from __future__ import annotations

import asyncio
import json
import logging

from sqlalchemy import text

from app.database import raw_session
from tests.conftest import login, make_tenant, make_user


async def test_login_rate_limit_10_per_minute(client, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    codes = [(await client.post("/api/v1/auth/login", json={"email": "a@b.in", "password": "x"})).status_code
             for _ in range(12)]
    assert codes[:10] == [401] * 10 and codes[10:] == [429, 429]
    r = await client.post("/api/v1/auth/login", json={"email": "a@b.in", "password": "x"})
    assert r.json()["error"]["code"] == "rate_limited" and r.headers["Retry-After"]


async def test_general_rate_limit_per_user(client, org, monkeypatch):
    s = await login(client, org["manager"])
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_GENERAL_PER_MIN", "5")
    codes = [(await client.get("/api/v1/org/teams", headers=s["headers"])).status_code for _ in range(7)]
    assert codes.count(429) == 2
    other = await login(client, org["owner"])  # login bucket is separate
    assert (await client.get("/api/v1/org/teams", headers=other["headers"])).status_code == 200


async def test_idempotency_replay_and_conflicts(client, org):
    s = await login(client, org["owner"])
    h = {**s["headers"], "Idempotency-Key": "create-lead-1"}
    body = {"name": "Idem", "phone": "9876511122"}
    r1 = await client.post("/api/v1/org/leads", headers=h, json=body)
    r2 = await client.post("/api/v1/org/leads", headers=h, json=body)
    assert r1.status_code == r2.status_code == 201 and r1.json()["id"] == r2.json()["id"]
    assert r2.headers.get("Idempotent-Replay") == "true"
    r3 = await client.post("/api/v1/org/leads", headers=h, json={**body, "name": "Other"})
    assert r3.status_code == 422 and r3.json()["error"]["code"] == "idempotency_key_reused"
    async with raw_session() as db:
        assert (await db.execute(text("select count(*) from lead_events where type='merge'"))).scalar() == 0


async def test_request_timeout_returns_504(monkeypatch):
    import httpx
    from fastapi import FastAPI
    from app.errors import install_handlers
    from app.middleware.request_context import RequestContextMiddleware
    app = FastAPI()
    install_handlers(app)
    app.add_middleware(RequestContextMiddleware, timeout_seconds=1)

    @app.get("/slow")
    async def slow():
        await asyncio.sleep(3)
        return {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/slow")
    assert r.status_code == 504 and r.json()["error"]["code"] == "timeout"


async def test_redis_down_degrades_gracefully(client, org, monkeypatch):
    from app import redis_client
    s = await login(client, org["owner"])

    class Broken:
        def __getattr__(self, name):
            async def fail(*a, **k):
                raise redis_client.RedisConnectionError("down")
            return fail

        def pipeline(self):
            return self
    monkeypatch.setattr(redis_client, "get_redis", lambda: Broken())
    import app.middleware.rate_limiter as rl
    import app.middleware.idempotency as idem
    monkeypatch.setattr(rl, "get_redis", lambda: Broken())
    monkeypatch.setattr(idem, "get_redis", lambda: Broken())
    r = await client.get("/api/v1/org/teams", headers=s["headers"])
    assert r.status_code == 200
    redis_client._cb.record_success()


async def test_input_validation_and_sizes(client, org):
    s = await login(client, org["owner"])
    r = await client.post("/api/v1/org/leads", headers=s["headers"], json={"phone": "12"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    r = await client.post("/api/v1/org/leads", headers=s["headers"], json={"phone": "1234567"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_phone"
    r = await client.get("/api/v1/org/leads?size=1000", headers=s["headers"])
    assert r.status_code == 422
    r = await client.post("/api/v1/org/settings/custom-fields", headers=s["headers"],
                          json={"name": "Bad Name!", "label": "x"})
    assert r.status_code == 422
    big = b"x" * (12 * 1024 * 1024)
    r = await client.post("/api/v1/org/leads", headers={**s["headers"], "Content-Type": "application/json"},
                          content=big)
    assert r.status_code == 413


async def test_pii_never_in_logs(client, org, caplog):
    caplog.set_level(logging.INFO)
    from app.logging_config import JsonFormatter
    s = await login(client, org["owner"])
    await client.post("/api/v1/org/leads", headers=s["headers"], json={"name": "Secret Person",
                                                                    "phone": "9876543210"})
    fmt = JsonFormatter()
    out = "\n".join(fmt.format(r) for r in caplog.records)
    assert "9876543210" not in out and "Str0ng#Passw0rd" not in out and s["tokens"]["access_token"] not in out


async def test_cross_tenant_http_isolation(client, org):
    other = await make_tenant("Other Co")
    o_owner = await make_user(other, "client_admin")
    o = await login(client, o_owner)
    mine = await login(client, org["owner"])
    lead = (await client.post("/api/v1/org/leads", headers=mine["headers"],
                              json={"name": "Mine", "phone": "9876500077"})).json()
    assert (await client.get(f"/api/v1/org/leads/{lead['id']}", headers=o["headers"])).status_code == 404
    assert (await client.patch(f"/api/v1/org/leads/{lead['id']}", headers=o["headers"],
                               json={"name": "pwn"})).status_code == 404
    assert (await client.get(f"/api/v1/org/users/{org['t1']['id']}", headers=o["headers"])).status_code == 404
    assert (await client.get(f"/api/v1/org/customers/{lead['id']}/timeline", headers=o["headers"])).status_code == 404
    lst = (await client.get("/api/v1/org/leads", headers=o["headers"])).json()
    assert lst["total"] == 0
    # same phone in another tenant is a different lead (unique per tenant)
    r = await client.post("/api/v1/org/leads", headers=o["headers"], json={"name": "Theirs", "phone": "9876500077"})
    assert r.status_code == 201 and r.json()["id"] != lead["id"]
    srch = (await client.get("/api/v1/org/search?q=Mine", headers=o["headers"])).json()
    assert srch["items"] == []


async def test_security_headers(client):
    r = await client.get("/health/live")
    for h in ("X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy", "Strict-Transport-Security"):
        assert h in r.headers


async def test_whatsapp_flag_off_no_endpoints(client):
    spec = (await client.get("/api/openapi.json")).json()
    assert not any("whatsapp" in p.lower() for p in spec["paths"])
    from app.bootstrap.schedulers import INTERVAL_JOBS, PLATFORM_JOBS, TENANT_DAILY
    names = [j.key for j in INTERVAL_JOBS + PLATFORM_JOBS] + [t[0] for t in TENANT_DAILY]
    assert not any("wa" in n.split("_")[0] or "whatsapp" in n for n in names)
    _ = json
