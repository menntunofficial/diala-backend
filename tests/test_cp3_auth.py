"""Checkpoint 3: auth & accounts."""
from __future__ import annotations

from datetime import timedelta

import pyotp
from sqlalchemy import select, text, update

from app.database import admin_session, raw_session
from app.models_tenancy import RefreshToken, User
from app.utils.time import utcnow
from tests.conftest import PASSWORD, TOTP_SECRET, login, make_tenant, make_user


async def _login_raw(client, email, password, **kw):
    return await client.post("/api/v1/auth/login", json={"email": email, "password": password, **kw},
                             headers=kw.pop("headers", {}) if "headers" in kw else {})


async def test_login_refresh_logout(client, org):
    s = await login(client, org["manager"])
    r = await client.get("/api/v1/auth/me", headers=s["headers"])
    assert r.status_code == 200 and r.json()["user"]["role"] == "manager"
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": s["tokens"]["refresh_token"]})
    assert r.status_code == 200
    new = r.json()
    # rotated: old refresh token reuse kills the family
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": s["tokens"]["refresh_token"]})
    assert r.status_code == 401 and r.json()["error"]["code"] == "refresh_token_reused"
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": new["refresh_token"]})
    assert r.status_code == 401
    s2 = await login(client, org["manager"])
    r = await client.post("/api/v1/auth/logout", json={"refresh_token": s2["tokens"]["refresh_token"]},
                          headers=s2["headers"])
    assert r.status_code == 200
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": s2["tokens"]["refresh_token"]})
    assert r.status_code == 401


async def test_web_refresh_lifetime_12h_app_30d(client, org):
    s = await login(client, org["manager"])
    assert s["tokens"]["refresh_expires_in"] == 12 * 3600
    a = await login(client, org["t1"], device_id="dev-x")
    assert a["tokens"]["refresh_expires_in"] == 30 * 86400


async def test_lockout_after_5_failures(client, org):
    email = org["manager"]["email"]
    for _ in range(5):
        r = await client.post("/api/v1/auth/login", json={"email": email, "password": "wrong-password"})
        assert r.status_code == 401
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 423 and r.json()["error"]["code"] == "account_locked"
    async with raw_session() as db:
        n = (await db.execute(text("select count(*) from audit_log where action='login_failed' and actor_id=:u"),
                              {"u": org["manager"]["id"]})).scalar()
    assert n == 6
    # unlock after 15 minutes
    async with admin_session() as db:
        await db.execute(update(User).where(User.id == org["manager"]["id"])
                         .values(locked_until=utcnow() - timedelta(seconds=1)))
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200


