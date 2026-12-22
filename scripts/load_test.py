"""Basic load test (checkpoint 16): 200 concurrent call-sync requests and
200 concurrent dashboard-home requests against a real gunicorn server.

    python scripts/load_test.py --db diala_load --workers 4 --concurrency 200

Seeds a fresh database (1 tenant, 20 telecallers with consented + set-up
phones, 20 client admins), starts gunicorn, logs everyone in, then fires the
requests at once and prints p50 / p95 / p99 and error counts. Exits non-zero
when any request fails or p95 >= 500 ms.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def env_for(db: str) -> dict[str, str]:
    env = dict(os.environ)
    for line in open(os.path.join(ROOT, ".env.test")):
        if "=" in line and not line.startswith("#"):
            k, v = line.strip().split("=", 1)
            env.setdefault(k, v)
    # production-like: jobs go to Redis and the in-process arq consumer (host leader) runs them
    env.update(DB_NAME=db, ENABLE_BACKGROUND="true", ARQ_INLINE="false", APP_ENV="test", LOG_LEVEL="warning",
               REDIS_DB="7")
    return env


async def seed(n_tc: int, n_admin: int) -> dict:
    from app.database import admin_session
    from app.enums import Role, UserStatus
    from app.models_tenancy import Device, Subscription, Tenant, User, Consent
    from app.services.reference_data import seed_tenant_lookups
    from app.utils.crypto import encrypt
    from app.utils.passwords import hash_password
    from app.utils.time import utcnow
    pw = hash_password("Load#Test#2026")
    tid = uuid.uuid4()
    users = {"tc": [], "admin": []}
    async with admin_session() as db:
        db.add(Tenant(id=tid, name="Load Co", seats_paid=1000, status="active", settings={}, working_hours={}))
        await db.flush()
        await seed_tenant_lookups(db, tid)
        db.add(Subscription(tenant_id=tid, plan="pro", seats=1000, period_start=utcnow().date(),
                            period_end=utcnow().date() + timedelta(days=30), status="active", is_current=True))
        for i in range(n_tc):
            uid = uuid.uuid4()
            db.add(User(id=uid, tenant_id=tid, name=f"TC {i}", email=f"tc{i}-{uid.hex[:6]}@load.in",
                        role=Role.telecaller, status=UserStatus.active, password_hash=pw, must_change_password=False,
                        work_sim_subscription_id="2"))
            await db.flush()
            db.add(Device(id=uuid.uuid4(), tenant_id=tid, user_id=uid, device_id=f"dev-{i}", status="active",
                          setup_passed_at=utcnow(), setup_result={"work_sim_subscription_id": "2"}))
            db.add(Consent(tenant_id=tid, user_id=uid, consent_type="employee_monitoring", text_version="v1",
                           accepted_at=utcnow()))
            users["tc"].append((f"tc{i}-{uid.hex[:6]}@load.in", f"dev-{i}"))
        for i in range(n_admin):
            uid = uuid.uuid4()
            email = f"adm{i}-{uid.hex[:6]}@load.in"
            db.add(User(id=uid, tenant_id=tid, name=f"Admin {i}", email=email, role=Role.client_admin,
                        status=UserStatus.active, password_hash=pw, must_change_password=False, totp_enabled=True,
                        totp_secret=encrypt("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")))
            users["admin"].append(email)
    from app.database import dispose_engine
    await dispose_engine()  # the engine belongs to this event loop
    return users


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


async def blast(base: str, users: dict, concurrency: int) -> int:
    import httpx
    import pyotp
    limits = httpx.Limits(max_connections=concurrency + 10, max_keepalive_connections=concurrency + 10)
    async with httpx.AsyncClient(base_url=base, timeout=30, limits=limits) as c:
        tc_heads = []
        for k, (email, dev) in enumerate(users["tc"]):
            h = {"X-Device-Id": dev, "X-App-Version": "100"}
            r = await c.post("/api/v1/auth/login", headers={**h, "X-Forwarded-For": f"10.0.1.{k}"}, json={"email": email, "password": "Load#Test#2026",
                                                                    "client": "app", "device_id": dev})
            r.raise_for_status()
            tc_heads.append({**h, "Authorization": "Bearer " + r.json()["access_token"]})
        adm_heads = []
        for k, email in enumerate(users["admin"]):
            r = await c.post("/api/v1/auth/login", headers={"X-Forwarded-For": f"10.0.2.{k}"}, json={"email": email, "password": "Load#Test#2026",
                                                         "totp_code": pyotp.TOTP("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP").now()})
            r.raise_for_status()
            adm_heads.append({"Authorization": "Bearer " + r.json()["access_token"]})
        base_t = datetime.now(timezone.utc) - timedelta(hours=3)

        async def sync(i: int) -> tuple[float, int]:
            h = tc_heads[i % len(tc_heads)]
            calls = [{"device_call_id": f"r{i}-c{j}", "number": f"9{(i * 37 + j * 101) % 900000000 + 100000000}",
                      "direction": ("outgoing", "incoming", "missed")[j % 3], "subscription_id": "2", "sim_slot": 1,
                      "started_at": (base_t + timedelta(seconds=i * 7 + j)).isoformat(), "duration": (j * 13) % 200,
                      "ring_seconds": 5} for j in range(10)]
            t = time.perf_counter()
            r = await c.post("/api/v1/app/calls/sync", headers=h, json={"calls": calls})
            return (time.perf_counter() - t) * 1000, r.status_code

        async def home(i: int) -> tuple[float, int]:
            t = time.perf_counter()
            r = await c.get("/api/v1/org/dashboard/home", headers=adm_heads[i % len(adm_heads)])
            return (time.perf_counter() - t) * 1000, r.status_code

        async def healthz(i: int) -> tuple[float, int]:
            t = time.perf_counter()
            r = await c.get("/healthz")
            return (time.perf_counter() - t) * 1000, r.status_code

        async def me(i: int) -> tuple[float, int]:
            t = time.perf_counter()
            r = await c.get("/api/v1/auth/me", headers=adm_heads[i % len(adm_heads)])
            return (time.perf_counter() - t) * 1000, r.status_code

        failures = 0
        for name, fn in (("baseline_healthz", healthz), ("baseline_auth_me", me)):
            res = await asyncio.gather(*(fn(i) for i in range(concurrency)))
            lat = [r[0] for r in res]
            print(f"{name:15s} n={len(res)} p50={statistics.median(lat):.0f}ms p95={pct(lat, 95):.0f}ms "
                  "(floor of this machine: no business logic)")
        for name, fn in (("sync", sync), ("dashboard_home", home)):
            await asyncio.gather(*(fn(10_000 + i) for i in range(10)))  # warm-up (pools, caches)
            res = await asyncio.gather(*(fn(i) for i in range(concurrency)))
            lat = [r[0] for r in res]
            errors = [r[1] for r in res if r[1] >= 400]
            p95 = pct(lat, 95)
            print(f"{name:15s} n={len(res)} errors={len(errors)} {sorted(set(errors))} p50={statistics.median(lat):.0f}ms "
                  f"p95={p95:.0f}ms p99={pct(lat, 99):.0f}ms max={max(lat):.0f}ms")
            if errors or p95 >= 500:
                failures += 1
            if name == "sync":
                # let the background processor finish before measuring the next scenario in isolation
                t = time.perf_counter()
                from sqlalchemy import text as _t
                from app.database import raw_session
                while True:
                    async with raw_session() as db:
                        left = (await db.execute(_t("select count(*) from calls where processed_at is null"))).scalar()
                    if not left or time.perf_counter() - t > 300:
                        break
                    await asyncio.sleep(0.5)
                print(f"{'':15s} background processing of synced calls drained in {time.perf_counter() - t:.1f}s "
                      f"(left: {left})")
        # sustained, production-like arrival rate (open loop)
        for name, fn in (("sync_sustained", sync), ("home_sustained", home)):
            res: list = []
            tasks = []
            offset = 50_000 if name.startswith("sync") else 0
            for i in range(rate * seconds):
                tasks.append(asyncio.create_task(fn(offset + i)))
                await asyncio.sleep(1 / rate)
            res = await asyncio.gather(*tasks)
            lat = [r[0] for r in res]
            errors = [r[1] for r in res if r[1] >= 400]
            print(f"{name:15s} {rate} req/s for {seconds}s n={len(res)} errors={len(errors)} "
                  f"p50={statistics.median(lat):.0f}ms p95={pct(lat, 95):.0f}ms p99={pct(lat, 99):.0f}ms")
        return failures


rate, seconds = 20, 15


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="diala_load")
    ap.add_argument("--workers", default="4")
    ap.add_argument("--concurrency", type=int, default=200)
    ap.add_argument("--port", default="8765")
    ap.add_argument("--rate", type=int, default=20, help="sustained requests per second")
    ap.add_argument("--seconds", type=int, default=15)
    args = ap.parse_args()
    global rate, seconds
    rate, seconds = args.rate, args.seconds
    env = env_for(args.db)
    subprocess.run(["psql", "-h", env["DB_HOST"], "-U", env["DB_USER"], "-qc", f"drop database if exists {args.db}",
                    "-c", f"create database {args.db}"], check=True)
    os.environ.update(env)
    from app.cli.migrate import run as migrate
    migrate(["upgrade", "head"])
    users = asyncio.run(seed(20, 20))
    proc = subprocess.Popen([sys.executable, "-m", "gunicorn", "-c", "gunicorn.conf.py", "app.main:app"],
                            cwd=ROOT, env={**env, "GUNICORN_WORKERS": args.workers, "PORT": args.port,
                                           "RATE_LIMIT_ENABLED": "true"},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        import httpx
        for _ in range(100):
            try:
                if httpx.get(f"http://127.0.0.1:{args.port}/healthz").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        fails = asyncio.run(blast(f"http://127.0.0.1:{args.port}", users, args.concurrency))
    finally:
        proc.terminate()
        proc.wait(10)
    print("RESULT:", "PASS" if fails == 0 else "FAIL")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
