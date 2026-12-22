"""Checkpoint 10: dashboard APIs with global filters, pagination, sorting, colours;
response shapes validated against the published OpenAPI schema; role scoping."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import jsonschema
import pytest

from tests.conftest import app_ready, login
from tests.test_cp7_ingestion import _set_sim, entry

UTC = timezone.utc
DASH = ["home", "telecallers", "calls", "leads", "followups", "wins", "attendance", "shared-customers"]


async def _seed_calls(client, org):
    for i, (k, dev) in enumerate((("t1", "dev-a"), ("t2", "dev-b"), ("t3", "dev-c"))):
        await _set_sim(org, k)
        s = await app_ready(client, org[k], dev)
        t0 = datetime.now(UTC) - timedelta(minutes=50)
        calls = [entry(1, f"98765{i}0001", "outgoing", t0, 120),
                 entry(2, f"98765{i}0002", "outgoing", t0 + timedelta(minutes=3), 0),
                 entry(3, f"98765{i}0003", "missed", t0 + timedelta(minutes=5), 0)]
        r = await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": calls})
        assert r.status_code == 200, r.text


def _schema_for(openapi, path):
    ref = openapi["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    name = ref.rsplit("/", 1)[-1]
    comps = openapi["components"]["schemas"]
    schema = dict(comps[name])
    schema["components"] = {"schemas": comps}

    def fix(o):
        if isinstance(o, dict):
            return {k: (v.replace("#/components/schemas/", "#/components/schemas/") if k == "$ref" else fix(v))
                    for k, v in o.items()}
        if isinstance(o, list):
            return [fix(x) for x in o]
        return o
    return fix(schema)


async def test_dashboards_shapes_match_openapi(client, org):
    await _seed_calls(client, org)
    adm = await login(client, org["owner"])
    openapi = (await client.get("/api/openapi.json")).json()
    for name in DASH:
        path = f"/api/v1/org/dashboard/{name}"
        r = await client.get(path, headers=adm["headers"])
        assert r.status_code == 200, (name, r.text)
        jsonschema.validate(r.json(), _schema_for(openapi, path))


async def test_home_values_and_colours(client, org):
    await _seed_calls(client, org)
    adm = await login(client, org["owner"])
    h = (await client.get("/api/v1/org/dashboard/home?range=today", headers=adm["headers"])).json()
    t = {x["key"]: x for x in h["tiles"]}
    assert t["calls_made"]["value"] == 6 and t["connected"]["value"] == 3 and t["missed"]["value"] == 3
    assert t["calls_made"]["colour"] == "red"  # 6 of default target 3x100
    assert t["missed"]["colour"] == "red" and "not returned" in t["missed"]["colour_reason"]
    assert len(h["telecaller_status"]) == 3 and len(h["calls_by_hour"]) == 24
    assert sum(p["today"] for p in h["calls_by_hour"]) == 6


async def test_manager_sees_only_team_and_filters(client, org):
    await _seed_calls(client, org)
    mgr = await login(client, org["manager"])
    h = (await client.get("/api/v1/org/dashboard/home", headers=mgr["headers"])).json()
    assert {x["name"] for x in h["telecaller_status"]} == {"Ravi", "Sita"}
    assert {x["key"]: x for x in h["tiles"]}["calls_made"]["value"] == 4
    t = (await client.get("/api/v1/org/dashboard/telecallers", headers=mgr["headers"])).json()
    assert {r["name"] for r in t["table"]} == {"Ravi", "Sita"}
    assert "calls_made" in t["table"][0]["colours"]
    # telecaller filter outside the team returns nothing
    t = (await client.get(f"/api/v1/org/dashboard/telecallers?user_id={org['t3']['id']}",
                          headers=mgr["headers"])).json()
    assert t["table"] == []
    calls = (await client.get("/api/v1/org/calls?size=2&sort=-duration_seconds", headers=mgr["headers"])).json()
    assert calls["total"] == 6 and len(calls["items"]) == 2 and calls["has_more"]
    assert calls["items"][0]["duration_seconds"] == 120
    r = await client.get("/api/v1/org/calls?sort=bogus", headers=mgr["headers"])
    assert r.status_code == 400
    adm = await login(client, org["owner"])
    c = (await client.get(f"/api/v1/org/calls?team_id={org['team_b']}", headers=adm["headers"])).json()
    assert c["total"] == 3


async def test_telecaller_cannot_call_org_endpoints(client, org):
    tc = await login(client, org["t1"])
    for name in DASH + ["ai-insights"]:
        assert (await client.get(f"/api/v1/org/dashboard/{name}", headers=tc["headers"])).status_code == 403
    for p in ("/api/v1/org/calls", "/api/v1/org/leads", "/api/v1/org/alerts", "/api/v1/org/exports"):
        assert (await client.get(p, headers=tc["headers"])).status_code == 403


async def test_recording_url_audited_and_delete(client, org):
    import httpx
    from sqlalchemy import text
    from app.database import raw_session
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    t0 = datetime.now(UTC) - timedelta(minutes=20)
    sync = (await client.post("/api/v1/app/calls/sync", headers=s["headers"],
                              json={"calls": [entry(1, "9876512345", "outgoing", t0, 30)]})).json()
    cid = sync["calls"][0]["call_id"]
    up = (await client.post("/api/v1/app/recordings/upload-url", headers=s["headers"], json={
        "call_id": cid, "file_name": "a.m4a", "content_type": "audio/mp4", "size_bytes": 3})).json()
    async with httpx.AsyncClient() as raw:
        await raw.put(up["url"], content=b"abc", headers=up["headers"])
    await client.post("/api/v1/app/recordings/complete", headers=s["headers"], json={
        "call_id": cid, "s3_key": up["s3_key"], "size_bytes": 3, "duration_seconds": 30, "file_name": "a.m4a",
        "file_timestamp": t0.isoformat()})
    mgr = await login(client, org["manager_b"])
    assert (await client.get(f"/api/v1/org/calls/{cid}/recording-url", headers=mgr["headers"])).status_code == 404
    mgr = await login(client, org["manager"])
    r = await client.get(f"/api/v1/org/calls/{cid}/recording-url", headers=mgr["headers"])
    assert r.status_code == 200 and "X-Amz-Signature" in r.json()["url"] and r.json()["expires_in"] == 900
    assert (await client.delete(f"/api/v1/org/calls/{cid}/recording", headers=mgr["headers"])).status_code == 403
    adm = await login(client, org["owner"])
    assert (await client.delete(f"/api/v1/org/calls/{cid}/recording", headers=adm["headers"])).status_code == 204
    async with raw_session() as db:
        acts = (await db.execute(text("select action from audit_log where target_id=:c"), {"c": cid})).scalars().all()
    assert "recording_played" in acts and "delete" in acts


async def test_alerts_list_ack_resolve(client, org):
    await _seed_calls(client, org)
    from app.database import tenant_session
    from app.models_tenancy import Tenant
    from app.services.watchers import missed_call_watch
    async with tenant_session(org["tenant_id"]) as db:
        t = await db.get(Tenant, org["tenant_id"])
        await missed_call_watch(db, t, now=datetime.now(UTC) + timedelta(minutes=20))
    mgr = await login(client, org["manager"])
    al = (await client.get("/api/v1/org/alerts?type=missed_call_not_returned", headers=mgr["headers"])).json()
    assert al["total"] == 2 and all(a["message"].startswith("Diala noticed") for a in al["items"])
    a0 = al["items"][0]["id"]
    assert (await client.post(f"/api/v1/org/alerts/{a0}/acknowledge", headers=mgr["headers"])).json()["status"] == "acknowledged"
    assert (await client.post(f"/api/v1/org/alerts/{a0}/resolve", headers=mgr["headers"])).json()["status"] == "resolved"
    assert (await client.get("/api/v1/org/alerts?type=missed_call_not_returned",
                             headers=mgr["headers"])).json()["total"] == 1


@pytest.mark.parametrize("rng", ["today", "yesterday", "this_week", "this_month", "last_30_days"])
async def test_global_filter_ranges(client, org, rng):
    adm = await login(client, org["owner"])
    r = await client.get(f"/api/v1/org/dashboard/calls?range={rng}", headers=adm["headers"])
    assert r.status_code == 200 and r.json()["filters"]["timezone"] == "Asia/Kolkata"
