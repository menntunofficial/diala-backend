"""Exercises every remaining endpoint once (functional smoke + OpenAPI example
recording), so every operation in the published spec has a real example."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx

from tests.conftest import app_ready, login, make_user
from tests.test_cp7_ingestion import _set_sim, entry

UTC = timezone.utc


async def test_admin_misc_endpoints(client, org, monkeypatch):
    sa = await login(client, await make_user(None, "super_admin"))
    h = sa["headers"]
    assert (await client.get("/api/v1/admin/users?role=telecaller", headers=h)).json()["total"] == 3
    dm = (await client.post("/api/v1/admin/device-models", headers=h, json={
        "manufacturer": "Nothing", "model": "Phone (2a)", "recording_paths": ["Recordings/Call"],
        "filename_patterns": [r".*(?P<number>\+?\d{10,13}).*\.m4a$"], "notes": "Nothing OS dialer"})).json()
    assert (await client.get("/api/v1/admin/device-models", headers=h)).status_code == 200
    r = await client.put(f"/api/v1/admin/device-models/{dm['id']}", headers=h, json={
        "manufacturer": "Nothing", "model": "Phone (2a)", "recording_paths": ["Recordings/Call", "Call"],
        "filename_patterns": [], "is_supported": True})
    assert r.json()["recording_paths"] == ["Recordings/Call", "Call"]
    assert (await client.delete(f"/api/v1/admin/device-models/{dm['id']}", headers=h)).status_code == 204
    ai = (await client.get("/api/v1/admin/ai-models", headers=h)).json()
    assert {m["purpose"] for m in ai} == {"call_analysis", "call_analysis_deep", "coaching"}
    r = await client.patch("/api/v1/admin/ai-models/coaching", headers=h, json={"temperature": 0.3,
                                                                                 "thinking_budget": 512})
    assert r.json()["thinking_budget"] == 512
    # releases
    up = (await client.post("/api/v1/admin/releases/upload-url", headers=h,
                            json={"version_code": 5, "version_name": "1.0.5"})).json()
    async with httpx.AsyncClient() as raw:
        await raw.put(up["url"], content=b"apk", headers=up["headers"])
    rel = (await client.post("/api/v1/admin/releases", headers=h, json={
        "version_code": 5, "version_name": "1.0.5", "apk_s3_key": up["s3_key"], "min_supported": 1})).json()
    r = await client.patch(f"/api/v1/admin/releases/{rel['id']}", headers=h, json={"force_update": True})
    assert r.json()["force_update"] is True
    assert (await client.get("/api/v1/admin/support-access", headers=h)).status_code == 200
    r = await client.post(f"/api/v1/admin/tenants/{org['tenant_id']}/exit", headers=h)
    assert r.status_code == 200 and r.json()["export_job_id"]


async def test_org_settings_and_lookups(client, org):
    a = await login(client, org["owner"])
    h = a["headers"]
    assert "settings" in (await client.get("/api/v1/org/settings", headers=h)).json()
    p = (await client.post("/api/v1/org/settings/projects", headers=h, json={"name": "Green Acres"})).json()
    assert (await client.get("/api/v1/org/settings/projects", headers=h)).json()[0]["name"] == "Green Acres"
    r = await client.put(f"/api/v1/org/settings/projects/{p['id']}", headers=h,
                         json={"name": "Green Acres Phase 2", "location": "Hinjewadi"})
    assert r.json()["location"] == "Hinjewadi"
    st = (await client.post("/api/v1/org/settings/lead-statuses", headers=h,
                            json={"name": "On hold", "colour": "grey", "order": 20})).json()
    assert any(s["name"] == "On hold" for s in (await client.get("/api/v1/org/settings/lead-statuses",
                                                                 headers=h)).json())
    r = await client.delete(f"/api/v1/org/settings/lookups/lead-statuses/{st['id']}", headers=h)
    assert r.status_code == 204
    cf = await client.post("/api/v1/org/settings/custom-fields", headers=h, json={
        "name": "facing", "label": "Facing", "field_type": "select", "options": ["East", "West"]})
    assert cf.status_code == 201
    assert (await client.get("/api/v1/org/settings/custom-fields", headers=h)).json()[0]["name"] == "facing"
    t = (await client.post("/api/v1/org/settings/targets", headers=h, json={
        "scope": "user", "scope_id": str(org["t1"]["id"]), "period": "month", "metric": "bookings", "value": 4,
        "effective_from": "2026-12-01"})).json()
    assert (await client.get("/api/v1/org/settings/targets", headers=h)).json()
    assert (await client.delete(f"/api/v1/org/settings/targets/{t['id']}", headers=h)).status_code == 204
    slab = (await client.post("/api/v1/org/settings/commission-slabs", headers=h,
                              json={"name": "Flat", "rules": {"type": "flat", "amount": 5000}})).json()
    assert (await client.get("/api/v1/org/settings/commission-slabs", headers=h)).json()
    r = await client.put(f"/api/v1/org/settings/commission-slabs/{slab['id']}", headers=h,
                         json={"name": "Flat 6k", "rules": {"type": "flat", "amount": 6000}})
    assert r.json()["rules"]["amount"] == 6000
    k = (await client.post("/api/v1/org/settings/lead-capture-keys", headers=h,
                           json={"name": "99acres", "source": "99acres"})).json()
    assert (await client.get("/api/v1/org/settings/lead-capture-keys", headers=h)).json()[0]["key_prefix"]
    r = await client.post(f"/api/v1/org/settings/lead-capture-keys/{k['id']}/deactivate", headers=h)
    assert r.json()["active"] is False


async def test_org_users_misc(client, org):
    a = await login(client, org["owner"])
    h = a["headers"]
    r = await client.put(f"/api/v1/org/users/{org['t2']['id']}/work-sim", headers=h,
                         json={"work_sim_number": "9812300002", "work_sim_subscription_id": "1"})
    assert r.json()["work_sim_number"] == "+919812300002"
    r = await client.patch(f"/api/v1/org/teams/{org['team_a']}", headers=h,
                           json={"name": "Team Alpha", "manager_id": str(org["manager"]["id"])})
    assert r.json()["name"] == "Team Alpha"
    await client.post(f"/api/v1/org/users/{org['t1']['id']}/leave", headers=h, json={"date": "2026-12-30"})
    assert (await client.get("/api/v1/org/leaves?date_from=2026-12-01&date_to=2026-12-31", headers=h)).json()
    r = await client.delete(f"/api/v1/org/users/{org['t1']['id']}/leave/2026-12-30", headers=h)
    assert r.status_code == 204
    await client.post("/api/v1/org/holidays", headers=h, json={"date": "2027-01-26", "name": "Republic Day"})
    assert (await client.get("/api/v1/org/holidays?year=2027", headers=h)).json()[0]["name"] == "Republic Day"
    assert (await client.delete("/api/v1/org/holidays/2027-01-26", headers=h)).status_code == 204
    assert (await client.get("/api/v1/org/support-access", headers=h)).status_code == 200
    # device change request rejected
    await login(client, org["t3"], device_id="p1")
    r = await client.post("/api/v1/auth/login", headers={"X-Device-Id": "p2", "X-App-Version": "100"}, json={
        "email": org["t3"]["email"], "password": "Str0ng#Passw0rd", "client": "app", "device_id": "p2"})
    assert r.json()["error"]["code"] == "device_change_pending"
    req = (await client.get("/api/v1/org/device-requests", headers=h)).json()[0]
    assert (await client.post(f"/api/v1/org/device-requests/{req['id']}/reject", headers=h)).json()["status"] == "rejected"


async def test_app_misc_endpoints(client, org):
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    h = s["headers"]
    r = await client.post("/api/v1/auth/device/register", headers=h, json={"model": "Redmi 13C", "app_version": 100})
    assert r.json()["status"] == "active"
    assert (await client.get("/api/v1/app/consent", headers=h)).json()["accepted"] is True
    assert "not_tracked" in (await client.get("/api/v1/app/tracking-info", headers=h)).json()
    assert (await client.get("/api/v1/app/health-checklist", headers=h)).json()["items"]
    r = await client.post("/api/v1/app/recordings/unmatched", headers=h, json={
        "file_name": "rec_unknown.m4a", "file_timestamp": datetime.now(UTC).isoformat(), "reason": "no call"})
    assert r.status_code == 201
    t0 = datetime.now(UTC) - timedelta(hours=1)
    await client.post("/api/v1/app/calls/sync", headers=h, json={"calls": [entry(1, "9876500111", "outgoing", t0, 90)]})
    leads = (await client.get("/api/v1/app/leads?untouched_days=1", headers=h)).json()
    leads = (await client.get("/api/v1/app/leads", headers=h)).json()
    lid = leads["items"][0]["id"]
    r = await client.patch(f"/api/v1/app/leads/{lid}", headers=h, json={"temperature": "warm", "bhk": "3"})
    assert r.json()["temperature"] == "warm"
    v = (await client.post("/api/v1/app/site-visits", headers=h, json={
        "lead_id": lid, "scheduled_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat()})).json()
    r = await client.post(f"/api/v1/app/site-visits/{v['id']}/outcome", headers=h, json={
        "outcome": "negotiation", "note": "Wants 2% discount",
        "next_followup_at": (datetime.now(UTC) + timedelta(days=1)).isoformat()})
    assert r.json()["outcome"] == "negotiation"
    await client.post("/api/v1/app/bookings", headers=h, json={"lead_id": lid, "booking_value": 6500000})
    closes = (await client.get("/api/v1/app/me/closes", headers=h)).json()
    assert closes["bookings"] == 1
    perf = (await client.get("/api/v1/app/me/performance?period=week", headers=h)).json()
    assert perf["metrics"]["calls_made"] >= 1
    lb = (await client.get("/api/v1/app/me/leaderboard?metric=calls_made&period=today", headers=h)).json()
    assert lb["me"]["rank"] == 1
    assert (await client.post("/api/v1/app/inbox/read", headers=h)).status_code == 200


async def test_org_bookings_exports_calls_reports(client, org):
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    t0 = datetime.now(UTC) - timedelta(hours=1)
    sync = (await client.post("/api/v1/app/calls/sync", headers=s["headers"],
                              json={"calls": [entry(1, "9876500222", "outgoing", t0, 90)]})).json()
    cid = sync["calls"][0]["call_id"]
    a = await login(client, org["owner"])
    h = a["headers"]
    c = (await client.get(f"/api/v1/org/calls/{cid}", headers=h)).json()
    assert c["direction"] == "outgoing" and c["colour"] == "green"
    lid = c["lead_id"]
    b = (await client.post("/api/v1/org/bookings", headers=h, json={"lead_id": lid, "booking_value": 9000000,
                                                                    "unit": "B-1204"})).json()
    assert b["user_id"] == str(org["t1"]["id"])
    assert (await client.get("/api/v1/org/bookings", headers=h)).json()["total"] == 1
    await client.post("/api/v1/org/exports", headers=h, json={"type": "bookings", "format": "csv"})
    assert (await client.get("/api/v1/org/exports", headers=h)).json()["total"] == 1
    assert (await client.get("/api/v1/org/leads/imports", headers=h)).status_code == 200
    prefs = (await client.get("/api/v1/org/reports/preferences", headers=h)).json()
    assert {p["report_type"] for p in prefs} >= {"morning_brief_owner", "evening_report_owner", "weekly_summary"}
    assert (await client.delete(f"/api/v1/org/calls/{cid}/recording", headers=h)).status_code == 204
    _ = uuid
