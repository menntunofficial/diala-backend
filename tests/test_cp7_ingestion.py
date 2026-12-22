"""Checkpoint 7: Android ingestion."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import text

from app.database import admin_session, raw_session
from app.models_calls import Call
from app.services.ingestion import match_recording
from tests.conftest import app_ready, login

UTC = timezone.utc


def entry(i, number, direction, start, duration, sub="2"):
    return {"device_call_id": f"cl-{i}", "number": number, "direction": direction, "subscription_id": sub,
            "sim_slot": 1, "started_at": start.isoformat(), "duration": duration, "ring_seconds": 5}


async def _set_sim(org, user="t1", sub="2"):
    from sqlalchemy import update
    from app.models_tenancy import User
    async with admin_session() as db:
        await db.execute(update(User).where(User.id == org[user]["id"]).values(work_sim_subscription_id=sub))


async def test_consent_and_setup_gate(client, org):
    s = await login(client, org["t1"], device_id="dev-1")
    r = await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": []})
    assert r.json()["error"]["code"] == "consent_required"
    await client.post("/api/v1/app/consent", headers=s["headers"], json={"text_version": "v1"})
    r = await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": []})
    assert r.json()["error"]["code"] == "setup_required"
    r = await client.post("/api/v1/app/setup-check", headers=s["headers"], json={
        "permissions": {"call_log": True, "phone_state": True, "storage": False}, "recorder_enabled": False,
        "battery_optimisation_off": True, "work_sim_detected": True})
    assert r.json()["passed"] is False and "recorder_enabled" in r.json()["failed_checks"]
    cfg = (await client.get("/api/v1/app/config", headers=s["headers"])).json()
    assert cfg["whatsapp_enabled"] is False and cfg["recording"]["paths"]


async def test_sync_idempotent_worksim_autolead(client, org):
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    t0 = datetime.now(UTC) - timedelta(hours=2)
    calls = [entry(1, "9876500001", "outgoing", t0, 120), entry(2, "+919876500002", "incoming", t0 + timedelta(minutes=5), 30),
             entry(3, "9876500003", "outgoing", t0 + timedelta(minutes=9), 0),
             entry(4, "9876500004", "outgoing", t0 + timedelta(minutes=12), 60, sub="1"),  # personal SIM
             entry(5, "9876500005", "missed", t0 + timedelta(minutes=14), 0),
             entry(6, "9876500006", "blocked", t0 + timedelta(minutes=15), 0)]
    results = [await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": calls})
               for _ in range(3)]
    first, third = results[0].json(), results[2].json()
    assert first["accepted"] == 5 and first["duplicates"] == 0
    assert first["rejected"] == [{"device_call_id": "cl-4", "reason": "not_work_sim"}]
    assert third["accepted"] == 0 and third["duplicates"] == 5
    assert {c["call_id"] for c in first["calls"]} == {c["call_id"] for c in third["calls"]}
    async with raw_session() as db:
        n = (await db.execute(text("select count(*) from calls"))).scalar()
        leads = dict((await db.execute(text("select phone, created_via from leads"))).all())
        rec = dict((await db.execute(text("select device_call_id, recording_status from calls"))).all())
        tags = dict((await db.execute(text("select device_call_id, result_tag from calls"))).all())
    assert n == 5 and len(leads) == 5
    assert leads["+919876500001"] == "outgoing_call" and leads["+919876500002"] == "incoming_call"
    assert rec["cl-1"] == "pending" and rec["cl-3"] == "not_expected" and rec["cl-5"] == "not_expected"
    assert tags == {"cl-1": "Connected", "cl-2": "Connected", "cl-3": "Not answered", "cl-5": "Missed",
                    "cl-6": "Missed"}


async def test_missed_returned_and_callback_logic(client, org):
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    t0 = datetime.now(UTC) - timedelta(hours=3)
    calls = [entry(10, "9876511111", "missed", t0, 0),
             entry(11, "9876511111", "outgoing", t0 + timedelta(minutes=40), 90),      # returns the missed call
             entry(12, "9876522222", "outgoing", t0 + timedelta(minutes=50), 0),       # unanswered
             entry(13, "9876522222", "missed", t0 + timedelta(minutes=80), 0),         # callback not picked
             entry(14, "9876533333", "outgoing", t0 + timedelta(minutes=90), 0),
             entry(15, "9876533333", "incoming", t0 + timedelta(minutes=95), 45)]      # callback picked
    r = await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": calls})
    assert r.json()["accepted"] == 6
    async with raw_session() as db:
        rows = {r[0]: r[1:] for r in (await db.execute(text(
            "select device_call_id, returned_in_minutes, result_tag, is_callback from calls"))).all()}
        alerts = (await db.execute(text("select type, severity from alerts"))).all()
    assert rows["cl-10"][0] == 40 and rows["cl-10"][1] == "Callback returned late"
    assert rows["cl-13"][2] is True and rows["cl-15"][2] is True
    assert ("callback_not_picked", "red") in [(a[0], a[1]) for a in alerts]


async def test_shared_customer_detection(client, org):
    await _set_sim(org, "t1")
    await _set_sim(org, "t2")
    s1 = await app_ready(client, org["t1"], "dev-a")
    s2 = await app_ready(client, org["t2"], "dev-b")
    t0 = datetime.now(UTC) - timedelta(hours=1)
    await client.post("/api/v1/app/calls/sync", headers=s1["headers"],
                      json={"calls": [entry(1, "9876544444", "outgoing", t0, 60)]})
    await client.post("/api/v1/app/calls/sync", headers=s2["headers"],
                      json={"calls": [entry(1, "9876544444", "outgoing", t0 + timedelta(minutes=5), 30)]})
    async with raw_session() as db:
        shared = (await db.execute(text("select is_shared, owner_id from leads"))).one()
        ev = (await db.execute(text("select decision, touches from shared_customer_events"))).one()
        n_alerts = (await db.execute(text("select count(*) from alerts where type='shared_customer'"))).scalar()
    assert shared[0] is True and str(shared[1]) == str(org["t1"]["id"])
    assert ev == ("pending", 1) and n_alerts == 2
    adm = await login(client, org["owner"])
    async with raw_session() as db:
        eid = (await db.execute(text("select id from shared_customer_events"))).scalar()
    r = await client.post(f"/api/v1/org/shared-customers/{eid}/decide", headers=adm["headers"],
                          json={"decision": "handover"})
    assert r.json()["owner_id"] == str(org["t2"]["id"])


def test_matching_picks_right_file_of_three():
    t0 = datetime(2026, 12, 17, 5, 0, tzinfo=UTC)

    def call(phone, start, dur):
        c = Call(id=uuid.uuid4(), customer_phone=phone, started_at=start, duration_seconds=dur)
        return c
    calls = [call("+919876500001", t0, 120), call("+919876500002", t0 + timedelta(seconds=60), 300),
             call("+919876500001", t0 + timedelta(seconds=150), 20)]
    # file A: number of call 1, 30 s after start, 118 s long -> call 1
    assert match_recording(calls, t0 + timedelta(seconds=30), "+919876500001", 118) is calls[0]
    # file B: no number, between call 1 and 2, 298 s long -> closest duration = call 2
    assert match_recording(calls, t0 + timedelta(seconds=40), None, 298) is calls[1]
    # file C: number of call 1 but 10 minutes away -> no match
    assert match_recording(calls, t0 + timedelta(minutes=10), "+919876500001", 20) is None
    # ambiguous same number: closest duration wins
    assert match_recording(calls, t0 + timedelta(seconds=80), "+919876500001", 21) is calls[2]


async def test_recording_upload_and_complete(client, org):
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    t0 = datetime.now(UTC) - timedelta(minutes=30)
    sync = (await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": [
        entry(1, "9876500011", "outgoing", t0, 100), entry(2, "9876500022", "outgoing", t0 + timedelta(seconds=40), 200),
        entry(3, "9876500033", "outgoing", t0 + timedelta(seconds=70), 30)]})).json()
    cid = {c["device_call_id"]: c["call_id"] for c in sync["calls"]}
    # app uploads three files; one per call; the middle one is reported against the wrong call id
    files = [("Call_9876500011_a.m4a", t0 + timedelta(seconds=5), 98, "cl-1"),
             ("rec_b.m4a", t0 + timedelta(seconds=45), 199, "cl-1"),
             ("Call_9876500033_c.m4a", t0 + timedelta(seconds=72), 29, "cl-3")]
    async with httpx.AsyncClient() as raw:
        for name, ts, dur, claimed in files:
            up = (await client.post("/api/v1/app/recordings/upload-url", headers=s["headers"], json={
                "call_id": cid[claimed], "file_name": name, "content_type": "audio/mp4", "size_bytes": 10})).json()
            put = await raw.put(up["url"], content=b"0123456789", headers=up["headers"])
            assert put.status_code == 200
            r = await client.post("/api/v1/app/recordings/complete", headers=s["headers"], json={
                "call_id": cid[claimed], "s3_key": up["s3_key"], "size_bytes": 10, "duration_seconds": dur,
                "file_name": name, "file_timestamp": ts.isoformat()})
            assert r.status_code == 200, r.text
            if name == "rec_b.m4a":
                assert r.json()["call_id"] == cid["cl-2"] and r.json()["matched_by"] == "timestamp_match", (r.json(), cid)
    async with raw_session() as db:
        st = dict((await db.execute(text("select device_call_id, recording_status from calls"))).all())
        ai = dict((await db.execute(text("select device_call_id, ai_status from calls"))).all())
    assert set(st.values()) == {"uploaded"}
    # no Gemini key in tests -> eligible calls marked skipped_no_key; short call not eligible
    assert ai["cl-1"] == "skipped_no_key" and ai["cl-3"] == "not_eligible"
    # unknown file -> 409 + diagnostic row
    up = (await client.post("/api/v1/app/recordings/upload-url", headers=s["headers"], json={
        "call_id": cid["cl-1"], "file_name": "x.m4a", "content_type": "audio/mp4", "size_bytes": 1})).json()
    async with httpx.AsyncClient() as raw:
        await raw.put(up["url"], content=b"0", headers=up["headers"])
    r = await client.post("/api/v1/app/recordings/complete", headers=s["headers"], json={
        "s3_key": up["s3_key"], "size_bytes": 1, "duration_seconds": 5, "file_name": "x.m4a",
        "file_timestamp": (t0 + timedelta(hours=1)).isoformat()})
    assert r.status_code == 409
    async with raw_session() as db:
        assert (await db.execute(text("select count(*) from recording_diagnostics"))).scalar() == 1


async def test_heartbeat_tamper(client, org):
    s = await app_ready(client, org["t1"])
    r = await client.post("/api/v1/app/heartbeat", headers=s["headers"], json={
        "permissions": {"call_log": False, "phone_state": True, "storage": True}, "recorder_enabled": True,
        "battery_optimisation_off": True, "storage_free_mb": 2048, "recordings_pending": 1, "app_version": 100,
        "device_time": (datetime.now(UTC) + timedelta(minutes=20)).isoformat()})
    assert set(r.json()["tamper_flags"]) == {"call_log_permission_revoked", "clock_skew"}
    async with raw_session() as db:
        a = (await db.execute(text("select severity, message from alerts where type='device_issue'"))).one()
    assert a[0] == "red" and a[1].startswith("Diala noticed")
    adm = await login(client, org["owner"])
    devs = (await client.get("/api/v1/org/devices?colour=red", headers=adm["headers"])).json()
    assert devs["total"] == 1
