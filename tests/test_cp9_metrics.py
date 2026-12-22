"""Checkpoint 9: metrics & alerts engine. A fixture day with known calls must
produce exactly the expected numbers for every metric."""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from app.database import admin_session, raw_session, tenant_session
from app.enums import AIStatus, Channel, Direction, FollowupStatus, FollowupType, RecordingStatus
from app.models_calls import Call
from app.models_leads import Lead
from app.models_ops import MetricsDailyUser
from app.models_tenancy import Device, Tenant
from app.models_work import Booking, Followup, SiteVisit
from app.services import colours, watchers
from app.services.metrics import compute_day, idle_minutes, rollup_day
from app.services.tenant_settings import DEFAULT_ALERT_THRESHOLDS as TH
from tests.conftest import make_tenant, make_user

IST = ZoneInfo("Asia/Kolkata")
D = date(2026, 12, 15)  # Tuesday, working day 09:30-18:30 IST


def at(h, m, s=0, d=D):
    return datetime(d.year, d.month, d.day, h, m, s, tzinfo=IST)


async def _fixture():
    tid = await make_tenant()
    tc = await make_user(tid, "telecaller")
    uid = tc["id"]
    async with admin_session() as db:
        dev = Device(id=uuid.uuid4(), tenant_id=tid, user_id=uid, device_id="d1", status="active")
        db.add(dev)
        leads = {}
        for i, (phone, created, wh) in enumerate([
                ("+919800000101", at(10, 0), True),      # portal lead, first call 10:04 -> 4 min
                ("+919800000102", at(11, 0), True),      # first call 11:40 -> 40 min
                ("+919800000103", at(20, 0), False),     # after hours: not counted in speed to lead
                ("+919800000104", at(9, 0, d=D - timedelta(days=1)), True)]):
            l = Lead(id=uuid.uuid4(), tenant_id=tid, phone=phone, owner_id=uid, status="New",
                     created_via="portal", in_working_hours=wh, created_at=created)
            leads[phone] = l
            db.add(l)
        await db.flush()
        leads["+919800000101"].first_outgoing_call_at = at(10, 4)
        leads["+919800000102"].first_outgoing_call_at = at(11, 40)
        leads["+919800000103"].first_outgoing_call_at = at(20, 30)

        def call(n, phone, direction, start, dur, **kw):
            db.add(Call(id=uuid.uuid4(), tenant_id=tid, channel=Channel.sim, user_id=uid, device_id=dev.id,
                        device_call_id=f"c{n}", customer_phone=phone, direction=direction, started_at=start,
                        duration_seconds=dur, ring_seconds=5, recording_status=kw.pop("rec", RecordingStatus.not_expected),
                        ai_status=AIStatus.not_eligible, lead_id=leads.get(phone).id if phone in leads else None,
                        **kw))
        up = RecordingStatus.uploaded
        call(1, "+919800000101", Direction.outgoing, at(10, 4), 300, rec=up,
             recording_uploaded_at=at(10, 20), script_score=80)                        # connected, captured
        call(2, "+919800000105", Direction.outgoing, at(10, 12), 0)                    # not answered
        call(3, "+919800000106", Direction.outgoing, at(10, 15), 8)                    # short call (connected)
        call(4, "+919800000107", Direction.incoming, at(10, 30), 60, rec=RecordingStatus.missing)  # connected, not captured
        call(5, "+919800000108", Direction.missed, at(11, 0), 0, returned_at=at(11, 10),
             returned_in_minutes=10)                                                    # returned in 10
        call(6, "+919800000108", Direction.outgoing, at(11, 10), 45, rec=up,
             recording_uploaded_at=at(14, 0), script_score=60)                         # connected, upload late (>2h)
        call(7, "+919800000109", Direction.rejected, at(11, 20), 0, returned_at=at(12, 0),
             returned_in_minutes=40)                                                    # returned in 40
        call(8, "+919800000102", Direction.outgoing, at(11, 40), 120, rec=up, recording_uploaded_at=at(11, 50))
        call(9, "+919800000110", Direction.missed, at(12, 30), 0, is_callback=True)    # callback missed, not returned
        call(10, "+919800000111", Direction.incoming, at(16, 0), 200, is_callback=True)  # callback picked
        call(11, "+919800000112", Direction.blocked, at(16, 5), 0)                    # ignored
        call(12, "+919800000113", Direction.outgoing, at(17, 30), 0)                  # not answered
        # follow-ups due that day
        for st in (FollowupStatus.done_on_time, FollowupStatus.done_on_time, FollowupStatus.done_late,
                   FollowupStatus.overdue, FollowupStatus.cancelled):
            db.add(Followup(id=uuid.uuid4(), tenant_id=tid, lead_id=leads["+919800000101"].id, user_id=uid,
                            type=FollowupType.call, due_at=at(15, 0), status=st))
        sv = SiteVisit(id=uuid.uuid4(), tenant_id=tid, lead_id=leads["+919800000101"].id, user_id=uid,
                       scheduled_at=at(15, 0, d=D + timedelta(days=2)))
        db.add(sv)
        await db.flush()
        sv.created_at = at(12, 0)
        sv2 = SiteVisit(id=uuid.uuid4(), tenant_id=tid, lead_id=leads["+919800000102"].id, user_id=uid,
                        scheduled_at=at(13, 0), checkin_at=at(13, 5))
        db.add(sv2)
        await db.flush()
        sv2.created_at = at(9, 0, d=D - timedelta(days=3))
        db.add(Booking(id=uuid.uuid4(), tenant_id=tid, lead_id=leads["+919800000102"].id, user_id=uid,
                       booking_value=Decimal("7500000"), booked_on=D))
        db.add(Booking(id=uuid.uuid4(), tenant_id=tid, lead_id=leads["+919800000101"].id, user_id=uid,
                       booking_value=Decimal("1000"), booked_on=D, cancelled=True))
    return tid, uid


