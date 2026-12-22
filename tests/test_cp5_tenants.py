"""Checkpoint 5: tenants & super admin core, settings, plans, support access, audit."""
from __future__ import annotations

from sqlalchemy import text

from app.database import raw_session
from tests.conftest import login, make_user


async def _sa(client):
    sa = await make_user(None, "super_admin")
    return await login(client, sa)


async def test_tenant_create_list_detail_update(client):
    s = await _sa(client)
    r = await client.post("/api/v1/admin/tenants", headers=s["headers"], json={
        "name": "Acme Realty", "plan": "pro", "seats_paid": 5, "trial_days": 14,
        "owner": {"name": "Asha", "email": "asha@acme.in", "phone": "9812345678"}})
    assert r.status_code == 201, r.text
    body = r.json()
    tid = body["tenant"]["id"]
    temp = body["owner_temporary_password"]
    assert body["tenant"]["status"] == "trial" and len(temp) >= 12
    # owner logs in with temp password and must change it
    r = await client.post("/api/v1/auth/login", json={"email": "asha@acme.in", "password": temp})
    assert r.json()["must_change_password"] is True
    lst = (await client.get("/api/v1/admin/tenants", headers=s["headers"])).json()
    assert lst["total"] == 1 and lst["items"][0]["seats_paid"] == 5 and lst["items"][0]["seats_used"] == 0
    d = (await client.get(f"/api/v1/admin/tenants/{tid}", headers=s["headers"])).json()
    assert d["owner"]["email"] == "asha@acme.in" and d["subscription"]["status"] == "trial"
    assert "temporary_password" not in str(d)
    r = await client.patch(f"/api/v1/admin/tenants/{tid}", headers=s["headers"], json={"seats_paid": 8,
                                                                                       "ai_minutes_cap": 3000})
    assert r.json()["seats_paid"] == 8 and r.json()["ai_minutes_cap"] == 3000
    async with raw_session() as db:
        tags = (await db.execute(text("select count(*) from tags where tenant_id=:t"), {"t": tid})).scalar()
    assert tags > 40


