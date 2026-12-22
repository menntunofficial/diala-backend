"""Checkpoint 8: follow-ups, site visits, bookings, commission, targets, attendance, leave/holidays."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import time_machine
from sqlalchemy import text

from app.database import raw_session, tenant_session
from app.enums import FollowupStatus
from app.models_tenancy import Tenant
from app.models_work import Followup
from app.services import work
from tests.conftest import app_ready, login, make_tenant, make_user

UTC = timezone.utc


async def _lead(client, h, phone="9876500001"):
    r = await client.post("/api/v1/app/leads", headers=h, json={"name": "Cust", "phone": phone})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_completion_rules():
    due = datetime(2026, 12, 17, 6, 0, tzinfo=UTC)
    f = Followup(due_at=due)
    g = timedelta(minutes=30)
    assert work.completion_status(f, due - timedelta(hours=1), g) == (FollowupStatus.done_on_time, 0)
    assert work.completion_status(f, due + timedelta(minutes=29), g) == (FollowupStatus.done_on_time, 29)
    assert work.completion_status(f, due + timedelta(minutes=95), g) == (FollowupStatus.done_late, 95)


async def test_followup_lifecycle_across_timezones(client):
    for tzname in ("Asia/Kolkata", "America/New_York"):
        tid = await make_tenant(name=tzname, tz=tzname)
        tc = await make_user(tid, "telecaller")
        z = ZoneInfo(tzname)
        # "now" = 10:00 local on 2026-12-17
        now_local = datetime(2026, 12, 17, 10, 0, tzinfo=z)
        with time_machine.travel(now_local.astimezone(UTC), tick=False):
            h = (await app_ready(client, tc))["headers"]
            lid = await _lead(client, h)
            due_today = datetime(2026, 12, 17, 15, 0, tzinfo=z)          # later today local
            due_tomorrow_local_early = datetime(2026, 12, 18, 0, 30, tzinfo=z)
            f1 = (await client.post("/api/v1/app/followups", headers=h, json={
                "lead_id": lid, "due_at": due_today.isoformat()})).json()
            f2 = (await client.post("/api/v1/app/followups", headers=h, json={
                "lead_id": lid, "due_at": due_tomorrow_local_early.isoformat()})).json()
            assert f1["colour"] == "yellow" and f1["colour_reason"] == "Due today"
            assert f2["colour"] == "blue"  # tomorrow in tenant time even if same UTC date
            day = (await client.get("/api/v1/app/followups?view=day", headers=h)).json()
            assert [i["id"] for i in day["items"]] == [f1["id"]]
        # 16:00 local -> past grace -> overdue
        with time_machine.travel(datetime(2026, 12, 17, 16, 0, tzinfo=z).astimezone(UTC), tick=False):
            h = (await login(client, tc, device_id="dev-1"))["headers"]
            async with tenant_session(tid) as db:
                tenant = await db.get(Tenant, tid)
                assert await work.mark_overdue(db, tenant) == 1
            fl = (await client.get("/api/v1/app/followups?status=overdue", headers=h)).json()["items"]
            assert fl[0]["colour"] == "red"
            r = await client.post(f"/api/v1/app/followups/{f1['id']}/complete", headers=h)
            assert r.json()["status"] == "done_late" and r.json()["delay_minutes"] == 60
        # f2 completed early -> on time
        with time_machine.travel(datetime(2026, 12, 17, 23, 0, tzinfo=z).astimezone(UTC), tick=False):
            h = (await login(client, tc, device_id="dev-1"))["headers"]
            r = await client.post(f"/api/v1/app/followups/{f2['id']}/complete", headers=h)
            assert r.json()["status"] == "done_on_time" and r.json()["colour"] == "green"
        async with raw_session() as db:
            n = (await db.execute(text("select count(*) from alerts where type='followup_overdue' and tenant_id=:t"),
                                  {"t": tid})).scalar()
        assert n == 1


async def test_reschedule_and_outcome_creates_followup(client, org):
    s = await app_ready(client, org["t1"])
    h = s["headers"]
    lid = await _lead(client, h)
    due = datetime.now(UTC) - timedelta(hours=2)
    f = (await client.post("/api/v1/app/followups", headers=h, json={"lead_id": lid, "due_at": due.isoformat()})).json()
    r = await client.post(f"/api/v1/app/followups/{f['id']}/reschedule", headers=h,
                          json={"due_at": (datetime.now(UTC) + timedelta(days=1)).isoformat()})
    assert r.json()["status"] == "due" and r.json()["colour"] == "blue"
    cal = (await client.get("/api/v1/app/calendar?view=week", headers=h)).json()
    assert cal["events"]


async def test_site_visit_checkin(client, org):
    s = await app_ready(client, org["t1"])
    h = s["headers"]
    lid = await _lead(client, h)
    v = (await client.post("/api/v1/app/site-visits", headers=h, json={
        "lead_id": lid, "scheduled_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()})).json()
    assert v["colour"] == "blue"
    up = (await client.post(f"/api/v1/app/site-visits/{v['id']}/photo-upload-url", headers=h)).json()
    r = await client.post(f"/api/v1/app/site-visits/{v['id']}/checkin", headers=h,
                          json={"lat": 18.5913, "lng": 73.7389, "photo_s3_key": up["s3_key"]})
    assert r.json()["colour"] == "green" and r.json()["has_photo"]
    r = await client.post(f"/api/v1/app/site-visits/{v['id']}/checkin", headers=h,
                          json={"lat": 1, "lng": 1, "photo_s3_key": "t/other/x.jpg"})
    assert r.status_code == 200  # idempotent: already checked in
    lead = (await client.get(f"/api/v1/app/leads/{lid}", headers=h)).json()["lead"]
    assert lead["status"] == "Site visit done"
    async with raw_session() as db:
        st = (await db.execute(text("select status from followups where type='site_visit'"))).scalar()
    assert st == "done_on_time"


async def test_bookings_commission_flat_percent_tiered(client, org):
    adm = await login(client, org["owner"])
    slab = (await client.post("/api/v1/org/settings/commission-slabs", headers=adm["headers"], json={
        "name": "Tiered", "rules": {"type": "tiered", "period": "month", "tiers": [
            {"min": 1, "max": 2, "amount": 3000}, {"min": 3, "max": None, "percent": 1}]}})).json()
    await client.patch(f"/api/v1/org/users/{org['t1']['id']}", headers=adm["headers"],
                       json={"commission_slab_id": slab["id"]})
    s = await app_ready(client, org["t1"])
    h = s["headers"]
    ids = []
    for i in range(3):
        lid = await _lead(client, h, f"98765000{i:02d}")
        r = await client.post("/api/v1/app/bookings", headers=h, json={
            "lead_id": lid, "booking_value": 5000000, "unit": f"A-{i}", "booked_on": f"2026-12-0{i + 1}"})
        ids.append(r.json()["id"])
    async with raw_session() as db:
        comm = [float(x) for x in (await db.execute(text(
            "select commission_amount from bookings order by booked_on"))).scalars()]
    assert comm == [3000.0, 3000.0, 50000.0]
    # cancel the first -> later bookings shift tiers
    r = await client.patch(f"/api/v1/org/bookings/{ids[0]}", headers=adm["headers"], json={"cancelled": True})
    assert r.status_code == 200, r.text
    async with raw_session() as db:
        comm = [float(x) for x in (await db.execute(text(
            "select commission_amount from bookings order by booked_on"))).scalars()]
    assert comm == [0.0, 3000.0, 3000.0]
    # flat / percent rules
    from app.services.commission import compute
    assert compute({"type": "flat", "amount": 5000}, Decimal("100"), 1) == Decimal("5000.00")
    assert compute({"type": "percent", "percent": 0.5}, Decimal("8000000"), 1) == Decimal("40000.00")


async def test_targets_resolution(client, org):
    adm = await login(client, org["owner"])
    await client.post("/api/v1/org/settings/targets", headers=adm["headers"], json={
        "scope": "team", "scope_id": str(org["team_a"]), "period": "day", "metric": "calls_made", "value": 200,
        "effective_from": "2026-01-01"})
    await client.post("/api/v1/org/settings/targets", headers=adm["headers"], json={
        "scope": "user", "scope_id": str(org["t2"]["id"]), "period": "day", "metric": "calls_made", "value": 150,
        "effective_from": "2026-12-01"})
    async with tenant_session(org["tenant_id"]) as db:
        from app.enums import Period
        from app.models_tenancy import User
        t = await db.get(Tenant, org["tenant_id"])
        u1, u2, u3 = [await db.get(User, org[k]["id"]) for k in ("t1", "t2", "t3")]
        assert await work.target_for(db, t, u1, Period.day, "calls_made", date(2026, 12, 17)) == Decimal("100.00")
        assert await work.target_for(db, t, u2, Period.day, "calls_made", date(2026, 12, 17)) == Decimal("150")
        assert await work.target_for(db, t, u2, Period.day, "calls_made", date(2026, 11, 17)) == Decimal("100.00")
        assert await work.target_for(db, t, u3, Period.day, "calls_made", date(2026, 12, 17)) == Decimal("100")


async def test_attendance_local_date(client):
    tid = await make_tenant(tz="America/Los_Angeles")
    tc = await make_user(tid, "telecaller")
    # 05:00 UTC on 18th is still the 17th in Los Angeles
    with time_machine.travel(datetime(2026, 12, 18, 5, 0, tzinfo=UTC), tick=False):
        s = await app_ready(client, tc)
        r = await client.post("/api/v1/app/attendance/check-in", headers=s["headers"], json={"lat": 1, "lng": 2})
        assert r.json()["date"] == "2026-12-17"
        r = await client.post("/api/v1/app/attendance/check-in", headers=s["headers"], json={})
        r = await client.post("/api/v1/app/attendance/check-out", headers=s["headers"], json={})
        assert r.json()["checkout_at"] and r.json()["checkin_at"]


async def test_leave_and_holidays(client, org):
    adm = await login(client, org["owner"])
    r = await client.post(f"/api/v1/org/users/{org['t1']['id']}/leave", headers=adm["headers"],
                          json={"date": "2026-12-24", "type": "sick"})
    assert r.status_code == 201
    r = await client.post("/api/v1/org/holidays", headers=adm["headers"], json={"date": "2026-12-25", "name": "Xmas"})
    assert r.status_code == 201
    async with tenant_session(org["tenant_id"]) as db:
        t = await db.get(Tenant, org["tenant_id"])
        assert await work.is_off_day(db, t, org["t1"]["id"], date(2026, 12, 24)) == "leave"
        assert await work.is_off_day(db, t, org["t2"]["id"], date(2026, 12, 25)) == "holiday"
        assert await work.is_off_day(db, t, org["t2"]["id"], date(2026, 12, 20)) == "weekly_off"  # Sunday
        assert await work.is_off_day(db, t, org["t2"]["id"], date(2026, 12, 21)) is None