async def test_fixture_day_exact_metrics():
    tid, uid = await _fixture()
    async with tenant_session(tid) as db:
        tenant = await db.get(Tenant, tid)
        x = (await compute_day(db, tenant, D, now=at(23, 0)))[uid]
    expected = {
        "calls_made": 6,               # c1 c2 c3 c6 c8 c12
        "connected": 6,                # c1 c3 c4 c6 c8 c10
        "connected_outgoing": 4,       # c1 c3 c6 c8
        "connect_rate": Decimal("0.6667"),
        "talk_seconds": 300 + 8 + 60 + 45 + 120 + 200,
        "avg_call_seconds": round(733 / 6),
        "short_calls": 1,
        "incoming": 2,                 # connected incoming: c4, c10
        "missed": 3,                   # c5 c7 c9
        "rejected": 1,
        "missed_returned_15m": 1,      # c5 (10 min)
        "missed_not_returned": 1,      # c9
        "avg_return_minutes": Decimal("25.00"),
        "callbacks": 2, "callbacks_missed": 1,
        "followups_due": 4, "followups_done_on_time": 2, "followups_done_late": 1, "followups_overdue": 1,
        "site_visits_booked": 1, "site_visits_done": 1,
        "bookings": 1, "booking_value": Decimal("7500000"),
        "leads_created": 3,
        "recording_eligible": 5,       # connected >= 10 s: c1 c4 c6 c8 c10
        "recording_captured": 2,       # c1, c8 within 2 h (c6 uploaded late, c4 missing, c10 none)
        "recording_capture_rate": Decimal("0.4000"),
        "script_score_avg": Decimal("70.00"), "script_scored": 2,
        "speed_to_lead_avg_min": Decimal("22.00"), "speed_to_lead_count": 2,
        "first_call_at": at(10, 4), "last_call_at": at(17, 30),
    }
    for k, v in expected.items():
        assert x[k] == v, (k, x[k], v)
    # idle: window 09:30-18:30. activity spans (start .. start+max(dur, ring)):
    # gaps > 15 min: 09:30-10:04 (34), 10:31-11:00 (29), 11:20:05-11:40 (19.9), 11:42-12:30 (48),
    # 12:30:05-16:00 (209.9), 16:03:20-17:30 (86.7; blocked call ignored), 17:30:05-18:30 (59.9) = 487.4
    # (10:15:08-10:30 is 14.9 min: not counted)
    assert x["idle_minutes"] == 487 and x["active_minutes"] == 540 - 487


def test_idle_function_edges():
    s, e = at(9, 30), at(18, 30)
    assert idle_minutes([], s, e) == (540, 0)
    assert idle_minutes([(at(9, 40), at(18, 20))], s, e) == (0, 540)   # gaps of 10 min don't count
    assert idle_minutes([(at(9, 46), at(18, 30))], s, e) == (16, 524)  # one gap of 16 counts in full


