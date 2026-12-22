"""Checkpoint 1: skeleton & infra."""
from __future__ import annotations

import asyncio
import json
import logging
import os

import pytest

from app.bootstrap.cron_lock import run_once
from app.bootstrap.leader_lock import LeaderLease
from app.config import ConfigError, load_settings
from app.logging_config import JsonFormatter, scrub
from app.middleware.circuit_breaker import CircuitBreaker, CircuitOpenError


async def test_healthz(client):
    r = await client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"ok": True}


async def test_ready_checks_db_redis_arq(client, monkeypatch):
    monkeypatch.setenv("ARQ_INLINE", "false")
    r = await client.get("/health/ready")
    body = r.json()
    assert r.status_code == 200, body
    assert body["checks"] == {"database": "ok", "redis": "ok", "arq_pool": "ok"}
    from app.workers.queue import close_pool
    await close_pool()


async def test_live(client):
    r = await client.get("/health/live")
    assert r.json()["status"] == "live"


async def test_two_replicas_cron_runs_once():
    ran = []

    async def job():
        await asyncio.sleep(0.05)
        ran.append(1)

    # two "replicas" fire the same slot at the same moment
    now = 1_800_000_000.0
    results = await asyncio.gather(run_once("test_job", 300, job, now=now), run_once("test_job", 300, job, now=now))
    assert sorted(results) == [False, True]
    assert len(ran) == 1
    # next slot runs again
    assert await run_once("test_job", 300, job, now=now + 300)
    assert len(ran) == 2


async def test_host_leader_lease_single_holder_and_failover():
    a, b = LeaderLease("unit", ttl=2), LeaderLease("unit", ttl=2)
    assert await a.try_acquire() is True
    assert await b.try_acquire() is False
    assert await a.try_acquire() is True  # renew
    await a.release()
    assert await b.try_acquire() is True  # standby promoted


async def test_config_fails_fast_listing_missing(monkeypatch):
    for k in ("DB_HOST", "JWT_SECRET", "S3_BUCKET_MEDIA"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(ConfigError) as e:
        load_settings()
    assert "DB_HOST" in str(e.value) and "JWT_SECRET" in str(e.value) and "S3_BUCKET_MEDIA" in str(e.value)


async def test_config_fill_me_disables_ai(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "FILL_ME")
    s = load_settings()
    assert s.ai_enabled is False and "GEMINI_API_KEY" in s.placeholders


async def test_redis_url_tls(monkeypatch):
    monkeypatch.setenv("REDIS_TLS", "true")
    monkeypatch.setenv("REDIS_AUTH_TOKEN", "tok/en")
    s = load_settings()
    assert s.redis_url.startswith("rediss://:tok%2Fen@")


def test_log_scrubbing():
    line = scrub('password=hunter22 phone +91 98765 43210 mail a.b@c.in '
                 'url?X-Amz-Signature=abcdef&x=1 Authorization: Bearer eyJabc.def')
    assert "hunter22" not in line and "98765" not in line and "a.b@c.in" not in line
    assert "abcdef" not in line and "eyJabc" not in line


def test_json_log_has_fields():
    rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom %s", ("now",), None)
    try:
        raise ValueError("bad")
    except ValueError:
        import sys
        rec.exc_info = sys.exc_info()
    data = json.loads(JsonFormatter().format(rec))
    for k in ("level", "request_id", "tenant_id", "exception_type", "stack_trace"):
        assert k in data
    assert data["level"] == "ERROR" and data["exception_type"] == "ValueError"


async def test_circuit_breaker():
    cb = CircuitBreaker("t", failure_threshold=2, reset_timeout=60)

    async def bad():
        raise RuntimeError("x")

    for _ in range(2):
        with pytest.raises(RuntimeError):
            await cb.call(bad)
    with pytest.raises(CircuitOpenError):
        await cb.call(bad)


def test_gunicorn_workers_from_cgroup(monkeypatch, tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("gconf", os.path.join(os.path.dirname(__file__), "..",
                                                                        "gunicorn.conf.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_cgroup_cpus", lambda: 0.5)
    monkeypatch.delenv("GUNICORN_WORKERS", raising=False)
    assert mod.compute_workers() == 2
    monkeypatch.setattr(mod, "_cgroup_cpus", lambda: 2.0)
    assert mod.compute_workers() == 5
    monkeypatch.setenv("GUNICORN_WORKERS", "3")
    assert mod.compute_workers() == 3


async def test_error_envelope(client):
    r = await client.get("/api/v1/auth/me")
    assert r.status_code == 401
    assert set(r.json()["error"]) == {"code", "message", "details"}


async def test_security_headers_and_request_id(client):
    r = await client.get("/health/live", headers={"X-Request-Id": "abc123"})
    assert r.headers["X-Request-Id"] == "abc123"
    r = await client.get("/api/v1/auth/me")
    assert r.headers["X-Content-Type-Options"] == "nosniff"


async def test_ops_alert_rate_limited(monkeypatch):
    from app.services import ops_alerts
    sent = []

    async def fake_publish(arn, subject, message):
        sent.append(subject)
        return True
    monkeypatch.setattr(ops_alerts.sns_client, "publish", fake_publish)
    assert await ops_alerts.send("errors", "boom", "x", dedupe_key="k1") is True
    assert await ops_alerts.send("errors", "boom", "x", dedupe_key="k1") is False
    assert len(sent) == 1


async def test_emf_metric(capsys):
    from app.logging_config import emit_metric
    emit_metric("QueueDepth", 3, env="test")
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "Diala" and out["QueueDepth"] == 3
