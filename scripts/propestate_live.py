"""Diala live test for the first client, PropEstate Ventures. Runs inside the API container (one-off ECS task).
Creates the real client and its four accounts (owner Harsh, manager Nidhi Dhariwal, telecallers Raj Dubey and
Nidhi Dubey). A throwaway test owner does the owner-side testing; Harsh's own account is created but never signed
into, so his password and two-step sign-in stay his. Every feature is exercised inside PropEstate over the public
HTTPS URL (test data is kept, by request); isolation and suspension are checked on a throwaway second client.
No password, key or code is ever printed. At the end the throwaway admin, owner, client and test phones are removed;
Harsh gets his password from a Menntun reset on the dashboard and resets his team's from there."""
import asyncio, io, os, secrets, subprocess, sys, time, uuid, wave
from datetime import datetime, timedelta, timezone
import httpx, pyotp

ROOT = os.environ.get("LIVE_BASE", "https://diala.menntun.in").rstrip("/")
B = ROOT + "/api/v1"
UTC = timezone.utc
RUN = secrets.token_hex(3)
OWNER = ("Harsh", "harsh@diala.in")
MANAGER = ("Nidhi Dhariwal", "nidhi.d@diala.in")
TC1 = ("Raj Dubey", "raj.dubey@diala.in")
TC2 = ("Nidhi Dubey", "nidhi@diala.in")
PW = lambda: "Pv#" + secrets.token_urlsafe(14) + "7k"  # noqa: E731  random per run, never printed
DOM = "livetest.diala.in"
QA_OWNER = ("Live Test Owner", f"qa-owner-{RUN}@{DOM}")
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


async def retire_test_access(tid):
    """PropEstate stays. The throwaway owner is deactivated and signed out; the test phones are released so
    Raj's and Nidhi's real phones register directly; everyone the test signed into is signed out."""
    from sqlalchemy import select, update
    from app.database import admin_session
    from app.enums import DeviceStatus, Role, UserStatus
    from app.models_tenancy import Device, User
    from app.services.auth import revoke_all_tokens
    from app.services.tenants import owner_of
    async with admin_session() as db:
        qa = (await db.execute(select(User).where(User.email == QA_OWNER[1]))).scalars().first()
        if qa:
            qa.status = UserStatus.deactivated
        users = (await db.execute(select(User).where(User.tenant_id == tid))).scalars().all()
        for u in users:
            await revoke_all_tokens(db, u.id)
        await db.execute(update(Device).where(Device.tenant_id == tid, Device.device_id.like("livetest%"))
                         .values(status=DeviceStatus.revoked))
    async with admin_session() as db:
        o = await owner_of(db, tid)
        left = (await db.execute(select(Device).where(Device.tenant_id == tid, Device.status == DeviceStatus.active))).scalars().all()
        active = {u.email for u in (await db.execute(select(User).where(User.tenant_id == tid,
                                                                       User.status == UserStatus.active))).scalars().all()}
    ck("handover: Harsh is now PropEstate's owner; the test owner is removed", o is not None and o.email == OWNER[1], getattr(o, "email", None))
    ck("handover: test phones released (real phones register without approval)", not left, len(left))
    ck("handover: exactly the four real people remain", active == {OWNER[1], MANAGER[1], TC1[1], TC2[1]}, active)
    _ = Role


async def cleanup(tenant_ids, sa_email):
    from sqlalchemy import delete, select, update
    from app.database import admin_session
    from app.models_tenancy import Tenant, User
    from app.services.retention import run_retention
    keep = [t[1] for t in tenant_ids if isinstance(t, tuple)]
    tids = [uuid.UUID(t) for t in tenant_ids if t and not isinstance(t, tuple)]
    if keep:
        await retire_test_access(uuid.UUID(keep[0]))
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