async def test_rollup_upsert_and_hourly():
    tid, uid = await _fixture()
    async with tenant_session(tid) as db:
        tenant = await db.get(Tenant, tid)
        assert await rollup_day(db, tenant, D, finalise=True) == 1
        await rollup_day(db, tenant, D, finalise=True)  # idempotent
    async with raw_session() as db:
        rows = (await db.execute(text("select calls_made, connected, finalised from metrics_daily_user"))).all()
        hours = dict((await db.execute(text("select hour, calls_made from metrics_hourly_tenant"))).all())
        att = (await db.execute(text("select first_call_at is not null, idle_minutes from attendance_days"))).one()
    assert rows == [(6, 6, True)]
    assert hours == {10: 3, 11: 2, 16: 0, 17: 1}
    assert att[0] is True and att[1] == 487


def test_threshold_colours():
    assert colours.missed_return(10, False, TH) == ("green", "Returned in 10 min (target 15)")
    assert colours.missed_return(40, False, TH)[0] == "yellow"
    assert colours.missed_return(61, False, TH)[0] == "red"
    assert colours.missed_return(None, True, TH)[0] == "red"
    assert colours.callback_picked(False)[0] == "red"
    assert colours.calls_vs_target(100, 100, TH)[0] == "green"
    assert colours.calls_vs_target(70, 100, TH)[0] == "yellow"
    assert colours.calls_vs_target(69, 100, TH)[0] == "red"
    assert colours.idle(29, TH)[0] == "green" and colours.idle(45, TH)[0] == "yellow" and colours.idle(61, TH)[0] == "red"
    assert colours.capture_rate(95, TH)[0] == "green" and colours.capture_rate(90, TH)[0] == "yellow"
    assert colours.capture_rate(84, TH)[0] == "red"
    assert colours.speed_to_lead(5, TH)[0] == "green" and colours.speed_to_lead(20, TH)[0] == "yellow"
    assert colours.speed_to_lead(31, TH)[0] == "red"


async def test_watchers_alerts_dedupe():
    tid, uid = await _fixture()
    async with tenant_session(tid) as db:
        tenant = await db.get(Tenant, tid)
        # 12:50 IST: missed c9 (12:30) is 20 min old -> yellow; idle so far
        r1 = await watchers.missed_call_watch(db, tenant, now=at(12, 50))
        r1b = await watchers.missed_call_watch(db, tenant, now=at(12, 55))
        r2 = await watchers.missed_call_watch(db, tenant, now=at(13, 45))
        r3 = await watchers.missed_call_watch(db, tenant, now=at(18, 31))
        assert r1["yellow"] == 1 and r1b == {"yellow": 0, "red": 0, "not_returned": 0}
        assert r2["red"] == 1 and r3["not_returned"] == 1
        tag = (await db.execute(select(Call.result_tag).where(Call.device_call_id == "c9"))).scalar()
        assert tag == "Callback not returned"
        n = await watchers.idle_watch(db, tenant, now=at(13, 0))
        assert n == 1  # 34+29+19.9+48+29.9 idle minutes so far -> red
        assert await watchers.idle_watch(db, tenant, now=at(13, 15)) == 0
    async with raw_session() as db:
        al = dict((await db.execute(text("select dedupe_key, status from alerts"))).all())
    assert sum(1 for k in al if ":missed:" in k) == 3
    assert any(k.endswith(":red") and ":idle:" in k for k in al)


async def test_speed_to_lead_watch_and_heartbeat():
    tid = await make_tenant()
    tc = await make_user(tid, "telecaller")
    async with admin_session() as db:
        lead = Lead(id=uuid.uuid4(), tenant_id=tid, phone="+919811111111", owner_id=tc["id"], status="New",
                    created_via="portal", in_working_hours=True, created_at=at(10, 0))
        db.add(lead)
        db.add(Device(id=uuid.uuid4(), tenant_id=tid, user_id=tc["id"], device_id="x", status="active",
                      setup_passed_at=at(9, 0), last_heartbeat_at=at(9, 50)))
    async with tenant_session(tid) as db:
        t = await db.get(Tenant, tid)
        assert await watchers.speed_to_lead_watch(db, t, now=at(10, 3)) == 0
        assert await watchers.speed_to_lead_watch(db, t, now=at(10, 10)) == 1
        assert await watchers.speed_to_lead_watch(db, t, now=at(10, 40)) == 1
        assert await watchers.heartbeat_watch(db, t, now=at(10, 15)) == 0
        assert await watchers.heartbeat_watch(db, t, now=at(10, 25)) == 1
        assert await watchers.heartbeat_watch(db, t, now=at(10, 40)) == 0  # deduped per day


