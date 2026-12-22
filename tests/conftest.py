"""Test harness: local PostgreSQL + Redis + moto S3 server (MinIO stand-in).

* migrations run once per session (downgrade base -> upgrade head)
* every test starts with empty tenant tables and an empty Redis db
* Gemini is never called: ``app.integrations.gemini_client`` is mocked in AI tests
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for line in (ROOT / ".env.test").read_text().splitlines():
    if line.strip() and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())
os.environ.setdefault("ARQ_INLINE", "true")
os.environ.setdefault("RATE_LIMIT_ENABLED", "false")
sys.path.insert(0, str(ROOT))

import boto3  # noqa: E402
import httpx  # noqa: E402
import pyotp  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402

TOTP_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
PASSWORD = "Str0ng#Passw0rd"
S3_PORT = int(os.environ["S3_ENDPOINT_URL"].rsplit(":", 1)[1])


def _port_open(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture(scope="session", autouse=True)
def s3_server():
    proc = None
    if not _port_open(S3_PORT):
        proc = subprocess.Popen([sys.executable, "-m", "moto.server", "-p", str(S3_PORT)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            if _port_open(S3_PORT):
                break
            time.sleep(0.1)
    s3 = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT_URL"], region_name="ap-south-1")
    for b in ("S3_BUCKET_RECORDINGS", "S3_BUCKET_MEDIA", "S3_BUCKET_EXPORTS", "S3_BUCKET_RELEASES"):
        try:
            s3.create_bucket(Bucket=os.environ[b], CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
        except Exception:  # noqa: BLE001
            pass
    yield
    if proc:
        proc.terminate()


@pytest.fixture(scope="session", autouse=True)
def record_openapi_examples():
    yield
    from app.openapi_examples import ExampleRecorder, recording_enabled
    if recording_enabled():
        ExampleRecorder.dump()


@pytest.fixture(scope="session", autouse=True)
def migrated_db():
    from app.cli.migrate import run
    run(["downgrade", "base"])
    run(["upgrade", "head"])
    yield


KEEP = {"alembic_version", "plans", "ai_model_config", "supported_device_models", "wa_rate_card",
        "wa_call_rate_card"}


@pytest.fixture(autouse=True)
async def clean_state(migrated_db):
    from app.database import raw_session
    from app.models_all import Base
    from app.redis_client import get_redis
    tables = [t for t in Base.metadata.tables if t not in KEEP]
    async with raw_session() as db:
        await db.execute(text("TRUNCATE " + ", ".join(tables) + " CASCADE"))
    await get_redis().flushdb()
    yield


@pytest.fixture
async def client():
    from app.main import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# ---------------------------------------------------------------- factories
async def make_tenant(name: str = "Acme Realty", plan: str = "pro", seats: int = 10, tz: str = "Asia/Kolkata",
                      settings: dict | None = None, working_hours: dict | None = None) -> uuid.UUID:
    from datetime import timedelta

    from app.database import admin_session
    from app.enums import Plan, SubscriptionStatus, TenantStatus
    from app.models_tenancy import Subscription, Tenant
    from app.services.reference_data import seed_tenant_lookups
    from app.utils.time import DEFAULT_WORKING_HOURS, local_today
    tid = uuid.uuid4()
    async with admin_session() as db:
        db.add(Tenant(id=tid, name=name, timezone=tz, plan=Plan(plan), seats_paid=seats,
                      status=TenantStatus.active, settings=settings or {},
                      working_hours=working_hours or DEFAULT_WORKING_HOURS))
        await db.flush()
        await seed_tenant_lookups(db, tid)
        today = local_today(tz)
        db.add(Subscription(tenant_id=tid, plan=Plan(plan), seats=seats, period_start=today - timedelta(days=1),
                            period_end=today + timedelta(days=30), amount_inr=0, status=SubscriptionStatus.active,
                            is_current=True))
    return tid


async def make_user(tenant_id: uuid.UUID | None, role: str, *, name: str | None = None, email: str | None = None,
                    team_id: uuid.UUID | None = None, manager_id: uuid.UUID | None = None, totp: bool | None = None,
                    work_sim: str | None = "+919800000001", sub_role: str | None = None) -> dict:
    from app.database import admin_session
    from app.enums import Role, UserStatus
    from app.models_tenancy import User
    from app.utils.crypto import encrypt
    from app.utils.passwords import hash_password
    uid = uuid.uuid4()
    email = email or f"{role}-{uid.hex[:8]}@test.in"
    totp = role in ("super_admin", "client_admin") if totp is None else totp
    async with admin_session() as db:
        db.add(User(id=uid, tenant_id=tenant_id, name=name or f"{role} {uid.hex[:4]}", email=email, role=Role(role),
                    status=UserStatus.active, password_hash=_HASH, must_change_password=False, team_id=team_id,
                    manager_id=manager_id, totp_enabled=totp, totp_secret=encrypt(TOTP_SECRET) if totp else None,
                    work_sim_number=work_sim if role == "telecaller" else None, sub_role=sub_role))
    return {"id": uid, "email": email, "role": role, "tenant_id": tenant_id}


from app.utils.passwords import hash_password as _hp  # noqa: E402

_HASH = _hp(PASSWORD)


async def make_team(tenant_id: uuid.UUID, name: str, manager_id: uuid.UUID | None) -> uuid.UUID:
    from app.database import admin_session
    from app.models_tenancy import Team
    tid = uuid.uuid4()
    async with admin_session() as db:
        db.add(Team(id=tid, tenant_id=tenant_id, name=name, manager_id=manager_id))
    return tid


async def login(client: httpx.AsyncClient, user: dict, *, device_id: str | None = None,
                app_version: int = 100) -> dict:
    body = {"email": user["email"], "password": PASSWORD, "client": "app" if device_id else "web"}
    headers = {}
    if device_id:
        headers = {"X-Device-Id": device_id, "X-App-Version": str(app_version)}
        body.update({"device_id": device_id, "model": "Redmi Note 13", "manufacturer": "Xiaomi"})
    if user["role"] in ("super_admin", "client_admin") or user.get("totp"):
        body["totp_code"] = pyotp.TOTP(TOTP_SECRET).now()
    r = await client.post("/api/v1/auth/login", json=body, headers=headers)
    assert r.status_code == 200, r.text
    tok = r.json()
    h = {"Authorization": f"Bearer {tok['access_token']}"}
    h.update(headers)
    return {"headers": h, "tokens": tok}


async def app_ready(client: httpx.AsyncClient, user: dict, device_id: str = "dev-1") -> dict:
    """Telecaller logged in on the app with consent + setup check passed."""
    s = await login(client, user, device_id=device_id)
    h = s["headers"]
    r = await client.post("/api/v1/app/consent", json={"text_version": "v1"}, headers=h)
    assert r.status_code == 200, r.text
    r = await client.post("/api/v1/app/setup-check", json={
        "permissions": {"call_log": True, "phone_state": True, "storage": True, "contacts": True},
        "recorder_enabled": True, "battery_optimisation_off": True, "autostart_ok": True,
        "work_sim_detected": True, "test_recording_found": True}, headers=h)
    assert r.status_code == 200, r.text
    return s


@pytest.fixture
async def org(client):
    """A tenant with owner, manager (team A), two telecallers in team A, one in team B."""
    tid = await make_tenant()
    owner = await make_user(tid, "client_admin", name="Asha Owner")
    mgr = await make_user(tid, "manager", name="Manoj Manager")
    mgr_b = await make_user(tid, "manager", name="Bina Manager")
    team_a = await make_team(tid, "Team A", mgr["id"])
    team_b = await make_team(tid, "Team B", mgr_b["id"])
    t1 = await make_user(tid, "telecaller", name="Ravi", team_id=team_a, manager_id=mgr["id"],
                         work_sim="+919800000001")
    t2 = await make_user(tid, "telecaller", name="Sita", team_id=team_a, manager_id=mgr["id"],
                         work_sim="+919800000002")
    t3 = await make_user(tid, "telecaller", name="Kiran", team_id=team_b, manager_id=mgr_b["id"],
                         work_sim="+919800000003")
    return {"tenant_id": tid, "owner": owner, "manager": mgr, "manager_b": mgr_b, "team_a": team_a,
            "team_b": team_b, "t1": t1, "t2": t2, "t3": t3}


def recent_today(*, minutes: int = 0, hours: int = 0, tz: str = "Asia/Kolkata") -> datetime:
    """A start time `minutes`/`hours` ago, but never before today's local midnight
    in the tenant time zone, so call-based "today" assertions hold when the suite
    runs just after midnight IST (e.g. at 00:16). Never more than ~6 min in the
    future, well inside the API's 10-minute clock tolerance."""
    from zoneinfo import ZoneInfo
    now = datetime.now(timezone.utc)
    want = now - timedelta(minutes=minutes, hours=hours)
    local_midnight = now.astimezone(ZoneInfo(tz)).replace(hour=0, minute=0, second=0, microsecond=0)
    floor = local_midnight.astimezone(timezone.utc) + timedelta(seconds=30)
    return max(want, floor)
