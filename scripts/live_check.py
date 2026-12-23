"""Diala live end-to-end check. Runs inside the API container (one-off ECS task).
Creates a throwaway super admin + 2 test clients, exercises every feature over the public
HTTPS URL, runs real Diala AI on a synthetic Hinglish call, then deletes all test data."""
import asyncio, io, os, secrets, subprocess, sys, time, uuid, wave
from datetime import datetime, timedelta, timezone
import httpx, pyotp

ROOT = os.environ.get("LIVE_BASE", "https://diala.menntun.in").rstrip("/")
B = ROOT + "/api/v1"
UTC = timezone.utc
RUN = secrets.token_hex(3)
DOM = "livetest.diala.in"
res = []


def ck(name, cond, detail=""):
    res.append((name, bool(cond)))
    d = str(detail).replace("\n", " ")[:300]
    print(("LIVE|PASS| " if cond else "LIVE|FAIL| ") + name + ("" if cond else "  -> " + d), flush=True)


def note(msg):
    print("LIVE|NOTE| " + msg, flush=True)


class C:
    def __init__(s, c):
        s.c = c

    async def req(s, m, path, **kw):
        url = path if path.startswith("http") else B + path
        for _ in range(4):
            r = await s.c.request(m, url, **kw)
            if r.status_code != 429:
                return r
            await asyncio.sleep(int(r.headers.get("retry-after", "20")) + 1)
        return r

    def __getattr__(s, m):
        return lambda path, **kw: s.req(m.upper(), path, **kw)


def j(r):
    try:
        return r.json()
    except Exception:
        return {}


async def first_login(c, email, temp, pw, label):
    r = await c.post("/auth/login", json={"email": email, "password": temp, "client": "web"})
    ck(f"{label}: first login with temporary password", r.status_code == 200, r.text)
    h = {"Authorization": f"Bearer {j(r).get('access_token')}"}
    r = await c.get("/org/dashboard/home" if label != "super admin" else "/admin/kpis", headers=h)
    ck(f"{label}: blocked until password changed", j(r).get("error", {}).get("code") == "password_change_required", r.text)
    r = await c.post("/auth/password/change", headers=h, json={"current_password": temp, "new_password": pw})
    ck(f"{label}: password changed", r.status_code == 200, r.text)
    h = {"Authorization": f"Bearer {j(r).get('access_token')}"}
    r = await c.post("/auth/2fa/setup", headers=h)
    sec = j(r).get("secret")
    r = await c.post("/auth/2fa/verify", headers=h, json={"code": pyotp.TOTP(sec).now()})
    ck(f"{label}: 2FA enabled with 10 backup codes", r.status_code == 200 and len(j(r).get("backup_codes", [])) == 10, r.text)
    return {"Authorization": f"Bearer {j(r).get('access_token')}"}, sec


AUDIO_URL = os.environ.get("LIVE_AUDIO_URL", "https://raw.githubusercontent.com/menntunofficial/diala-backend/livecheck/scripts/livecheck_call.m4a")


def call_audio(path):
    """A 60 s two-voice sales call (2 BHK in Wakad, ~75 lakh, Green Acres, site visit Saturday 11 am)."""
    import urllib.request
    data = urllib.request.urlopen(AUDIO_URL, timeout=30).read()
    open(path, "wb").write(data)
    return 60.0


def tone_audio(path, secs=55):
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=f=440:d={secs}",
                    "-c:a", "aac", path], check=True)


async def make_test_admin():
    from app.cli.create_super_admin import create
    email = f"livetest-{RUN}@{DOM}"
    pw = "Lt#" + secrets.token_urlsafe(12) + "9a"
    await create(email, "Live Test Admin", pw, None)
    return email, pw


async def cleanup(tenant_ids, sa_email):
    from sqlalchemy import delete, select, update
    from app.database import admin_session
    from app.models_tenancy import Tenant, User
    from app.services.retention import run_retention
    tids = [uuid.UUID(t) for t in tenant_ids if t]
    async with admin_session() as db:
        extra = (await db.execute(select(Tenant.id).where(Tenant.name.like(f"LIVETEST {RUN}%")))).scalars().all()
        tids = list({*tids, *extra})
        if tids:
            await db.execute(update(Tenant).where(Tenant.id.in_(tids)).values(
                exit_delete_after=datetime.now(UTC) - timedelta(minutes=1)))
    out = await run_retention()
    async with admin_session() as db:
        left = (await db.execute(select(Tenant.id).where(Tenant.id.in_(tids)))).scalars().all() if tids else []
        try:
            await db.execute(delete(User).where(User.email == sa_email))
        except Exception:  # noqa: BLE001
            await db.rollback()
            await db.execute(update(User).where(User.email == sa_email).values(status="deactivated"))
    async with admin_session() as db:
        sa_left = (await db.execute(select(User).where(User.email == sa_email, User.status == "active"))).scalars().first()
    ck(f"cleanup: {len(tids)} test clients deleted via the exit/retention job (files + rows)",
       not left and out["tenants_deleted"] >= len(tids), out)
    ck("cleanup: throwaway super admin removed", sa_left is None)