async def mgr_and_second_tc(c, ow, mg_temp, users, cid, lead_id):
    """Second telecaller (Nidhi Dubey) on her phone, shared-customer flow, then the manager's view and limits."""
    t2_temp, _ = users[TC2[1]]
    ah = {"X-Device-Id": f"livetest2-{RUN}", "X-App-Version": "1"}
    r = await c.post("/auth/login", headers=ah, json={"email": TC2[1], "password": t2_temp, "client": "app",
                                                      "device_id": f"livetest2-{RUN}", "model": "Redmi 13C (test)", "manufacturer": "Xiaomi"})
    h2 = {**ah, "Authorization": f"Bearer {j(r).get('access_token')}"}
    r = await c.post("/auth/password/change", headers=h2, json={"current_password": t2_temp, "new_password": PW()})
    h2 = {**ah, "Authorization": f"Bearer {j(r).get('access_token')}"}
    ck("app: Nidhi Dubey logs in and sets her password", r.status_code == 200, r.text[:200])
    cfg = j(await c.get("/app/config", headers=h2))
    await c.post("/app/consent", headers=h2, json={"text_version": cfg.get("consent", {}).get("version")})
    r = await c.post("/app/setup-check", headers=h2, json={
        "permissions": {"call_log": True, "phone_state": True, "storage": True}, "recorder_enabled": True,
        "battery_optimisation_off": True, "autostart_ok": True, "work_sim_detected": True,
        "work_sim_subscription_id": "1", "work_sim_slot": 0, "test_recording_found": True})
    ck("app: Nidhi Dubey consent + setup wizard", j(r).get("passed") is True, r.text[:200])
    ck("app: config lists projects, lead statuses and call results for the app's forms",
       bool(cfg.get("projects")) and bool(cfg.get("lead_statuses")) and bool(cfg.get("result_tags")), str(cfg)[:300])
    t = datetime.now(UTC) - timedelta(minutes=5)
    r = await c.post("/app/calls/sync", headers=h2, json={"calls": [
        {"device_call_id": "201", "number": "9876500011", "direction": "outgoing", "subscription_id": "1", "sim_slot": 0,
         "started_at": t.isoformat(), "duration": 95, "ring_seconds": 5},
        {"device_call_id": "202", "number": "9876500077", "direction": "incoming", "subscription_id": "1", "sim_slot": 0,
         "started_at": (t + timedelta(minutes=2)).isoformat(), "duration": 40, "ring_seconds": 3}]})
    ck("calls: Nidhi Dubey's 2 work calls tracked", j(r).get("accepted") == 2, r.text[:200])
    sh = {}
    for _ in range(20):
        sh = j(await c.get("/org/dashboard/shared-customers", headers=ow))
        if sh.get("items"):
            break
        await asyncio.sleep(2)
    ck("shared customers: Nidhi Dubey calling Raj's customer is flagged", bool(sh.get("items")), str(sh)[:200])
    if sh.get("items"):
        r = await c.post(f"/org/shared-customers/{sh['items'][0]['id']}/decide", headers=ow, json={"decision": "keep"})
        ck("shared customers: owner decides (Raj keeps the customer)", r.status_code == 200, r.text[:200])
    r = await c.get("/app/me/leaderboard", headers=h2)
    ck("app: Nidhi Dubey sees the leaderboard", r.status_code == 200, r.text[:200])
    r = await c.get(f"/app/calls/{cid.get('101')}/recording-url", headers=h2)
    ck("security: a telecaller can't play a colleague's recording", r.status_code in (403, 404), r.text[:200])

    r = await c.post("/auth/login", json={"email": MANAGER[1], "password": users_mgr_temp(mg_temp), "client": "web"})
    mh = {"Authorization": f"Bearer {j(r).get('access_token')}"}
    r = await c.post("/auth/password/change", headers=mh, json={"current_password": mg_temp, "new_password": PW()})
    ck("manager: Nidhi Dhariwal first login, sets password (no 2FA needed)",
       r.status_code == 200 and not j(r).get("two_factor_setup_required"), r.text[:200])
    mh = {"Authorization": f"Bearer {j(r).get('access_token')}"}
    for p in ("home", "telecallers", "calls", "leads", "followups", "ai-insights", "wins", "attendance", "shared-customers"):
        r = await c.get(f"/org/dashboard/{p}", headers=mh)
        ck(f"manager dashboard: {p}", r.status_code == 200, r.text[:200])
    r = j(await c.get("/org/dashboard/telecallers", headers=mh, params={"range": "today"}))
    names = {x.get("name") for x in r.get("table", [])}
    ck("manager: sees her team's telecallers (Raj, Nidhi Dubey)", {TC1[0], TC2[0]} <= names, names)
    r = await c.get("/org/calls", headers=mh)
    ck("manager: sees the team's calls", j(r).get("total", 0) >= 5, r.text[:200])
    r = await c.get(f"/org/calls/{cid.get('101')}/recording-url", headers=mh)
    ck("manager: can play team recordings", r.status_code == 200, r.text[:200])
    r = await c.get(f"/org/customers/{lead_id}/timeline", headers=mh)
    ck("manager: customer history", r.status_code == 200, r.text[:200])
    r = await c.patch("/org/settings", headers=mh, json={"track_working_hours_only": True})
    ck("manager: cannot change settings (owner only)", r.status_code == 403, r.text[:200])
    r = await c.post("/org/users", headers=mh, json={"name": "X", "email": f"x-{RUN}@{DOM}", "role": "telecaller"})
    ck("manager: cannot add people (owner only)", r.status_code == 403, r.text[:200])
    r = await c.get("/org/audit", headers=mh)
    ck("manager: cannot open the audit log (owner only)", r.status_code == 403, r.text[:200])
    r = await c.post("/org/settings/suggestions", headers=mh, json={"area": "Targets", "suggestion": "Live test suggestion: daily target 60 calls"})
    ck("manager: can suggest a settings change to the owner", r.status_code in (200, 201), r.text[:200])
    r = await c.post("/org/exports", headers=mh, json={"type": "calls", "format": "xlsx"})
    ck("manager: can export her team's calls", r.status_code in (200, 201, 202), r.text[:200])
    r = await c.post("/org/notes", headers=mh, json={"lead_id": lead_id, "body": "Manager note (live test)"})
    ck("manager: can add a note on a team lead", r.status_code in (200, 201), r.text[:200])
    inbox = j(await c.get("/org/inbox", headers=ow))
    ck("owner: the manager's suggestion reaches the owner's inbox", "suggest" in str(inbox).lower(), str(inbox)[:200])


