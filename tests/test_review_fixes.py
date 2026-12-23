"""Fixes from the December 2026 code review."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import text

from app.database import raw_session, tenant_session
from app.models_calls import Call
from app.services.ingestion import match_recording
from tests.conftest import app_ready, login, recent_today
from tests.test_cp7_ingestion import _set_sim, entry

UTC = timezone.utc


# ------------------------------------------------ recordings stamped at call end
def test_match_by_call_end_time():
    t0 = datetime(2026, 12, 17, 5, 0, tzinfo=UTC)
    long_call = Call(id=uuid.uuid4(), customer_phone="+919876500001", started_at=t0, duration_seconds=600)
    # file written when the 10-minute call ended (+30 s): matched by end time
    assert match_recording([long_call], t0 + timedelta(seconds=630), "+919876500001", 598) is long_call
    # 5 minutes after the end: still no match
    assert match_recording([long_call], t0 + timedelta(seconds=900), None, 598) is None


async def test_complete_matches_long_call_by_end_time(client, org):
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    t0 = recent_today(hours=1)
    sync = (await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": [
        entry(1, "9876500011", "outgoing", t0, 900)]})).json()
    cid = sync["calls"][0]["call_id"]
    up = (await client.post("/api/v1/app/recordings/upload-url", headers=s["headers"], json={
        "call_id": cid, "file_name": "Call_9876500011.m4a", "content_type": "audio/mp4", "size_bytes": 10})).json()
    async with httpx.AsyncClient() as raw:
        await raw.put(up["url"], content=b"0123456789", headers=up["headers"])
    r = await client.post("/api/v1/app/recordings/complete", headers=s["headers"], json={
        "s3_key": up["s3_key"], "size_bytes": 10, "duration_seconds": 898, "file_name": "Call_9876500011.m4a",
        "file_timestamp": (t0 + timedelta(seconds=905)).isoformat()})
    assert r.status_code == 200, r.text
    assert r.json()["call_id"] == cid


# ------------------------------------------------ telecaller plays own recordings
async def test_app_recording_url_own_calls_only(client, org):
    await _set_sim(org)
    await _set_sim(org, "t2")
    s1 = await app_ready(client, org["t1"], device_id="dev-1")
    t0 = recent_today(hours=1)
    sync = (await client.post("/api/v1/app/calls/sync", headers=s1["headers"], json={"calls": [
        entry(1, "9876500011", "outgoing", t0, 100)]})).json()
    cid, lead_id = sync["calls"][0]["call_id"], None
    async with raw_session() as db:
        await db.execute(text("update calls set recording_status='uploaded', recording_s3_key='t/x/rec/a.m4a' "
                              "where id=:i"), {"i": cid})
    r = await client.get(f"/api/v1/app/calls/{cid}/recording-url", headers=s1["headers"])
    assert r.status_code == 200 and r.json()["url"]
    # the org route stays closed to telecallers
    r = await client.get(f"/api/v1/org/calls/{cid}/recording-url", headers=s1["headers"])
    assert r.status_code == 403
    async with raw_session() as db:
        lead_id = (await db.execute(text("select lead_id from calls where id=:i"), {"i": cid})).scalar()
    tl = (await client.get(f"/api/v1/app/leads/{lead_id}", headers=s1["headers"])).json()
    links = [i.get("recording_url_endpoint") for i in tl["items"] if i["type"] == "call"]
    assert links == [f"/api/v1/app/calls/{cid}/recording-url"]
    # another telecaller cannot fetch it
    s2 = await app_ready(client, org["t2"], device_id="dev-2")
    r = await client.get(f"/api/v1/app/calls/{cid}/recording-url", headers=s2["headers"])
    assert r.status_code == 404
    async with raw_session() as db:
        n = (await db.execute(text("select count(*) from audit_log where action='recording_played'"))).scalar()
    assert n == 1


# ------------------------------------------------ call-log rows that change after the call
async def test_resync_updates_changed_duration(client, org):
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    t0 = recent_today(minutes=30)
    first = (await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": [
        entry(1, "9876500011", "incoming", t0, 0), entry(2, "9876500022", "outgoing", t0, 0)]})).json()
    assert first["accepted"] == 2
    again = (await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": [
        entry(1, "9876500011", "incoming", t0, 45), entry(2, "9876500022", "outgoing", t0, 0)]})).json()
    assert again["accepted"] == 0 and again["duplicates"] == 2 and again["updated"] == 1
    async with raw_session() as db:
        row = (await db.execute(text("select direction, duration_seconds, result_tag, recording_status from calls "
                                     "where device_call_id='cl-1'"))).one()
    assert tuple(row) == ("incoming", 45, "Connected", "pending")


async def test_resync_keeps_telecaller_result_tag(client, org):
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    t0 = recent_today(minutes=30)
    await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": [
        entry(1, "9876500011", "outgoing", t0, 20)]})
    async with raw_session() as db:
        await db.execute(text("update calls set result_tag='Callback requested' where device_call_id='cl-1'"))
    await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": [
        entry(1, "9876500011", "outgoing", t0, 25)]})
    async with raw_session() as db:
        row = (await db.execute(text("select duration_seconds, result_tag from calls"))).one()
    assert tuple(row) == (25, "Callback requested")


# ------------------------------------------------ deleted call-log entries + offline alert
async def test_heartbeat_reports_deleted_calls_and_closes_offline_alert(client, org):
    from app.services import alerts
    from app.utils.time import local_today
    s = await app_ready(client, org["t1"])
    async with raw_session() as db:
        dev_id = (await db.execute(text("select id from devices"))).scalar()
    async with tenant_session(org["tenant_id"]) as db:
        await alerts.raise_alert(db, org["tenant_id"], "phone_offline", "red", "offline", "No heartbeat",
                                 f"heartbeat:{dev_id}:{local_today('Asia/Kolkata')}")
    r = await client.post("/api/v1/app/heartbeat", headers=s["headers"], json={
        "permissions": {"call_log": True, "phone_state": True, "storage": True}, "recorder_enabled": True,
        "battery_optimisation_off": False, "deleted_call_log_ids": ["cl-7", "cl-8"]})
    assert r.status_code == 200, r.text
    assert "call_log_entries_deleted" in r.json()["tamper_flags"]
    async with raw_session() as db:
        alerts_ = dict((await db.execute(text("select type, status from alerts"))).all())
    assert alerts_["call_log_deleted"] == "open"
    assert alerts_["phone_offline"] == "resolved"


# ------------------------------------------------ client IP behind the load balancer
def test_client_ip_uses_address_added_by_load_balancer(monkeypatch):
    from app.middleware.asgi_base import ip_from_forwarded
    monkeypatch.delenv("TRUSTED_PROXY_HOPS", raising=False)
    # client forged "1.1.1.1"; the ALB appended the real address 49.36.10.20
    assert ip_from_forwarded("1.1.1.1, 49.36.10.20", "10.0.1.5") == "49.36.10.20"
    assert ip_from_forwarded("49.36.10.20", "10.0.1.5") == "49.36.10.20"
    assert ip_from_forwarded(None, "127.0.0.1") == "127.0.0.1"
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "0")
    assert ip_from_forwarded("1.1.1.1", "127.0.0.1") == "127.0.0.1"


# ------------------------------------------------ lead-capture retries after a failure
async def test_lead_capture_retry_after_failure(client, org, monkeypatch):
    import app.routes.webhooks as wh
    adm = await login(client, org["owner"])
    key = (await client.post("/api/v1/org/settings/lead-capture-keys", headers=adm["headers"],
                             json={"name": "Website", "source": "Website", "assignment_rule": "unassigned"})
           ).json()["api_key"]
    payload = {"event_id": "web-9", "name": "Neha", "phone": "+91 98200 55555"}
    real = wh.upsert_lead

    async def boom(*a, **kw):
        raise RuntimeError("db hiccup")
    monkeypatch.setattr(wh, "upsert_lead", boom)
    transport = httpx.ASGITransport(app=client._transport.app, raise_app_exceptions=False)  # type: ignore[attr-defined]
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c2:
        r = await c2.post(f"/api/v1/webhooks/leads/{key}", json=payload)
    assert r.status_code >= 500
    async with raw_session() as db:
        assert (await db.execute(text("select status from webhook_events"))).scalar() == "failed"
    monkeypatch.setattr(wh, "upsert_lead", real)
    r = await client.post(f"/api/v1/webhooks/leads/{key}", json=payload)
    assert r.status_code == 201 and r.json()["created"] is True, r.text
    r = await client.post(f"/api/v1/webhooks/leads/{key}", json=payload)
    assert r.status_code == 200 and r.json()["duplicate_event"] is True and r.json()["lead_id"]


# ------------------------------------------------ app note + AI prices
async def test_app_note_on_own_lead(client, org):
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    t0 = recent_today(minutes=30)
    sync = (await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": [
        entry(1, "9876500011", "outgoing", t0, 20)]})).json()
    async with raw_session() as db:
        lead_id = (await db.execute(text("select lead_id from calls"))).scalar()
    assert sync["accepted"] == 1
    r = await client.post("/api/v1/app/notes", headers=s["headers"],
                          json={"lead_id": str(lead_id), "body": "Wants a 3 BHK near the metro"})
    assert r.status_code == 201, r.text
    tl = (await client.get(f"/api/v1/app/leads/{lead_id}", headers=s["headers"])).json()
    assert any(i["type"] == "note" for i in tl["items"])


async def test_gemini_prices_updated():
    async with raw_session() as db:
        rows = {m: (float(a), float(b), float(c)) for m, a, b, c in (await db.execute(text(
            "select model, input_price_per_m_usd, audio_input_price_per_m_usd, output_price_per_m_usd "
            "from ai_model_config"))).all()}
    assert rows["gemini-3.1-flash-lite"] == (0.25, 0.50, 1.50)
    assert rows["gemini-3.6-flash"] == (1.50, 1.50, 7.50)



async def test_app_config_lists_projects_statuses_and_tags(client, org):
    from tests.conftest import app_ready, login
    oh = (await login(client, org["owner"]))["headers"]
    r = await client.post("/api/v1/org/settings/projects", headers=oh, json={"name": "Green Acres"})
    assert r.status_code in (200, 201), r.text
    pid = r.json()["id"]
    await client.put(f"/api/v1/org/settings/projects/{pid}", headers=oh, json={"name": "Green Acres", "location": "Wakad"})
    th = (await app_ready(client, org["t1"]))["headers"]
    r = await client.get("/api/v1/app/config", headers=th)
    assert r.status_code == 200, r.text
    c = r.json()
    assert any(p["name"] == "Green Acres" and p["location"] == "Wakad" for p in c["projects"])
    names = [s["name"] for s in c["lead_statuses"]]
    assert "New" in names and "Lost" in names and all("colour" in s for s in c["lead_statuses"])
    assert "Connected" in c["result_tags"] and "Not answered" in c["result_tags"]
    assert "Budget" in c["lost_reasons"]
