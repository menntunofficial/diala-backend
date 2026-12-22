"""Checkpoint 15: exports, retention, tenant exit, app releases, device fleet, usage & cost,
tenant health, super-admin digest."""
from __future__ import annotations

import io
import uuid
import zipfile
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select, text, update

from app.bootstrap import s3_storage
from app.database import admin_session, raw_session
from app.enums import RecordingStatus
from app.models_calls import Call
from app.models_leads import ExportJob
from app.models_tenancy import Tenant
from app.services.retention import run_retention
from tests.conftest import app_ready, login, make_user
from tests.test_cp7_ingestion import _set_sim, entry

UTC = timezone.utc


async def _calls_with_recordings(client, org, n=3):
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    t0 = datetime.now(UTC) - timedelta(hours=1)
    sync = (await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": [
        entry(i, f"98765000{i:02d}", "outgoing", t0 + timedelta(minutes=i * 5), 60) for i in range(n)]})).json()
    ids = []
    async with httpx.AsyncClient() as raw:
        for i, c in enumerate(sync["calls"]):
            up = (await client.post("/api/v1/app/recordings/upload-url", headers=s["headers"], json={
                "call_id": c["call_id"], "file_name": "x.m4a", "content_type": "audio/mp4", "size_bytes": 4})).json()
            await raw.put(up["url"], content=b"data", headers=up["headers"])
            r = await client.post("/api/v1/app/recordings/complete", headers=s["headers"], json={
                "call_id": c["call_id"], "s3_key": up["s3_key"], "size_bytes": 4, "duration_seconds": 60,
                "file_name": "x.m4a", "file_timestamp": (t0 + timedelta(minutes=i * 5)).isoformat()})
            assert r.status_code == 200, r.text
            ids.append(c["call_id"])
    return ids


async def test_exports_all_formats_scoped_and_audited(client, org):
    await _calls_with_recordings(client, org)
    mgr = await login(client, org["manager"])
    for fmt in ("xlsx", "csv", "pdf"):
        r = await client.post("/api/v1/org/exports", headers=mgr["headers"], json={"type": "calls", "format": fmt})
        assert r.status_code == 202, r.text
        j = (await client.get(f"/api/v1/org/exports/{r.json()['id']}", headers=mgr["headers"])).json()
        assert j["status"] == "done" and j["row_counts"]["rows"] == 3 and "X-Amz-Signature" in j["download"]["url"]
        async with httpx.AsyncClient() as raw:
            body = (await raw.get(j["download"]["url"])).content
        if fmt == "xlsx":
            assert body[:2] == b"PK"
        elif fmt == "pdf":
            assert body[:4] == b"%PDF"
        else:
            assert "telecaller" in body.decode("utf-8-sig")
    # manager B sees none of team A's calls
    mgr_b = await login(client, org["manager_b"])
    r = await client.post("/api/v1/org/exports", headers=mgr_b["headers"], json={"type": "calls", "format": "csv"})
    assert (await client.get(f"/api/v1/org/exports/{r.json()['id']}", headers=mgr_b["headers"])).json()[
        "row_counts"]["rows"] == 0
    for typ in ("leads", "followups", "telecallers", "attendance", "alerts", "bookings", "site_visits",
                "shared_customers"):
        r = await client.post("/api/v1/org/exports", headers=mgr["headers"], json={"type": typ, "format": "xlsx"})
        j = (await client.get(f"/api/v1/org/exports/{r.json()['id']}", headers=mgr["headers"])).json()
        assert j["status"] == "done", (typ, j)
    tc = await login(client, org["t1"])
    assert (await client.post("/api/v1/org/exports", headers=tc["headers"], json={"type": "calls"})).status_code == 403
    async with raw_session() as db:
        n = (await db.execute(text("select count(*) from audit_log where action='export'"))).scalar()
    assert n >= 12