def users_mgr_temp(t):
    return t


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
    r = await c.get("/admin/tenants", headers=sa, params={"q": "PropEstate", "size": 50})
    if "PropEstate Ventures" in r.text:
        ck("admin: PropEstate Ventures not created twice", False, "PropEstate Ventures already exists; stopping")
        raise SystemExit("already created")
    r = await c.post("/admin/tenants", headers=sa, json={
        "name": "PropEstate Ventures", "plan": "pro", "seats_paid": 5, "timezone": "Asia/Kolkata", "summary_language": "hinglish",
        "owner": {"name": QA_OWNER[0], "email": QA_OWNER[1]}})
    ten = j(r)
    tid = (ten.get("tenant") or {}).get("id") or ten.get("id")
    ids.append(("propestate", tid))
    note(f"PropEstate Ventures tenant id {tid}")
    ck("admin: create client + owner (temp password shown once)", r.status_code == 201 and ten.get("owner_temporary_password"), r.text)
    r = await c.get("/admin/tenants", headers=sa)
    ck("admin: clients list", r.status_code == 200 and tid in r.text, r.text[:200])
    r = await c.patch(f"/admin/tenants/{tid}", headers=sa, json={"seats_paid": 5})
    ck("admin: edit client", r.status_code == 200, r.text)
    today = datetime.now(UTC).date()
    r = await c.put(f"/admin/tenants/{tid}/subscription", headers=sa, json={
        "plan": "pro", "seats": 5, "period_start": today.isoformat(),
        "period_end": (today + timedelta(days=30)).isoformat(), "status": "trial", "amount_inr": 0,
        "notes": "First client; live test 24 Dec 2026"})
    ck("admin: set subscription (manual billing)", r.status_code == 200, r.text)
    r = await c.get(f"/admin/tenants/{tid}/payments", headers=sa)
    ck("admin: payments history opens", r.status_code == 200, r.text[:200])
    for p in ("/admin/kpis", "/admin/usage", "/admin/system-health", "/admin/ai-models", "/admin/devices",
              "/admin/audit", "/admin/users", "/admin/releases", "/admin/subscriptions/renewals", "/admin/digest/preview"):
        r = await c.get(p, headers=sa)
        ck(f"admin: {p.split('/admin/')[1]}", r.status_code == 200, r.text[:200])
    r = await c.get("/admin/ai-models", headers=sa)
    ck("admin: AI models = Gemini flash-lite + flash", "gemini-3.1-flash-lite" in r.text and "gemini-3.6-flash" in r.text, r.text[:300])

    # ---------------- owner setup
    ow, _ = await first_login(c, QA_OWNER[1], ten["owner_temporary_password"], PW(), "test owner")
    r = await c.post("/org/users", headers=ow, json={"name": OWNER[0], "email": OWNER[1], "role": "client_admin"})
    ck("team: Harsh added as PropEstate owner (his account is not signed into by this test)",
       r.status_code in (200, 201) and j(r).get("temporary_password"), r.text[:200])
    r = await c.get("/org/settings", headers=ow)
    ck("settings: load", r.status_code == 200, r.text[:200])
    r = await c.patch("/org/settings", headers=ow, json={"track_working_hours_only": False})
    ck("settings: update", r.status_code == 200, r.text[:200])
    r = await c.post("/org/settings/projects", headers=ow, json={"name": "Green Acres (test)"})
    pid = j(r).get("id")
    r2 = await c.put(f"/org/settings/projects/{pid}", headers=ow, json={"name": "Green Acres (test)", "location": "Wakad"})
    ck("settings: projects create + edit", r.status_code in (200, 201) and r2.status_code == 200, r.text + r2.text)
    r = await c.post("/org/settings/lead-statuses", headers=ow, json={"name": "On hold", "colour": "grey", "order": 20})
    r2 = await c.delete(f"/org/settings/lookups/lead-statuses/{j(r).get('id')}", headers=ow)
    ck("settings: lead status add + remove", r.status_code in (200, 201) and r2.status_code in (200, 204), r.text + r2.text)
    r = await c.post("/org/settings/tags", headers=ow, json={"name": "VIP (test)", "category": "custom", "colour": "purple"})
    ck("settings: custom tag", r.status_code in (200, 201), r.text)
    r = await c.post("/org/users", headers=ow, json={"name": MANAGER[0], "email": MANAGER[1], "role": "manager"})
    mg = j(r)
    mg_temp, mg_id = mg.get("temporary_password"), mg.get("id") or (mg.get("user") or {}).get("id")
    ck("team: add manager Nidhi Dhariwal (temp password once)", r.status_code in (200, 201) and mg_temp, r.text)
    r = await c.post("/org/teams", headers=ow, json={"name": "PropEstate Sales", "manager_id": mg_id})
    team = j(r).get("id")
    ck("team: create team led by the manager", r.status_code == 201, r.text)
    users = {}
    for name, email in (TC1, TC2):
        r = await c.post("/org/users", headers=ow, json={"name": name, "email": email, "role": "telecaller", "team_id": team})
        u = j(r)
        users[email] = (u.get("temporary_password"), u.get("id") or (u.get("user") or {}).get("id"))
        ck(f"team: add telecaller {name} (temp password once)", r.status_code in (200, 201) and u.get("temporary_password"), r.text)
    tc_temp, tc_id = users[TC1[1]]
    r = await c.get("/org/users", headers=ow)
    ck("team: users list shows all 4 people", r.status_code == 200 and all(e in r.text for e in (OWNER[1], MANAGER[1], TC1[1], TC2[1])), r.text[:200])
    r = await c.post("/org/settings/targets", headers=ow, json={
        "scope": "user", "scope_id": tc_id, "period": "month", "metric": "bookings", "value": 4,
        "effective_from": today.replace(day=1).isoformat()})
    ck("settings: monthly target", r.status_code in (200, 201), r.text)
    r = await c.post("/org/holidays", headers=ow, json={"date": "2027-01-26", "name": "Republic Day"})
    r2 = await c.delete("/org/holidays/2027-01-26", headers=ow)
    await c.post("/org/holidays", headers=ow, json={"date": "2027-01-26", "name": "Republic Day"})
    ck("settings: holiday add + remove", r.status_code in (200, 201) and r2.status_code == 204, r.text + r2.text)
    ld = (today + timedelta(days=10)).isoformat()
    r = await c.post(f"/org/users/{tc_id}/leave", headers=ow, json={"date": ld})
    r2 = await c.delete(f"/org/users/{tc_id}/leave/{ld}", headers=ow)
    ck("team: mark leave + remove it", r.status_code in (200, 201) and r2.status_code in (200, 204), r.text + r2.text)
    r = await c.post("/org/settings/lead-capture-keys", headers=ow, json={
        "name": "Website (test)", "source": "Website", "assignment_rule": "fixed_user", "assign_user_id": tc_id})
    key = j(r).get("api_key")
    ck("lead capture: API key created", r.status_code in (200, 201) and key, r.text)
    body = {"event_id": f"web-{RUN}", "name": "Test Priya Web", "phone": "+91 98200 12345", "budget": "60-75 lakh", "bhk": "2"}
    r = await c.post(f"/webhooks/leads/{key}", json=body)
    ck("lead capture: website lead arrives by webhook", r.status_code == 201 and j(r).get("created") is True, r.text)
    r = await c.post(f"/webhooks/leads/{key}", json=body)
    ck("lead capture: duplicate event not double-created", r.status_code in (200, 201) and j(r).get("created") is False, r.text)
    r = await c.post("/webhooks/leads/dlc_wrongkey", json=body)
    ck("lead capture: wrong key rejected", r.status_code == 401, r.text)
    hi = {**ow, "Idempotency-Key": f"lead-{RUN}"}
    r = await c.post("/org/leads", headers=hi, json={"name": "Test Sunil Manual", "phone": "9876511122"})
    r2 = await c.post("/org/leads", headers=hi, json={"name": "Test Sunil Manual", "phone": "9876511122"})
    man = j(r).get("id")
    ck("leads: create manually (safe to retry)", r.status_code == 201 and j(r2).get("id") == man, r.text + r2.text)
    r = await c.post("/org/leads", headers=ow, json={"name": "Test Archive Me", "phone": "9876511199"})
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
    ah = {"X-Device-Id": f"livetest-{RUN}", "X-App-Version": "1"}
    r = await c.post("/auth/login", headers=ah, json={"email": TC1[1], "password": tc_temp, "client": "app",
                                                      "device_id": f"livetest-{RUN}", "model": "Galaxy A35 (test)", "manufacturer": "Samsung"})
    ck("app: Raj Dubey logs in on a phone", r.status_code == 200, r.text)
    h = {**ah, "Authorization": f"Bearer {j(r).get('access_token')}"}
    r = await c.post("/auth/password/change", headers=h, json={"current_password": tc_temp, "new_password": PW()})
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
    r = await c.post("/app/leads", headers=h, json={"name": "Test Walk-in Kiran", "phone": "9876533344"})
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

    # ---------------- manager Nidhi Dhariwal + second telecaller Nidhi Dubey
    await mgr_and_second_tc(c, ow, mg_temp, users, cid, lead_id)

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
    t2id = (t2.get("tenant") or {}).get("id")
    r = await c.post(f"/admin/tenants/{t2id}/suspend", headers=sa, json={"reason": "live test"})
    r2 = await c.post("/org/teams", headers=o2, json={"name": "Blocked"})
    r3 = await c.post(f"/admin/tenants/{t2id}/reactivate", headers=sa, json={})
    r4 = await c.post("/org/teams", headers=o2, json={"name": "Allowed again"})
    ck("admin: suspend blocks client changes, reactivate restores (throwaway client)",
       r.status_code == 200 and r2.status_code == 403 and r3.status_code == 200 and r4.status_code == 201,
       f"{r.status_code} {r2.status_code} {r3.status_code} {r4.status_code}")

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
