"""Checkpoint 14: plans & subscriptions (manual), gating, reminders, manual suspension."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import update

from app.database import admin_session
from app.models_tenancy import Tenant
from app.utils.time import local_today
from tests.conftest import app_ready, login, make_user
from tests.test_cp12_ai import _call


async def _sa(client):
    return await login(client, await make_user(None, "super_admin"))


async def test_basic_plan_blocked_from_ai(client, org):
    s = await _sa(client)
    tid = org["tenant_id"]
    today = local_today("Asia/Kolkata")
    await client.put(f"/api/v1/admin/tenants/{tid}/subscription", headers=s["headers"], json={
        "plan": "basic", "seats": 10, "period_start": today.isoformat(),
        "period_end": (today + timedelta(days=30)).isoformat(), "status": "active"})
    adm = await login(client, org["owner"])
    mgr = await login(client, org["manager"])
    r = await client.get("/api/v1/org/dashboard/ai-insights", headers=mgr["headers"])
    assert r.status_code == 402 and r.json()["error"]["code"] == "plan_required"
    cid, _ = await _call(tid, org["t1"]["id"])
    assert (await client.post(f"/api/v1/org/calls/{cid}/transcript", headers=adm["headers"])).status_code == 402
    tc = await app_ready(client, org["t1"])
    assert (await client.get(f"/api/v1/app/calls/{cid}/ai-suggestion", headers=tc["headers"])).status_code == 402


async def test_seat_limit_follows_subscription(client, org):
    s = await _sa(client)
    tid = org["tenant_id"]
    today = local_today("Asia/Kolkata")
    adm = await login(client, org["owner"])
    await client.put(f"/api/v1/admin/tenants/{tid}/subscription", headers=s["headers"], json={
        "plan": "pro", "seats": 3, "period_start": today.isoformat(),
        "period_end": (today + timedelta(days=30)).isoformat(), "status": "active"})
    r = await client.post("/api/v1/org/users", headers=adm["headers"],
                          json={"name": "X", "email": "x4@acme.in", "role": "telecaller"})
    assert r.status_code == 409  # 3 telecallers already active
    await client.put(f"/api/v1/admin/tenants/{tid}/subscription", headers=s["headers"], json={
        "plan": "pro", "seats": 4, "period_start": today.isoformat(),
        "period_end": (today + timedelta(days=30)).isoformat(), "status": "active"})
    r = await client.post("/api/v1/org/users", headers=adm["headers"],
                          json={"name": "X", "email": "x4@acme.in", "role": "telecaller"})
    assert r.status_code == 201
    sub = (await client.get("/api/v1/org/subscription", headers=adm["headers"])).json()
    assert sub["seats_paid"] == 4 and sub["seats_used"] == 4 and sub["plan"] == "pro"
    mgr = await login(client, org["manager"])
    assert (await client.get("/api/v1/org/subscription", headers=mgr["headers"])).status_code == 403


async def test_reminders_never_suspend(client, org, monkeypatch):
    from app.services import digest, ops_alerts
    sent = []

    async def fake_send(topic, subject, message, **kw):
        sent.append((topic, subject, message))
        return True
    monkeypatch.setattr(ops_alerts, "send", fake_send)
    s = await _sa(client)
    tid = org["tenant_id"]
    today = local_today("Asia/Kolkata")
    await client.put(f"/api/v1/admin/tenants/{tid}/subscription", headers=s["headers"], json={
        "plan": "pro", "seats": 10, "period_start": (today - timedelta(days=40)).isoformat(),
        "period_end": (today - timedelta(days=2)).isoformat(), "status": "overdue"})
    out = await digest.subscription_reminders()
    assert out == {"due": 0, "overdue": 1}
    assert any(t == "billing" and "OVERDUE" in m for t, _, m in sent)
    d = (await client.get(f"/api/v1/admin/tenants/{tid}", headers=s["headers"])).json()
    assert d["status"] == "past_due"  # reminded, not suspended
    adm = await login(client, org["owner"])
    assert (await client.post("/api/v1/org/teams", headers=adm["headers"], json={"name": "Z"})).status_code == 201
    # manual suspension -> read-only
    await client.post(f"/api/v1/admin/tenants/{tid}/suspend", headers=s["headers"], json={"reason": "unpaid"})
    assert (await client.post("/api/v1/org/teams", headers=adm["headers"], json={"name": "Y"})).status_code == 403
    assert (await client.get("/api/v1/org/teams", headers=adm["headers"])).status_code == 200


async def test_billing_changes_audited_and_sns(client, org, monkeypatch):
    from app.services import ops_alerts
    notes = []
    monkeypatch.setattr(ops_alerts, "notify", lambda topic, subject, message, **kw: notes.append(topic))
    s = await _sa(client)
    tid = org["tenant_id"]
    today = local_today("Asia/Kolkata")
    await client.put(f"/api/v1/admin/tenants/{tid}/subscription", headers=s["headers"], json={
        "plan": "pro", "seats": 10, "period_start": today.isoformat(),
        "period_end": (today + timedelta(days=90)).isoformat(), "status": "active", "amount_inr": 29970})
    await client.post(f"/api/v1/admin/tenants/{tid}/payments", headers=s["headers"], json={
        "amount": 29970, "date": today.isoformat(), "mode": "cheque", "reference": "CHQ-1"})
    assert notes.count("billing") == 2
    adm = await login(client, org["owner"])
    acts = [a["action"] for a in (await client.get("/api/v1/org/audit", headers=adm["headers"])).json()["items"]]
    assert acts.count("billing_changed") == 2