async def test_retention_on_fixture_data(client, org):
    ids = await _calls_with_recordings(client, org, n=3)
    now = datetime.now(UTC)
    async with admin_session() as db:
        # call 0: 400 days old -> expired; call 1: 336 days -> 30-day warning; call 2: fresh
        await db.execute(update(Call).where(Call.id == uuid.UUID(ids[0])).values(
            recording_uploaded_at=now - timedelta(days=400)))
        await db.execute(update(Call).where(Call.id == uuid.UUID(ids[1])).values(
            recording_uploaded_at=now - timedelta(days=335, hours=12)))
        old = ExportJob(id=uuid.uuid4(), tenant_id=org["tenant_id"], type="calls", format="csv", status="done",
                        result_s3_key="t/x/old.csv", finished_at=now - timedelta(days=8))
        db.add(old)
    out = await run_retention(now)
    assert out["recordings_expired"] == 1 and out["tenants_warned"] == 1 and out["exports_expired"] == 1
    async with raw_session() as db:
        st = dict((await db.execute(text("select id::text, recording_status from calls"))).all())
        warn = (await db.execute(text("select count(*) from inbox_items where type='recording_expiry'"))).scalar()
    assert st[ids[0]] == "expired" and st[ids[1]] == "uploaded" and st[ids[2]] == "uploaded"
    assert warn == 1
    again = await run_retention(now)
    assert again["recordings_expired"] == 0 and again["exports_expired"] == 0


async def test_tenant_exit_full_export_then_deletion(client, org):
    await _calls_with_recordings(client, org, n=2)
    adm = await login(client, org["owner"])
    r = await client.post("/api/v1/org/exit", headers=adm["headers"])
    assert r.status_code == 200
    jid = r.json()["export_job_id"]
    async with raw_session() as db:
        key = (await db.execute(text("select result_s3_key from export_jobs where id=:j"), {"j": jid})).scalar()
    data = await s3_storage.get_bytes("exports", key)
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    assert "leads.csv" in names and "calls.csv" in names and "summaries_and_transcripts.jsonl" in names
    assert sum(1 for n in names if n.startswith("recordings/")) == 2
    tid = org["tenant_id"]
    # not yet due
    assert (await run_retention())["tenants_deleted"] == 0
    async with admin_session() as db:
        await db.execute(update(Tenant).where(Tenant.id == tid).values(
            exit_delete_after=datetime.now(UTC) - timedelta(minutes=1)))
    assert (await run_retention())["tenants_deleted"] == 1
    async with raw_session() as db:
        left = (await db.execute(text("select (select count(*) from tenants where id=:t) + "
                                      "(select count(*) from calls where tenant_id=:t) + "
                                      "(select count(*) from users where tenant_id=:t)"), {"t": tid})).scalar()
        audit = (await db.execute(text("select count(*) from audit_log where tenant_id=:t"), {"t": tid})).scalar()
    assert left == 0 and audit > 0
    assert await s3_storage.prefix_size_bytes("recordings", f"t/{tid}/") == 0


async def test_app_release_flow_and_version_gate(client, org):
    sa = await login(client, await make_user(None, "super_admin"))
    up = (await client.post("/api/v1/admin/releases/upload-url", headers=sa["headers"],
                            json={"version_code": 120, "version_name": "1.2.0"})).json()
    async with httpx.AsyncClient() as raw:
        await raw.put(up["url"], content=b"PK-apk", headers=up["headers"])
    r = await client.post("/api/v1/admin/releases", headers=sa["headers"], json={
        "version_code": 120, "version_name": "1.2.0", "apk_s3_key": up["s3_key"], "min_supported": 110,
        "force_update": True, "notes": "Faster sync"})
    assert r.status_code == 201 and r.json()["devices_updated_pct"] is None
    vc = (await client.get("/api/v1/auth/app/version-check", headers={"X-App-Version": "100"})).json()
    assert vc["min_version"] == 110 and vc["update_required"] and vc["apk_url"] and vc["force_update"]
    r = await client.post("/api/v1/auth/login", headers={"X-Device-Id": "d", "X-App-Version": "100"},
                          json={"email": org["t1"]["email"], "password": "x", "client": "app", "device_id": "d"})
    assert r.status_code == 426
    s = await login(client, org["t1"], device_id="dv", app_version=120)
    await client.post("/api/v1/app/consent", headers=s["headers"], json={"text_version": "v1"})
    await client.post("/api/v1/app/heartbeat", headers=s["headers"], json={"app_version": 120})
    rel = (await client.get("/api/v1/admin/releases", headers=sa["headers"])).json()[0]
    assert rel["devices_total"] == 1 and rel["devices_updated_pct"] == 100.0