async def test_auto_reassign_warn_then_move():
    tid = await make_tenant(settings={"auto_reassign": {"enabled": True, "days": 3, "rule": "round_robin"}})
    a = await make_user(tid, "telecaller")
    b = await make_user(tid, "telecaller")
    now = at(2, 0)
    async with admin_session() as db:
        db.add(Lead(id=uuid.uuid4(), tenant_id=tid, phone="+919822222222", owner_id=a["id"], status="Contacted",
                    created_via="manual", last_contact_at=now - timedelta(days=2, hours=1),
                    assigned_at=now - timedelta(days=5), created_at=now - timedelta(days=5)))
    async with tenant_session(tid) as db:
        t = await db.get(Tenant, tid)
        assert await watchers.auto_reassign(db, t, now=now) == {"warned": 1, "reassigned": 0}
        assert await watchers.auto_reassign(db, t, now=now + timedelta(hours=1)) == {"warned": 0, "reassigned": 0}
        assert await watchers.auto_reassign(db, t, now=now + timedelta(days=1)) == {"warned": 0, "reassigned": 1}
        owner = (await db.execute(select(Lead.owner_id))).scalar()
    assert owner == b["id"]
    async with raw_session() as db:
        kinds = set((await db.execute(text("select type from inbox_items"))).scalars())
    assert {"reassign_warning", "lead_reassigned_to_me", "lead_reassigned_from_me"} <= kinds


def test_best_time_window():
    assert watchers.best_window([(10, True), (11, False)]) is None
    w = watchers.best_window([(10, False), (10, False), (18, True), (18, True), (11, True), (11, False)])
    assert w["hour"] == 18 and w["window"] == "18:00-19:00" and w["data_points"] == 6


async def test_leaderboard_and_badges():
    tid = await make_tenant()
    a = await make_user(tid, "telecaller", name="A")
    b = await make_user(tid, "telecaller", name="B")
    monday = date(2026, 12, 14)
    async with admin_session() as db:
        for i in range(5):  # Mon 7 .. Fri 11 Dec: A all on time
            d = date(2026, 12, 7) + timedelta(days=i)
            for u, ontime, ret in ((a, 2, 5), (b, 1, 30)):
                db.add(MetricsDailyUser(id=uuid.uuid4(), tenant_id=tid, user_id=u["id"], date=d, followups_due=2,
                                        followups_done_on_time=ontime, missed=1, missed_returned_15m=1 if ret < 15 else 0,
                                        avg_return_minutes=Decimal(ret), site_visits_done=1 if u is b else 0,
                                        calls_made=10, connected=5 if u is a else 7, bookings=0))
    async with tenant_session(tid) as db:
        t = await db.get(Tenant, tid)
        lb = await watchers.leaderboard(db, t, "connected", date(2026, 12, 7), date(2026, 12, 11))
        assert [r["name"] for r in lb] == ["B", "A"] and lb[0]["value"] == 35
        lb = await watchers.leaderboard(db, t, "fastest_return", date(2026, 12, 7), date(2026, 12, 11))
        assert lb[0]["name"] == "A" and lb[0]["value"] == 5.0
        # Saturday 12th 00:45: streak ends Fri 11th (Sat/Sun working? Saturday is a working day by default)
        out = await watchers.badges(db, t, now=datetime(2026, 12, 12, 0, 45, tzinfo=IST))
        assert ("followup_streak_5", str(a["id"])) in out
        out = await watchers.badges(db, t, now=datetime(2026, 12, 14, 0, 45, tzinfo=IST))
        kinds = {k for k, _ in out}
        assert {"fastest_callback_week", "most_site_visits_week"} <= kinds
        again = await watchers.badges(db, t, now=datetime(2026, 12, 14, 0, 50, tzinfo=IST))
        assert again == []
    _ = monday


async def test_tenant_daily_dispatch_once(monkeypatch):
    from app.workers import crons
    calls = []

    async def fake(tenant_id, d):
        calls.append((tenant_id, d))
    import app.bootstrap.schedulers as sch
    monkeypatch.setattr(sch, "resolve", lambda target: fake)
    monkeypatch.setattr(crons, "resolve", lambda target: fake)
    tid = await make_tenant()
    now = datetime(2026, 12, 15, 9, 40, tzinfo=IST)
    await crons.tenant_daily_dispatch(now=now)
    n1 = len(calls)
    await crons.tenant_daily_dispatch(now=now + timedelta(minutes=5))
    assert len(calls) == n1 and n1 >= 6  # rollup, badges, reassign, best time, listen list, morning items
    keys = {k for k, _ in []}
    _ = (tid, keys)