async def test_unknown_email_same_error(client):
    r = await client.post("/api/v1/auth/login", json={"email": "nobody@x.in", "password": "whatever123"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_credentials"


async def test_2fa_required_for_admins(client):
    tid = await make_tenant()
    owner = await make_user(tid, "client_admin", totp=False)
    r = await client.post("/api/v1/auth/login", json={"email": owner["email"], "password": PASSWORD})
    assert r.status_code == 200 and r.json()["two_factor_setup_required"] is True
    h = {"Authorization": "Bearer " + r.json()["access_token"]}
    r = await client.get("/api/v1/org/users", headers=h)
    assert r.json()["error"]["code"] == "two_factor_setup_required"
    r = await client.post("/api/v1/auth/2fa/setup", headers=h)
    secret = r.json()["secret"]
    assert r.json()["qr_svg_base64"]
    r = await client.post("/api/v1/auth/2fa/verify", json={"code": "000000"}, headers=h)
    assert r.status_code == 400
    r = await client.post("/api/v1/auth/2fa/verify", json={"code": pyotp.TOTP(secret).now()}, headers=h)
    assert r.status_code == 200
    body = r.json()
    assert len(body["backup_codes"]) == 10
    h2 = {"Authorization": "Bearer " + body["access_token"]}
    assert (await client.get("/api/v1/org/users", headers=h2)).status_code == 200
    # login now needs a code; backup code works once
    r = await client.post("/api/v1/auth/login", json={"email": owner["email"], "password": PASSWORD})
    assert r.json()["error"]["code"] == "two_factor_required"
    code = body["backup_codes"][0]
    r = await client.post("/api/v1/auth/login", json={"email": owner["email"], "password": PASSWORD,
                                                      "totp_code": code})
    assert r.status_code == 200
    r = await client.post("/api/v1/auth/login", json={"email": owner["email"], "password": PASSWORD,
                                                      "totp_code": code})
    assert r.status_code == 401


async def test_temp_password_flow_and_never_retrievable(client, org):
    admin = await login(client, org["owner"])
    r = await client.post("/api/v1/org/users", headers=admin["headers"], json={
        "name": "New TC", "email": "newtc@acme.in", "role": "telecaller", "team_id": str(org["team_a"])})
    assert r.status_code == 201, r.text
    temp = r.json()["temporary_password"]
    uid = r.json()["user"]["id"]
    # not stored in plain text anywhere, not returned by reads
    async with raw_session() as db:
        dump = (await db.execute(text("select row_to_json(u)::text from users u where id=:i"), {"i": uid})).scalar()
        audit_dump = (await db.execute(text("select string_agg(meta::text, ' ') from audit_log"))).scalar()
    assert temp not in dump and temp not in (audit_dump or "")
    r = await client.get(f"/api/v1/org/users/{uid}", headers=admin["headers"])
    assert "temporary_password" not in r.text and temp not in r.text
    # forced change
    r = await client.post("/api/v1/auth/login", json={"email": "newtc@acme.in", "password": temp})
    assert r.status_code == 200 and r.json()["must_change_password"] is True
    h = {"Authorization": "Bearer " + r.json()["access_token"]}
    r = await client.get("/api/v1/auth/2fa/setup", headers=h)
    r = await client.get("/api/v1/org/settings", headers=h)
    assert r.status_code == 403 and r.json()["error"]["code"] == "password_change_required"
    r = await client.post("/api/v1/auth/password/change", headers=h,
                          json={"current_password": temp, "new_password": "password"})
    assert r.json()["error"]["code"] == "weak_password"
    r = await client.post("/api/v1/auth/password/change", headers=h,
                          json={"current_password": temp, "new_password": "My-own-Pass-2026"})
    assert r.status_code == 200 and r.json()["must_change_password"] is False
    r = await client.post("/api/v1/auth/login", json={"email": "newtc@acme.in", "password": temp})
    assert r.status_code == 401


async def test_temp_password_expires_after_7_days(client, org):
    admin = await login(client, org["owner"])
    r = await client.post(f"/api/v1/org/users/{org['t1']['id']}/reset-password", headers=admin["headers"])
    temp = r.json()["temporary_password"]
    async with admin_session() as db:
        await db.execute(update(User).where(User.id == org["t1"]["id"])
                         .values(temp_password_expires_at=utcnow() - timedelta(minutes=1)))
    r = await client.post("/api/v1/auth/login", json={"email": org["t1"]["email"], "password": temp})
    assert r.json()["error"]["code"] == "temp_password_expired"


async def test_admin_reset_revokes_tokens(client, org):
    tc = await login(client, org["t2"])
    admin = await login(client, org["owner"])
    r = await client.post(f"/api/v1/org/users/{org['t2']['id']}/reset-password", headers=admin["headers"])
    assert r.status_code == 200 and r.json()["temporary_password"]
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": tc["tokens"]["refresh_token"]})
    assert r.status_code == 401
    async with raw_session() as db:
        acts = set((await db.execute(text("select action from audit_log where target_id=:t"),
                                     {"t": str(org["t2"]["id"])})).scalars())
    assert {"password_reset", "temp_password_issued"} <= acts
    # client admins cannot reset other client admins
    other = await make_user(org["tenant_id"], "client_admin")
    r = await client.post(f"/api/v1/org/users/{other['id']}/reset-password", headers=admin["headers"])
    assert r.status_code == 403


async def test_password_change_revokes_other_sessions(client, org):
    a = await login(client, org["manager"])
    b = await login(client, org["manager"])
    r = await client.post("/api/v1/auth/password/change", headers=a["headers"],
                          json={"current_password": PASSWORD, "new_password": "Another-Strong-1"})
    assert r.status_code == 200
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": b["tokens"]["refresh_token"]})
    assert r.status_code == 401


async def test_android_login_only_telecallers_and_device_binding(client, org):
    r = await client.post("/api/v1/auth/login", json={"email": org["manager"]["email"], "password": PASSWORD,
                                                      "client": "app", "device_id": "d1"},
                          headers={"X-Device-Id": "d1", "X-App-Version": "100"})
    assert r.json()["error"]["code"] == "app_login_not_allowed"
    s = await login(client, org["t1"], device_id="phone-1")
    r = await client.get("/api/v1/auth/me", headers=s["headers"])
    assert r.status_code == 200
    # mismatched header -> 403
    h = dict(s["headers"]); h["X-Device-Id"] = "other"
    r = await client.get("/api/v1/auth/me", headers=h)
    assert r.json()["error"]["code"] == "device_mismatch"
    # new phone -> change request
    r = await client.post("/api/v1/auth/login", json={"email": org["t1"]["email"], "password": PASSWORD,
                                                      "client": "app", "device_id": "phone-2"},
                          headers={"X-Device-Id": "phone-2", "X-App-Version": "100"})
    assert r.json()["error"]["code"] == "device_change_pending"
    admin = await login(client, org["owner"])
    reqs = (await client.get("/api/v1/org/device-requests", headers=admin["headers"])).json()
    assert len(reqs) == 1 and reqs[0]["new_device_id"] == "phone-2"
    r = await client.post(f"/api/v1/org/device-requests/{reqs[0]['id']}/approve", headers=admin["headers"])
    assert r.json()["status"] == "approved"
    # old phone session is dead, new phone logs in
    r = await client.get("/api/v1/auth/me", headers=s["headers"])
    assert r.json()["error"]["code"] == "device_revoked"
    s2 = await login(client, org["t1"], device_id="phone-2")
    assert (await client.get("/api/v1/auth/me", headers=s2["headers"])).status_code == 200


async def test_version_gate(client, org):
    r = await client.post("/api/v1/auth/login", json={"email": org["t1"]["email"], "password": PASSWORD,
                                                      "client": "app", "device_id": "d1"},
                          headers={"X-Device-Id": "d1", "X-App-Version": "0"})
    assert r.status_code == 426 and r.json()["error"]["code"] == "app_update_required"
    r = await client.get("/api/v1/auth/app/version-check", headers={"X-App-Version": "0"})
    assert r.status_code == 200 and r.json()["update_required"] is True


async def test_seat_limit_enforced(client):
    tid = await make_tenant(seats=2)
    owner = await make_user(tid, "client_admin")
    admin = await login(client, owner)
    for i in range(2):
        r = await client.post("/api/v1/org/users", headers=admin["headers"],
                              json={"name": f"T{i}", "email": f"t{i}@seat.in", "role": "telecaller"})
        assert r.status_code == 201
    r = await client.post("/api/v1/org/users", headers=admin["headers"],
                          json={"name": "T3", "email": "t3@seat.in", "role": "telecaller"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "seat_limit_reached"
    # managers do not use seats
    r = await client.post("/api/v1/org/users", headers=admin["headers"],
                          json={"name": "M", "email": "m@seat.in", "role": "manager"})
    assert r.status_code == 201
    # deactivation frees a seat
    users = (await client.get("/api/v1/org/users?role=telecaller", headers=admin["headers"])).json()["items"]
    mgr = (await client.get("/api/v1/org/users?role=manager", headers=admin["headers"])).json()["items"][0]
    r = await client.post(f"/api/v1/org/users/{users[0]['id']}/deactivate", headers=admin["headers"],
                          json={"reassign_to": mgr["id"]})
    assert r.status_code == 200 and r.json()["seat_freed"] is True
    r = await client.post("/api/v1/org/users", headers=admin["headers"],
                          json={"name": "T3", "email": "t3@seat.in", "role": "telecaller"})
    assert r.status_code == 201


async def test_deactivate_revokes_and_blocks(client, org):
    tc = await login(client, org["t2"])
    admin = await login(client, org["owner"])
    r = await client.post(f"/api/v1/org/users/{org['t2']['id']}/deactivate", headers=admin["headers"],
                          json={"reassign_to": str(org["t1"]["id"])})
    assert r.status_code == 200
    assert (await client.get("/api/v1/auth/me", headers=tc["headers"])).status_code == 401
    r = await client.post("/api/v1/auth/login", json={"email": org["t2"]["email"], "password": PASSWORD})
    assert r.json()["error"]["code"] == "account_inactive"
    async with admin_session() as db:
        live = (await db.execute(select(RefreshToken).where(RefreshToken.user_id == org["t2"]["id"],
                                                            RefreshToken.revoked_at.is_(None)))).scalars().all()
    assert live == []


async def test_super_admin_first_login_forced_flow(client):
    from app.cli.create_super_admin import create
    await create("root@menntun.test", "Root", "Initial#Pass2026", None)
    r = await client.post("/api/v1/auth/login", json={"email": "root@menntun.test", "password": "Initial#Pass2026"})
    body = r.json()
    assert body["must_change_password"] and body["two_factor_setup_required"]
    h = {"Authorization": "Bearer " + body["access_token"]}
    assert (await client.get("/api/v1/admin/kpis", headers=h)).json()["error"]["code"] == "password_change_required"
    r = await client.post("/api/v1/auth/password/change", headers=h,
                          json={"current_password": "Initial#Pass2026", "new_password": "Root-New-Pass-26"})
    h = {"Authorization": "Bearer " + r.json()["access_token"]}
    assert (await client.get("/api/v1/admin/kpis", headers=h)).json()["error"]["code"] == "two_factor_setup_required"
    secret = (await client.post("/api/v1/auth/2fa/setup", headers=h)).json()["secret"]
    r = await client.post("/api/v1/auth/2fa/verify", headers=h, json={"code": pyotp.TOTP(secret).now()})
    h = {"Authorization": "Bearer " + r.json()["access_token"]}
    assert (await client.get("/api/v1/admin/kpis", headers=h)).status_code == 200