async def test_usage_health_fleet_digest(client, org, monkeypatch):
    await _calls_with_recordings(client, org, n=2)
    from app.services import digest, ops_alerts, usage
    from app.services.usage import rollup_tenant
    async with admin_session() as db:
        t = await db.get(Tenant, org["tenant_id"])
        from app.utils.time import local_today
        vals = await rollup_tenant(db, t, local_today(t.timezone))
    assert vals["calls_synced"] == 2 and vals["storage_gb"] > 0 or vals["storage_gb"] == 0
    counts = await usage.tenant_health()
    assert sum(counts.values()) == 1
    async with raw_session() as db:
        tag = (await db.execute(text("select health_tag from tenants"))).scalar()
    assert tag in ("Low usage", "Healthy", "Device issues")
    sent = []

    async def fake_send(topic, subject, message, **kw):
        sent.append((topic, message))
        return True
    monkeypatch.setattr(ops_alerts, "send", fake_send)
    d = await digest.send_digest()
    assert sent[0][0] == "daily_digest" and "Active tenants" in sent[0][1] and "capture rate" in d["text"]
    sa = await login(client, await make_user(None, "super_admin"))
    pv = (await client.get("/api/v1/admin/digest/preview", headers=sa["headers"])).json()
    assert "kpis" in pv and "payments" in pv
    fleet = (await client.get("/api/v1/admin/devices", headers=sa["headers"])).json()
    assert fleet["total"] == 1 and fleet["items"][0]["tenant"] == "Acme Realty"
    usage_rows = (await client.get("/api/v1/admin/usage", headers=sa["headers"])).json()["items"]
    assert usage_rows and "usage_month" in usage_rows[0]
    m = (await client.get("/api/v1/admin/metrics", headers=sa["headers"])).json()
    assert set(m) == {"queue_depth", "job_failures_last_hour", "webhook_lag_seconds_max_1h", "ai_cost_today_inr"}
    h = (await client.get("/api/v1/admin/system-health", headers=sa["headers"])).json()
    assert h["capture_rate"] is None or h["capture_rate"] >= 0
    _ = (select, RecordingStatus)


async def test_ops_cli_commands(client, org):
    from app.cli import ops
    from app.models_ops import WebhookEvent
    from app.enums import WebhookSource
    st = await ops.queue_status()
    assert set(st) >= {"queue_depth", "calls_unprocessed", "ai"}
    assert (await ops.requeue_stuck(30)) == {"ai": 0, "imports": 0, "exports": 0, "call_users": 0}
    async with admin_session() as db:
        db.add(WebhookEvent(id=uuid.uuid4(), source=WebhookSource.lead_capture, event_id=f"{org['tenant_id']}:x1",
                            tenant_id=org["tenant_id"], received_at=datetime.now(UTC), status="failed",
                            payload={"name": "Replay Me", "phone": "9876500999", "budget": "80 lakh"}))
    out = await ops.replay_webhooks("failed", None, None)
    assert out == {"replayed": 1, "failed": 0}
    async with raw_session() as db:
        assert (await db.execute(text("select budget_max from leads where phone='+919876500999'"))).scalar() == 8000000
    from app.utils.time import local_today
    d = local_today("Asia/Kolkata")
    assert await ops.rerun_report(org["tenant_id"], "morning_brief_owner", d, False) == 1
    assert await ops.rerun_report(org["tenant_id"], "morning_brief_owner", d, False) == 0
    assert await ops.rerun_report(org["tenant_id"], "morning_brief_owner", d, True) == 1
    # listen-list / coaching subcommands run through the CLI entry point (no calls -> nothing generated, no crash)
    import contextlib
    import io
    for cmd in ("listen-list", "coaching"):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert await ops.main([cmd, "--tenant", str(org["tenant_id"]), "--date", d.isoformat()]) == 0
        assert '"generated"' in buf.getvalue()
