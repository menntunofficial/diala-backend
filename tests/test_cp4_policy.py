"""Checkpoint 4: central policy, one test per row of the section 4 matrix,
plus HTTP-level checks of the same rules."""
from __future__ import annotations

import pytest

from app.enums import Role
from app.services.policy import MATRIX, Cap, allowed, scope_for
from tests.conftest import login, make_user

T, M, A, SA = Role.telecaller, Role.manager, Role.client_admin, Role.super_admin

EXPECTED = {
    # capability:                  telecaller   manager    client_admin   super_admin
    Cap.own_records:               ("own",      "team",    "tenant",      "grant"),
    Cap.others_records:            ("none",     "team",    "tenant",      "grant"),
    Cap.play_recordings:           ("own",      "team",    "tenant",      "grant"),
    Cap.delete_recording:          ("none",     "none",    "tenant",      "none"),
    Cap.manage_leads:              ("none",     "team",    "tenant",      "none"),
    Cap.decide_shared:             ("none",     "team",    "tenant",      "none"),
    Cap.export:                    ("none",     "team",    "tenant",      "none"),
    Cap.leaderboard:               ("if_allowed", "team",  "tenant",      "none"),
    Cap.settings:                  ("none",     "suggest", "tenant",      "all"),
    Cap.manage_users:              ("none",     "none",    "tenant",      "all"),
    Cap.subscription:              ("none",     "none",    "read",        "all"),
    Cap.usage:                     ("own",      "team",    "tenant",      "all"),
    Cap.audit:                     ("none",     "none",    "tenant",      "all"),
    Cap.support_content:           ("none",     "none",    "grant_giver", "grant"),
}


@pytest.mark.parametrize("cap", list(EXPECTED))
def test_matrix_row(cap):
    for role, want in zip((T, M, A, SA), EXPECTED[cap]):
        assert scope_for(role, cap) == want, (cap, role)


def test_matrix_complete():
    assert set(MATRIX) == set(EXPECTED) | {Cap.own_records_write}
    assert scope_for(T, Cap.own_records_write) == "own" and not allowed(M, Cap.own_records_write)


def test_support_subrole_only_usage():
    for cap in Cap:
        s = scope_for(SA, cap, "support")
        assert (s != "none") == (cap == Cap.usage), cap


async def test_http_role_walls(client, org):
    tc = await login(client, org["t1"])
    mgr = await login(client, org["manager"])
    adm = await login(client, org["owner"])
    # telecaller cannot reach org endpoints
    for path in ("/api/v1/org/users", "/api/v1/org/settings", "/api/v1/org/devices"):
        assert (await client.get(path, headers=tc["headers"])).status_code == 403, path
    # managers cannot create users, change settings, reset passwords
    r = await client.post("/api/v1/org/users", headers=mgr["headers"],
                          json={"name": "x", "email": "x@y.in", "role": "telecaller"})
    assert r.status_code == 403
    r = await client.patch("/api/v1/org/settings", headers=mgr["headers"], json={"track_working_hours_only": True})
    assert r.status_code == 403
    # managers may suggest
    r = await client.post("/api/v1/org/settings/suggestions", headers=mgr["headers"],
                          json={"area": "targets", "suggestion": "Raise daily calls to 120"})
    assert r.status_code == 201 and r.json()["sent_to"] == 1
    # manager sees only own team users
    names = {u["name"] for u in (await client.get("/api/v1/org/users", headers=mgr["headers"])).json()["items"]}
    assert "Ravi" in names and "Sita" in names and "Kiran" not in names
    r = await client.get(f"/api/v1/org/users/{org['t3']['id']}", headers=mgr["headers"])
    assert r.status_code == 404
    # client admin sees everyone
    names = {u["name"] for u in (await client.get("/api/v1/org/users", headers=adm["headers"])).json()["items"]}
    assert {"Ravi", "Sita", "Kiran"} <= names
    # nobody but super admins reaches /admin
    for h in (tc, mgr, adm):
        assert (await client.get("/api/v1/admin/kpis", headers=h["headers"])).status_code == 403


async def test_support_subrole_http(client, org):
    sup = await make_user(None, "super_admin", sub_role="support")
    s = await login(client, sup)
    assert (await client.get("/api/v1/admin/system-health", headers=s["headers"])).status_code == 200
    assert (await client.get("/api/v1/admin/devices", headers=s["headers"])).status_code == 200
    assert (await client.get("/api/v1/admin/audit", headers=s["headers"])).status_code == 403
    r = await client.post("/api/v1/admin/tenants", headers=s["headers"], json={
        "name": "X", "owner": {"name": "o", "email": "o@x.in"}})
    assert r.status_code == 403