async def test_suspend_read_only_reactivate_close(client, org):
    s = await _sa(client)
    adm = await login(client, org["owner"])
    tid = org["tenant_id"]
    r = await client.post(f"/api/v1/admin/tenants/{tid}/suspend", headers=s["headers"], json={"reason": "unpaid"})
    assert r.json()["status"] == "suspended"
    assert (await client.get("/api/v1/org/users", headers=adm["headers"])).status_code == 200
    r = await client.post("/api/v1/org/teams", headers=adm["headers"], json={"name": "New"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "tenant_suspended"
    r = await client.post(f"/api/v1/admin/tenants/{tid}/reactivate", headers=s["headers"], json={})
    assert r.json()["status"] == "active"
    assert (await client.post("/api/v1/org/teams", headers=adm["headers"], json={"name": "New"})).status_code == 201
    r = await client.post(f"/api/v1/admin/tenants/{tid}/close", headers=s["headers"], json={"reason": "left"})
    assert r.json()["status"] == "closed"
    assert (await client.get("/api/v1/org/users", headers=adm["headers"])).status_code == 403


async def test_subscription_and_payments(client, org):
    s = await _sa(client)
    tid = org["tenant_id"]
    r = await client.put(f"/api/v1/admin/tenants/{tid}/subscription", headers=s["headers"], json={
        "plan": "basic", "seats": 4, "period_start": "2026-12-01", "period_end": "2026-12-20", "status": "overdue",
        "amount_inr": 1996})
    assert r.status_code == 200 and r.json()["plan"] == "basic"
    d = (await client.get(f"/api/v1/admin/tenants/{tid}", headers=s["headers"])).json()
    assert d["status"] == "past_due" and d["plan"] == "basic" and d["seats_paid"] == 4
    r = await client.post(f"/api/v1/admin/tenants/{tid}/payments", headers=s["headers"], json={
        "amount": 1996, "date": "2026-12-15", "mode": "upi", "reference": "UPI-123"})
    assert r.status_code == 201
    d = (await client.get(f"/api/v1/admin/tenants/{tid}", headers=s["headers"])).json()
    assert d["subscription"]["status"] == "active" and d["status"] == "active"
    ren = (await client.get("/api/v1/admin/subscriptions/renewals?days=30", headers=s["headers"])).json()
    assert any(x["tenant_id"] == str(tid) for x in ren["due"] + ren["overdue"])
    k = (await client.get("/api/v1/admin/kpis", headers=s["headers"])).json()
    assert k["paid_seats"] == 4 and k["mrr_inr"] == 4 * 499.0
    hist = (await client.get(f"/api/v1/admin/tenants/{tid}/subscription", headers=s["headers"])).json()
    assert len(hist["history"]) == 2
    pays = (await client.get(f"/api/v1/admin/tenants/{tid}/payments", headers=s["headers"])).json()
    assert pays["total"] == 1
    bym = (await client.get("/api/v1/admin/revenue-by-month?months=3", headers=s["headers"])).json()
    assert len(bym) == 3


async def test_plans_config(client):
    s = await _sa(client)
    plans = (await client.get("/api/v1/admin/plans", headers=s["headers"])).json()
    assert {p["code"] for p in plans} == {"basic", "pro"}
    r = await client.patch("/api/v1/admin/plans/pro", headers=s["headers"], json={"price_per_seat_inr": 1199,
                                                                                 "trial_days": 7})
    assert r.json()["price_per_seat_inr"] == "1199.00" and r.json()["trial_days"] == 7
    await client.patch("/api/v1/admin/plans/pro", headers=s["headers"], json={"price_per_seat_inr": 999,
                                                                             "trial_days": 14})


async def test_settings_update_and_validation(client, org):
    adm = await login(client, org["owner"])
    r = await client.patch("/api/v1/org/settings", headers=adm["headers"], json={
        "working_hours": {"mon": {"start": "10:00", "end": "19:00", "off": False}},
        "alert_thresholds": {"missed_return": {"green_max_min": 10}}, "leaderboard_visible_to_telecallers": False,
        "summary_language": "hi"})
    assert r.status_code == 200, r.text
    st = r.json()
    assert st["tenant"]["working_hours"]["mon"]["start"] == "10:00"
    assert st["tenant"]["working_hours"]["tue"]["start"] == "09:30"
    assert st["settings"]["alert_thresholds"]["missed_return"] == {"green_max_min": 10, "yellow_max_min": 60}
    assert st["tenant"]["summary_language"] == "hi"
    r = await client.patch("/api/v1/org/settings", headers=adm["headers"], json={
        "working_hours": {"mon": {"start": "19:00", "end": "10:00"}}})
    assert r.status_code == 400
    r = await client.post("/api/v1/org/settings/projects", headers=adm["headers"], json={"name": "Skyline Towers"})
    assert r.status_code == 201
    r = await client.post("/api/v1/org/settings/tags", headers=adm["headers"],
                          json={"name": "VIP", "category": "custom", "colour": "purple"})
    tag_id = r.json()["id"]
    sys_tag = next(t for t in (await client.get("/api/v1/org/settings/tags?category=call_result",
                                                headers=adm["headers"])).json() if t["system"])
    r = await client.delete(f"/api/v1/org/settings/lookups/tags/{sys_tag['id']}", headers=adm["headers"])
    assert r.status_code == 409
    r = await client.delete(f"/api/v1/org/settings/lookups/tags/{tag_id}", headers=adm["headers"])
    assert r.status_code == 204
    r = await client.post("/api/v1/org/settings/targets", headers=adm["headers"], json={
        "scope": "user", "scope_id": str(org["t1"]["id"]), "period": "day", "metric": "calls_made", "value": 120,
        "effective_from": "2026-12-01"})
    assert r.status_code == 201 and r.json()["value"] == 120
    r = await client.post("/api/v1/org/settings/commission-slabs", headers=adm["headers"],
                          json={"name": "bad", "rules": {"type": "weird"}})
    assert r.status_code == 400


async def test_support_access_grant_flow(client, org):
    s = await _sa(client)
    adm = await login(client, org["owner"])
    tid = org["tenant_id"]
    h = dict(s["headers"]); h["X-Tenant-Id"] = str(tid)
    r = await client.get("/api/v1/org/users", headers=h)
    assert r.status_code == 403 and r.json()["error"]["code"] == "support_access_required"
    g = (await client.post("/api/v1/admin/support-access", headers=s["headers"],
                           json={"tenant_id": str(tid), "reason": "Missing recordings issue", "hours": 2})).json()
    assert g["status"] == "pending"
    assert (await client.get("/api/v1/org/users", headers=h)).status_code == 403
    r = await client.post(f"/api/v1/org/support-access/{g['id']}/decide", headers=adm["headers"],
                          json={"decision": "approve"})
    assert r.json()["status"] == "approved"
    r = await client.get("/api/v1/org/users", headers=h)
    assert r.status_code == 200 and r.json()["total"] >= 5
    # read-only
    r = await client.post("/api/v1/org/teams", headers=h, json={"name": "x"})
    assert r.status_code == 403
    await client.post(f"/api/v1/org/support-access/{g['id']}/revoke", headers=adm["headers"])
    assert (await client.get("/api/v1/org/users", headers=h)).status_code == 403
    async with raw_session() as db:
        acts = set((await db.execute(text("select action from audit_log where tenant_id=:t"), {"t": tid})).scalars())
    assert {"support_access_start", "support_access_end"} <= acts


async def test_audit_rows_for_admin_actions(client, org):
    s = await _sa(client)
    adm = await login(client, org["owner"])
    tid = org["tenant_id"]
    await client.post(f"/api/v1/admin/tenants/{tid}/suspend", headers=s["headers"], json={})
    await client.post(f"/api/v1/admin/tenants/{tid}/reactivate", headers=s["headers"], json={})
    await client.put(f"/api/v1/admin/tenants/{tid}/subscription", headers=s["headers"], json={
        "plan": "pro", "seats": 10, "period_start": "2026-12-01", "period_end": "2027-01-01", "status": "active"})
    await client.patch("/api/v1/org/settings", headers=adm["headers"], json={"track_working_hours_only": True})
    await client.patch(f"/api/v1/org/users/{org['t1']['id']}", headers=adm["headers"],
                       json={"team_id": str(org["team_b"])})
    owner2 = await make_user(tid, "client_admin")
    await client.post(f"/api/v1/admin/users/{owner2['id']}/reset-password", headers=s["headers"])
    await client.post("/api/v1/auth/login", json={"email": org["t2"]["email"], "password": "nope-nope-1"})
    async with raw_session() as db:
        acts = set((await db.execute(text("select action from audit_log"))).scalars())
    for a in ("tenant_status_changed", "billing_changed", "settings_changed", "role_team_changed",
              "password_reset", "temp_password_issued", "login", "login_failed"):
        assert a in acts, a
    r = await client.get(f"/api/v1/admin/audit?tenant_id={tid}", headers=s["headers"])
    assert r.json()["total"] >= 6


async def test_create_second_super_admin_and_reset(client):
    s = await _sa(client)
    r = await client.post("/api/v1/admin/super-admins", headers=s["headers"],
                          json={"name": "Ops Two", "email": "ops2@menntun.in"})
    assert r.status_code == 201 and r.json()["temporary_password"]
    uid = r.json()["user"]["id"]
    r = await client.post(f"/api/v1/admin/users/{uid}/reset-password", headers=s["headers"])
    assert r.status_code == 200 and r.json()["temporary_password"]