async def journey(c, sa_email, sa_pw, ids):
    now = datetime.now(UTC)
    # ---------------- platform
    r = await c.get(ROOT + "/healthz")
    ck("platform: https /healthz", r.status_code == 200 and j(r).get("ok") is True, r.text)
    r = await c.get(ROOT + "/health/ready")
    ck("platform: readiness (database + redis + storage)", r.status_code == 200, r.text)
    if ROOT.startswith("https://"):
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as raw:
            r = await raw.get(ROOT.replace("https://", "http://") + "/healthz")
        ck("platform: plain http redirects to https", r.status_code in (301, 308) and r.headers.get("location", "").startswith("https://"),
           f"{r.status_code} {r.headers.get('location')}")
    r = await c.get("/org/calls")
    ck("security: no token -> 401", r.status_code == 401, r.text)
    r = await c.post("/auth/login", json={"email": sa_email, "password": "wrong-Password1!", "client": "web"})
    ck("security: wrong password rejected", r.status_code in (400, 401), r.text)
    r = await c.get("/auth/app/version-check", params={"version_code": 1})
    ck("app: version check endpoint", r.status_code == 200, r.text)

    # ---------------- super admin
    sa, sa_secret = await first_login(c, sa_email, sa_pw, "Menntun#Live2027!x", "super admin")
    r = await c.post("/auth/login", json={"email": sa_email, "password": "Menntun#Live2027!x", "client": "web"})
    ck("super admin: 2FA code required at login", r.status_code != 200, r.text)
    r = await c.post("/auth/login", json={"email": sa_email, "password": "Menntun#Live2027!x", "client": "web",
                                          "totp_code": pyotp.TOTP(sa_secret).now()})
    tok = j(r)
    ck("super admin: login with password + 2FA code", r.status_code == 200 and tok.get("refresh_token"), r.text)
    r = await c.post("/auth/refresh", json={"refresh_token": tok.get("refresh_token")})
    ck("auth: refresh token rotates", r.status_code == 200 and j(r).get("access_token"), r.text)
    r2 = await c.post("/auth/refresh", json={"refresh_token": tok.get("refresh_token")})
    ck("auth: used refresh token cannot be reused", r2.status_code in (400, 401), r2.text)
    sa = {"Authorization": f"Bearer {j(r).get('access_token')}"}
    sa_tc = (await c.get("/auth/me", headers=sa))
    ck("auth: /me", sa_tc.status_code == 200, sa_tc.text)
    r = await c.get("/admin/plans", headers=sa)
    ck("admin: plans listed", r.status_code == 200, r.text)
    r = await c.post("/admin/tenants", headers=sa, json={
        "name": f"LIVETEST {RUN} Shree Realty", "plan": "pro", "seats_paid": 5, "timezone": "Asia/Kolkata",
        "owner": {"name": "Amit Owner", "email": f"amit-{RUN}@{DOM}", "phone": "+919811100001"}})
    ten = j(r)
    tid = (ten.get("tenant") or {}).get("id") or ten.get("id")
    ids.append(tid)
    ck("admin: create client + owner (temp password shown once)", r.status_code == 201 and ten.get("owner_temporary_password"), r.text)
    r = await c.get("/admin/tenants", headers=sa)
    ck("admin: clients list", r.status_code == 200 and tid in r.text, r.text[:200])
    r = await c.patch(f"/admin/tenants/{tid}", headers=sa, json={"seats_paid": 6})
    ck("admin: edit client", r.status_code == 200, r.text)
    today = datetime.now(UTC).date()
    r = await c.put(f"/admin/tenants/{tid}/subscription", headers=sa, json={
        "plan": "pro", "seats": 6, "period_start": today.isoformat(),
        "period_end": (today + timedelta(days=30)).isoformat(), "status": "active", "amount_inr": 5400})
    ck("admin: set subscription (manual billing)", r.status_code == 200, r.text)
    r = await c.post(f"/admin/tenants/{tid}/payments", headers=sa, json={
        "amount": 5400, "date": today.isoformat(), "mode": "upi", "reference": f"UPI-LIVE-{RUN}"})
    ck("admin: record offline payment", r.status_code == 201, r.text)
    r = await c.get(f"/admin/tenants/{tid}/payments", headers=sa)
    ck("admin: payments history", r.status_code == 200 and "UPI-LIVE" in r.text, r.text[:200])
    for p in ("/admin/kpis", "/admin/usage", "/admin/system-health", "/admin/ai-models", "/admin/devices",
              "/admin/audit", "/admin/users", "/admin/releases", "/admin/subscriptions/renewals", "/admin/digest/preview"):
        r = await c.get(p, headers=sa)
        ck(f"admin: {p.split('/admin/')[1]}", r.status_code == 200, r.text[:200])
    r = await c.get("/admin/ai-models", headers=sa)
    ck("admin: AI models = Gemini flash-lite + flash", "gemini-3.1-flash-lite" in r.text and "gemini-3.6-flash" in r.text, r.text[:300])

    # ---------------- owner setup
    ow, _ = await first_login(c, f"amit-{RUN}@{DOM}", ten["owner_temporary_password"], "Shree#Owner2027!", "owner")
    r = await c.get("/org/settings", headers=ow)
    ck("settings: load", r.status_code == 200, r.text[:200])
    r = await c.patch("/org/settings", headers=ow, json={"track_working_hours_only": False})
    ck("settings: update", r.status_code == 200, r.text[:200])
    r = await c.post("/org/settings/projects", headers=ow, json={"name": "Green Acres"})
    pid = j(r).get("id")
    r2 = await c.put(f"/org/settings/projects/{pid}", headers=ow, json={"name": "Green Acres", "location": "Wakad"})
    ck("settings: projects create + edit", r.status_code in (200, 201) and r2.status_code == 200, r.text + r2.text)
    r = await c.post("/org/settings/lead-statuses", headers=ow, json={"name": "On hold", "colour": "grey", "order": 20})
    r2 = await c.delete(f"/org/settings/lookups/lead-statuses/{j(r).get('id')}", headers=ow)
    ck("settings: lead status add + remove", r.status_code in (200, 201) and r2.status_code in (200, 204), r.text + r2.text)
    r = await c.post("/org/settings/tags", headers=ow, json={"name": "VIP", "category": "custom", "colour": "purple"})
    ck("settings: custom tag", r.status_code in (200, 201), r.text)
    r = await c.post("/org/teams", headers=ow, json={"name": "Wakad Team"})
    team = j(r).get("id")
    ck("team: create", r.status_code == 201, r.text)
    r = await c.post("/org/users", headers=ow, json={
        "name": "Ravi Kumar", "email": f"ravi-{RUN}@{DOM}", "phone": "+919811100002", "role": "telecaller",
        "work_sim_number": "+919811100002", "team_id": team})
    tc = j(r)
    tc_temp, tc_id = tc.get("temporary_password"), tc.get("id") or (tc.get("user") or {}).get("id")
    ck("team: add telecaller (temp password once)", r.status_code in (200, 201) and tc_temp, r.text)
    r = await c.get("/org/users", headers=ow)
    ck("team: users list", r.status_code == 200 and f"ravi-{RUN}" in r.text, r.text[:200])
    r = await c.post("/org/settings/targets", headers=ow, json={
        "scope": "user", "scope_id": tc_id, "period": "month", "metric": "bookings", "value": 4,
        "effective_from": today.replace(day=1).isoformat()})
    ck("settings: monthly target", r.status_code in (200, 201), r.text)
    r = await c.post("/org/holidays", headers=ow, json={"date": "2027-01-26", "name": "Republic Day"})
    r2 = await c.delete("/org/holidays/2027-01-26", headers=ow)
    ck("settings: holiday add + remove", r.status_code in (200, 201) and r2.status_code == 204, r.text + r2.text)
    r = await c.post(f"/org/users/{tc_id}/leave", headers=ow, json={"date": (today + timedelta(days=10)).isoformat()})
    ck("team: mark leave", r.status_code in (200, 201), r.text)
    r = await c.post("/org/settings/lead-capture-keys", headers=ow, json={
        "name": "Website", "source": "Website", "assignment_rule": "fixed_user", "assign_user_id": tc_id})
    key = j(r).get("api_key")
    ck("lead capture: API key created", r.status_code in (200, 201) and key, r.text)
    body = {"event_id": f"web-{RUN}", "name": "Priya Web", "phone": "+91 98200 12345", "budget": "60-75 lakh", "bhk": "2"}
    r = await c.post(f"/webhooks/leads/{key}", json=body)
    ck("lead capture: website lead arrives by webhook", r.status_code == 201 and j(r).get("created") is True, r.text)
    r = await c.post(f"/webhooks/leads/{key}", json=body)
    ck("lead capture: duplicate event not double-created", r.status_code in (200, 201) and j(r).get("created") is False, r.text)
    r = await c.post("/webhooks/leads/dlc_wrongkey", json=body)
    ck("lead capture: wrong key rejected", r.status_code == 401, r.text)
    hi = {**ow, "Idempotency-Key": f"lead-{RUN}"}
    r = await c.post("/org/leads", headers=hi, json={"name": "Sunil Manual", "phone": "9876511122"})
    r2 = await c.post("/org/leads", headers=hi, json={"name": "Sunil Manual", "phone": "9876511122"})
    man = j(r).get("id")
    ck("leads: create manually (safe to retry)", r.status_code == 201 and j(r2).get("id") == man, r.text + r2.text)
    r = await c.post("/org/leads", headers=ow, json={"name": "Archive Me", "phone": "9876511199"})
    arch = j(r).get("id")
    r = await c.post("/org/leads/bulk-assign", headers=ow, json={"lead_ids": [man], "user_id": tc_id})
    ck("leads: assign to telecaller", r.status_code == 200, r.text)
    r = await c.post("/org/leads/archive", headers=ow, json={"lead_ids": [arch]})
    ck("leads: archive", r.status_code == 200, r.text)
    r = await c.get("/org/search", headers=ow, params={"q": "Priya"})
    ck("leads: search", r.status_code == 200 and "Priya" in r.text, r.text[:200])
    r = await c.patch(f"/org/leads/{man}", headers=ow, json={"temperature": "warm"})
    ck("leads: edit", r.status_code == 200, r.text)

    # ---------------- telecaller app
    ah = {"X-Device-Id": f"pixel-{RUN}", "X-App-Version": "1"}
    r = await c.post("/auth/login", headers=ah, json={"email": f"ravi-{RUN}@{DOM}", "password": tc_temp, "client": "app",
                                                      "device_id": f"pixel-{RUN}", "model": "Galaxy A35", "manufacturer": "Samsung"})
    ck("app: telecaller login on phone", r.status_code == 200, r.text)
    h = {**ah, "Authorization": f"Bearer {j(r).get('access_token')}"}
    r = await c.post("/auth/password/change", headers=h, json={"current_password": tc_temp, "new_password": "Ravi#Calls2027!"})
    ck("app: telecaller sets own password", r.status_code == 200, r.text)
    h = {**ah, "Authorization": f"Bearer {j(r).get('access_token')}"}
    r = await c.post("/app/calls/sync", headers=h, json={"calls": []})
    ck("app: tracking blocked until consent", j(r).get("error", {}).get("code") == "consent_required", r.text)
    cfg = j(await c.get("/app/config", headers=h))
    ck("app: config (Samsung recording folders, WhatsApp off)", bool(cfg.get("recording", {}).get("paths")) and cfg.get("whatsapp_enabled") is False, cfg)
    r = await c.get("/app/consent", headers=h)
    await c.post("/app/consent", headers=h, json={"text_version": cfg.get("consent", {}).get("version")})
    ck("app: consent text + accept", r.status_code == 200, r.text[:200])
    r = await c.post("/app/setup-check", headers=h, json={
        "permissions": {"call_log": True, "phone_state": True, "storage": True}, "recorder_enabled": True,
        "battery_optimisation_off": True, "autostart_ok": True, "work_sim_detected": True,
        "work_sim_subscription_id": "1", "work_sim_slot": 0, "test_recording_found": True})
    ck("app: setup wizard check passes", j(r).get("passed") is True, r.text)
    for p in ("/app/tracking-info", "/app/health-checklist"):
        r = await c.get(p, headers=h)
        ck(f"app: {p[5:]}", r.status_code == 200, r.text[:200])
    t0 = datetime.now(UTC) - timedelta(minutes=20)
    calls = [{"device_call_id": "101", "number": "9876500011", "direction": "outgoing", "subscription_id": "1",
              "sim_slot": 0, "started_at": t0.isoformat(), "duration": 240, "ring_seconds": 6},
             {"device_call_id": "102", "number": "9876500022", "direction": "missed", "subscription_id": "1",
              "sim_slot": 0, "started_at": (t0 + timedelta(minutes=6)).isoformat(), "duration": 0, "ring_seconds": 20},
             {"device_call_id": "103", "number": "9999988888", "direction": "outgoing", "subscription_id": "2",
              "sim_slot": 1, "started_at": (t0 + timedelta(minutes=8)).isoformat(), "duration": 60, "ring_seconds": 4},
             {"device_call_id": "104", "number": "9876500044", "direction": "outgoing", "subscription_id": "1",
              "sim_slot": 0, "started_at": (t0 + timedelta(minutes=12)).isoformat(), "duration": 55, "ring_seconds": 5}]
    r = await c.post("/app/calls/sync", headers=h, json={"calls": calls})
    sync = j(r)
    ck("calls: 3 work-SIM calls tracked, personal-SIM call ignored",
       sync.get("accepted") == 3 and (sync.get("rejected") or [{}])[0].get("reason") == "not_work_sim", sync)
    cid = {x["device_call_id"]: x["call_id"] for x in sync.get("calls", [])}
    r = await c.post("/app/calls/sync", headers=h, json={"calls": calls[:2]})
    ck("calls: re-sending the same calls creates no duplicates", j(r).get("accepted", 0) == 0, r.text)
    # real recording -> S3 -> Gemini
    audio = "/tmp/livecall.m4a"
    secs = call_audio(audio)
    data = open(audio, "rb").read()
    up = j(await c.post("/app/recordings/upload-url", headers=h, json={
        "call_id": cid.get("101"), "file_name": "Call recording 9876500011.m4a", "content_type": "audio/mp4",
        "size_bytes": len(data)}))
    async with httpx.AsyncClient(timeout=60) as raw:
        put = await raw.put(up.get("url"), content=data, headers=up.get("headers") or {})
    ck("recording: uploaded straight to S3 (Mumbai) via pre-signed URL", put.status_code == 200, put.text[:200])
    r = await c.post("/app/recordings/complete", headers=h, json={
        "s3_key": up.get("s3_key"), "size_bytes": len(data), "duration_seconds": max(int(secs), 238),
        "file_name": "Call recording 9876500011.m4a", "file_timestamp": (t0 + timedelta(seconds=245)).isoformat()})
    ck("recording: matched to the right call", j(r).get("call_id") == cid.get("101"), r.text)
    tone_audio("/tmp/tone.m4a")
    tdata = open("/tmp/tone.m4a", "rb").read()
    up2 = j(await c.post("/app/recordings/upload-url", headers=h, json={
        "call_id": cid.get("104"), "file_name": "Call recording 9876500044.m4a", "content_type": "audio/mp4",
        "size_bytes": len(tdata)}))
    async with httpx.AsyncClient(timeout=60) as raw:
        await raw.put(up2.get("url"), content=tdata, headers=up2.get("headers") or {})
    r = await c.post("/app/recordings/complete", headers=h, json={
        "s3_key": up2.get("s3_key"), "size_bytes": len(tdata), "duration_seconds": 55,
        "file_name": "Call recording 9876500044.m4a", "file_timestamp": (t0 + timedelta(minutes=12, seconds=60)).isoformat()})
    ck("recording: second recording (beep only) matched", j(r).get("call_id") == cid.get("104"), r.text)
    lead_id, tl = None, {}
    for _ in range(30):
        tl = j(await c.get("/app/leads", headers=h))
        if tl.get("total", 0) >= 4:
            lead_id = next((i["id"] for i in tl["items"] if "98765000" in str(i)), tl["items"][0]["id"])
            break
        await asyncio.sleep(2)
    ck("leads: background worker created leads from calls", lead_id is not None, tl)
    md = j(await c.get("/app/my-day", headers=h))
    ck("app: My Day lists the missed call to return", "missed_call" in {t.get("kind") for t in md.get("todo", [])}, md)
    r = await c.post(f"/app/calls/{cid.get('101')}/outcome", headers=h, json={
        "result_tag": "Connected", "status": "Interested", "temperature": "hot",
        "next_followup_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(), "note": "Wants 2 BHK, visit Saturday"})
    ck("app: after-call outcome + follow-up saved", r.status_code == 200, r.text)
    r = await c.post("/app/followups", headers=h, json={"lead_id": lead_id, "due_at": (datetime.now(UTC) + timedelta(hours=3)).isoformat()})
    fid = j(r).get("id")
    r2 = await c.post(f"/app/followups/{fid}/reschedule", headers=h, json={"due_at": (datetime.now(UTC) + timedelta(days=2)).isoformat()})
    r3 = await c.post(f"/app/followups/{fid}/complete", headers=h)
    ck("follow-ups: create, reschedule, complete", r.status_code in (200, 201) and r2.status_code == 200 and r3.status_code == 200,
       r.text + r2.text + r3.text)
    for p in ("/app/followups", "/app/calendar?view=week", f"/app/leads/{lead_id}", "/app/me/today",
              "/app/me/performance?period=week", "/app/me/leaderboard", "/app/inbox"):
        r = await c.get(p, headers=h)
        ck(f"app: {p[5:].split('?')[0]}", r.status_code == 200, r.text[:200])
    r = await c.post("/app/notes", headers=h, json={"lead_id": lead_id, "body": "Wife also coming for visit"})
    ck("app: add note", r.status_code in (200, 201), r.text)
    r = await c.patch(f"/app/leads/{lead_id}", headers=h, json={"temperature": "hot", "bhk": "2"})
    ck("app: edit lead", r.status_code == 200, r.text)
    r = await c.post("/app/leads", headers=h, json={"name": "Walk-in Kiran", "phone": "9876533344"})
    ck("app: add lead from phone", r.status_code in (200, 201), r.text)
    r = await c.post("/app/site-visits", headers=h, json={"lead_id": lead_id, "scheduled_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                                                      "project_id": pid})
    vid = j(r).get("id")
    ck("site visit: scheduled", r.status_code in (200, 201) and vid, r.text)
    up = j(await c.post(f"/app/site-visits/{vid}/photo-upload-url", headers=h))
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    async with httpx.AsyncClient(timeout=30) as raw:
        put = await raw.put(up.get("url"), content=png, headers=up.get("headers") or {})
    r = await c.post(f"/app/site-visits/{vid}/checkin", headers=h, json={"lat": 18.5913, "lng": 73.7389, "photo_s3_key": up.get("s3_key")})
    ck("site visit: photo upload + GPS check-in", put.status_code == 200 and r.status_code == 200, f"{put.status_code} {r.text}")
    r = await c.post(f"/app/site-visits/{vid}/outcome", headers=h, json={"outcome": "negotiation", "note": "Wants 2% off",
                                                                     "next_followup_at": (datetime.now(UTC) + timedelta(days=1)).isoformat()})
    ck("site visit: outcome", r.status_code == 200, r.text)
    r = await c.post("/app/bookings", headers=h, json={"lead_id": lead_id, "booking_value": 7200000, "project_id": pid})
    r2 = await c.get("/app/me/closes", headers=h)
    ck("booking: recorded + shows in my closes", r.status_code in (200, 201) and r2.status_code == 200, r.text + r2.text[:150])
    r = await c.post("/app/attendance/check-in", headers=h, json={"lat": 18.59, "lng": 73.73})
    r2 = await c.post("/app/attendance/check-out", headers=h, json={})
    ck("attendance: check-in + check-out", r.status_code in (200, 201) and r2.status_code in (200, 201), r.text + r2.text)
    r = await c.get(f"/app/calls/{cid.get('101')}/recording-url", headers=h)
    ck("recording: telecaller can play own recording", r.status_code == 200 and j(r).get("url"), r.text)
    r = await c.post("/app/heartbeat", headers=h, json={
        "permissions": {"call_log": True, "phone_state": True, "storage": True}, "recorder_enabled": True,
        "battery_optimisation_off": True, "autostart_ok": True, "app_version": 1, "work_sim_present": True})
    ck("app: heartbeat, no tamper flags", r.status_code == 200 and j(r).get("tamper_flags") == [], r.text)
    r = await c.get("/org/leads", headers=h)
    ck("security: telecaller cannot open owner screens", r.status_code == 403, r.text)

    # ---------------- Diala AI (real Gemini)
    async def ai_of(call_id):
        st, call = None, {}
        for _ in range(60):
            call = j(await c.get(f"/org/calls/{call_id}", headers=ow))
            st = call.get("ai_status")
            if st in ("done", "failed", "skipped_plan", "skipped_no_key", "skipped_cap", "not_eligible"):
                break
            await asyncio.sleep(5)
        return st, call
    st, call = await ai_of(cid.get("101"))
    ai = call.get("ai") or {}
    ck("AI: real call analysed by Gemini", st == "done", f"ai_status={st} {call.get('ai_error')}")
    summ = str(call.get("summary") or ai.get("summary") or "")
    note("AI summary: " + summ[:400])
    note(f"AI sentiment={call.get('sentiment')} score={call.get('script_score')} hot={call.get('hot_lead')}")
    ck("AI: conversation recognised", ai.get("conversation_present") is True, ai)
    r = await c.get(f"/org/calls/{cid.get('101')}/transcript", headers=ow)
    turns = j(r).get("turns") or []
    note("AI transcript first turns: " + " | ".join(f"{t.get('speaker')}: {t.get('text')}" for t in turns[:3])[:400])
    ck("AI: transcript with both speakers", r.status_code == 200 and len(turns) >= 4
       and {t.get("speaker") for t in turns} == {"Telecaller", "Customer"}, r.text[:300])
    r = await c.get(f"/app/calls/{cid.get('101')}/ai-suggestion", headers=h)
    sug = j(r).get("suggestion") or j(r)
    fs = sug.get("field_suggestions") or {}
    facts = {"2 BHK": "2" in str(fs.get("bhk", "")), "Wakad": "wakad" in str(fs.get("location_pref", "")).lower(),
             "budget ~75 lakh": 6500000 <= float(fs.get("budget_max") or 0) <= 8500000,
             "site visit Saturday": bool(sug.get("site_visit_requested_at"))
             and datetime.fromisoformat(sug["site_visit_requested_at"]).weekday() == 5
             and datetime.fromisoformat(sug["site_visit_requested_at"]) > datetime.now(UTC)}
    note(f"AI picked up: {facts}  raw={fs} visit={sug.get('site_visit_requested_at')}")
    ck("AI: key facts captured correctly (BHK, area, budget, visit)", sum(facts.values()) >= 3, facts)
    ck("AI: visit date is the coming Saturday (not a past date)", facts["site visit Saturday"], sug.get("site_visit_requested_at"))
    ck("AI: summary mentions the real details", any(w in summ.lower() for w in ("wakad", "2 bhk", "2bhk", "two bhk", "green acres")), summ)
    st2, call2 = await ai_of(cid.get("104"))
    ai2 = call2.get("ai") or {}
    note("AI on beep-only recording: " + str(call2.get("summary") or ai2.get("summary"))[:300])
    r = await c.get(f"/org/calls/{cid.get('104')}/transcript", headers=ow)
    ck("AI: beep-only recording -> no invented conversation",
       st2 == "done" and ai2.get("conversation_present") is False and not call2.get("hot_lead")
       and not (j(r).get("turns") or []), f"{st2} {ai2} {r.text[:200]}")

    # ---------------- owner dashboard, reports, exports
    for p in ("home", "telecallers", "calls", "leads", "followups", "ai-insights", "wins", "attendance"):
        r = await c.get(f"/org/dashboard/{p}", headers=ow)
        ck(f"dashboard: {p}", r.status_code == 200, r.text[:200])
    r = await c.get("/org/calls", headers=ow)
    ck("calls: owner sees all 3 work calls", j(r).get("total") == 3, r.text[:200])
    r = await c.get(f"/org/calls/{cid.get('101')}/recording-url", headers=ow)
    ck("recording: owner can play", r.status_code == 200, r.text)
    r = await c.get(f"/org/customers/{lead_id}/timeline", headers=ow)
    ck("leads: customer timeline", r.status_code == 200, r.text[:200])
    r = await c.get("/org/reports/preview", headers=ow, params={"report_type": "evening_report_owner"})
    ck("reports: evening report preview", r.status_code == 200, r.text[:200])
    r = await c.get("/org/reports", headers=ow)
    r2 = await c.put("/org/reports/preferences", headers=ow, json={"report_type": "morning_brief_owner", "channels": ["dashboard_inbox", "pdf"]})
    ck("reports: list + delivery preferences", r.status_code == 200 and r2.status_code == 200, r.text[:100] + r2.text[:200])
    r = await c.get("/org/alerts", headers=ow)
    items = j(r).get("items", [])
    ck("alerts: list", r.status_code == 200, r.text[:200])
    if items:
        a = items[0]["id"]
        r1 = await c.post(f"/org/alerts/{a}/acknowledge", headers=ow)
        r2 = await c.post(f"/org/alerts/{a}/resolve", headers=ow)
        ck("alerts: acknowledge + resolve", r1.status_code == 200 and r2.status_code == 200, r1.text + r2.text)
    r = await c.post("/org/exports", headers=ow, json={"type": "leads", "format": "csv"})
    eid = j(r).get("id")
    ex = {}
    for _ in range(30):
        ex = j(await c.get(f"/org/exports/{eid}", headers=ow))
        if ex.get("status") in ("done", "failed"):
            break
        await asyncio.sleep(2)
    ck("exports: leads CSV export finished", ex.get("status") == "done", ex)
    url = ex.get("download") or ex.get("download_url") or ex.get("url")
    url = url.get("url") if isinstance(url, dict) else url
    if url:
        async with httpx.AsyncClient(timeout=30) as raw:
            d = await raw.get(url)
        ck("exports: CSV downloads from S3", d.status_code == 200 and b"," in d.content[:500], d.status_code)
    for p in ("/org/inbox", "/org/audit", "/org/subscription", "/org/devices", "/org/device-requests", "/org/teams",
              "/org/leaves", "/org/settings/targets", "/org/settings/lead-capture-keys", "/org/bookings", "/org/exports"):
        r = await c.get(p, headers=ow)
        ck(f"owner: {p[5:]}", r.status_code == 200, r.text[:200])

    # ---------------- client suspension by super admin
    r = await c.post(f"/admin/tenants/{tid}/suspend", headers=sa, json={"reason": "live test"})
    r2 = await c.post("/org/teams", headers=ow, json={"name": "Blocked"})
    r3 = await c.post(f"/admin/tenants/{tid}/reactivate", headers=sa, json={})
    r4 = await c.post("/org/teams", headers=ow, json={"name": "Allowed again"})
    ck("admin: suspend blocks client changes, reactivate restores",
       r.status_code == 200 and r2.status_code == 403 and r3.status_code == 200 and r4.status_code == 201,
       f"{r.status_code} {r2.status_code} {r3.status_code} {r4.status_code}")

    # ---------------- isolation between clients
    r = await c.post("/admin/tenants", headers=sa, json={
        "name": f"LIVETEST {RUN} Other Realty", "plan": "basic", "seats_paid": 3, "timezone": "Asia/Kolkata",
        "owner": {"name": "Neha", "email": f"neha-{RUN}@{DOM}", "phone": "+919811100009"}})
    t2 = j(r)
    ids.append((t2.get("tenant") or {}).get("id"))
    o2, _ = await first_login(c, f"neha-{RUN}@{DOM}", t2.get("owner_temporary_password"), "Other#Owner2027!", "second client owner")
    r = await c.get("/org/calls", headers=o2)
    ck("isolation: other client sees none of these calls", j(r).get("total") == 0, r.text[:200])
    r = await c.get(f"/org/calls/{cid.get('101')}", headers=o2)
    r2 = await c.get(f"/org/leads/{lead_id}", headers=o2)
    r3 = await c.get(f"/org/calls/{cid.get('101')}/recording-url", headers=o2)
    ck("isolation: other client gets 404 on call, lead and recording",
       r.status_code == 404 and r2.status_code == 404 and r3.status_code == 404, f"{r.status_code} {r2.status_code} {r3.status_code}")

    # ---------------- rate limiting (last: uses up the login allowance for this IP)
    codes = []
    async with httpx.AsyncClient(timeout=20) as raw:
        for _ in range(12):
            rr = await raw.post(B + "/auth/login", json={"email": f"nobody-{RUN}@{DOM}", "password": "x", "client": "web"})
            codes.append(rr.status_code)
    ck("security: login brute force gets rate-limited (429)", 429 in codes, codes)


async def main():
    from app.database import dispose_engine
    sa_email, sa_pw = await make_test_admin()
    ids = []
    t = time.time()
    try:
        async with httpx.AsyncClient(timeout=60) as raw:
            await journey(C(raw), sa_email, sa_pw, ids)
    except Exception as e:  # noqa: BLE001
        import traceback
        ck("journey ran to the end", False, repr(e) + " " + traceback.format_exc()[-600:])
    finally:
        try:
            await cleanup(ids, sa_email)
        except Exception as e:  # noqa: BLE001
            ck("cleanup", False, repr(e))
        await dispose_engine()
    bad = [n for n, g in res if not g]
    print(f"LIVE|DONE| {len(res) - len(bad)}/{len(res)} checks passed in {time.time() - t:.0f}s run={RUN}", flush=True)
    for n in bad:
        print("LIVE|FAILED| " + n, flush=True)


asyncio.run(main())
