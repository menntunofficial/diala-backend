"""Checkpoint 13: reports & in-app inbox."""
from __future__ import annotations

import asyncio
import io
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import text

from app.database import raw_session
from app.services.reports import REPORTS, generate_for_tenant, render_pdf
from app.utils.time import local_today
from tests.conftest import app_ready, login
from tests.test_cp7_ingestion import _set_sim, entry

UTC = timezone.utc


async def _activity(client, org):
    await _set_sim(org)
    s = await app_ready(client, org["t1"])
    t0 = datetime.now(UTC) - timedelta(hours=1)
    await client.post("/api/v1/app/calls/sync", headers=s["headers"], json={"calls": [
        entry(1, "9876500001", "outgoing", t0, 120), entry(2, "9876500002", "missed", t0, 0)]})
    return s


async def test_all_reports_generate_once(client, org):
    await _activity(client, org)
    d = local_today("Asia/Kolkata")
    for rtype in REPORTS:
        first = await generate_for_tenant(org["tenant_id"], rtype, d)
        again = await generate_for_tenant(org["tenant_id"], rtype, d)
        assert first >= 1, rtype
        assert again == 0, rtype
    async with raw_session() as db:
        rows = (await db.execute(text("select report_type, channel, count(*) from report_runs "
                                      "group by report_type, channel"))).all()
        pdfs = (await db.execute(text("select count(*) from report_runs where pdf_s3_key is not null"))).scalar()
        voice = (await db.execute(text("select payload->>'voice' from report_runs "
                                       "where report_type='morning_brief_manager' limit 1"))).scalar()
    got = {(r[0], r[1]): r[2] for r in rows}
    assert got[("morning_plan", "app")] == 3 and got[("evening_summary", "app")] == 3
    assert got[("morning_brief_manager", "dashboard_inbox")] == 2
    assert got[("evening_report_owner", "pdf")] == 1 and got[("weekly_summary", "pdf")] == 1
    assert pdfs == 2 and "Diala noticed" in voice


async def test_running_morning_job_twice_concurrently_sends_once(client, org):
    d = local_today("Asia/Kolkata")
    a, b = await asyncio.gather(generate_for_tenant(org["tenant_id"], "morning_brief_owner", d),
                                generate_for_tenant(org["tenant_id"], "morning_brief_owner", d))
    assert a + b == 1
    from app.workers.crons import run_tenant_job
    await run_tenant_job(org["tenant_id"], "morning_brief_manager", d.isoformat())
    await run_tenant_job(org["tenant_id"], "morning_brief_manager", d.isoformat())
    async with raw_session() as db:
        n = (await db.execute(text("select count(*) from report_runs where report_type='morning_brief_manager'"))).scalar()
        inbox = (await db.execute(text("select count(*) from inbox_items where type='report'"))).scalar()
    assert n == 2 and inbox == 3


async def test_leave_and_holiday_skipping(client, org):
    adm = await login(client, org["owner"])
    d = local_today("Asia/Kolkata")
    await client.post(f"/api/v1/org/users/{org['t1']['id']}/leave", headers=adm["headers"],
                      json={"date": d.isoformat()})
    assert await generate_for_tenant(org["tenant_id"], "morning_plan", d) == 2
    d2 = d + timedelta(days=1)
    await client.post("/api/v1/org/holidays", headers=adm["headers"], json={"date": d2.isoformat(), "name": "Fest"})
    assert await generate_for_tenant(org["tenant_id"], "morning_plan", d2) == 0


async def test_hindi_pdf_renders_devanagari():
    report = {"title": "Diala's Evening Report", "date": "2026-12-17", "recipient": "आशा", "intro": None,
              "voice": "आज टीम ने 120 कॉल किए। Diala noticed 3 missed callbacks.",
              "sections": [{"title": "प्रति टेलीकॉलर", "kind": "table", "columns": ["नाम", "कॉल"],
                            "rows": [["रवि", 40], ["सीता", 35]]}], "link": "x"}
    pdf = render_pdf(report, "Acme रियल्टी")
    assert pdf[:4] == b"%PDF" and len(pdf) > 3000
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(pdf))
    fonts = set()
    for page in reader.pages:
        for f in (page.get("/Resources", {}).get("/Font", {}) or {}).values():
            fonts.add(str(f.get_object().get("/BaseFont")))
    assert any("Devanagari" in f for f in fonts), fonts
    txt = "".join(pg.extract_text() for pg in reader.pages)
    assert "Diala noticed 3 missed callbacks" in txt


async def test_preferences_inbox_and_endpoints(client, org):
    adm = await login(client, org["owner"])
    r = await client.put("/api/v1/org/reports/preferences", headers=adm["headers"],
                         json={"report_type": "morning_brief_owner", "channels": ["dashboard_inbox", "pdf"]})
    assert r.status_code == 200
    d = local_today("Asia/Kolkata")
    assert await generate_for_tenant(org["tenant_id"], "morning_brief_owner", d) == 2
    lst = (await client.get("/api/v1/org/reports", headers=adm["headers"])).json()
    assert lst["total"] == 2
    rid = lst["items"][0]["id"]
    assert (await client.get(f"/api/v1/org/reports/{rid}", headers=adm["headers"])).json()["payload"]["sections"]
    h = await client.get(f"/api/v1/org/reports/{rid}/html", headers=adm["headers"])
    assert h.status_code == 200 and "<html>" in h.text
    p = (await client.get(f"/api/v1/org/reports/{rid}/pdf", headers=adm["headers"])).json()
    assert "X-Amz-Signature" in p["url"]
    pv = (await client.get("/api/v1/org/reports/preview?report_type=weekly_summary", headers=adm["headers"])).json()
    assert pv["title"] == "Diala's Weekly Summary"
    inbox = (await client.get("/api/v1/org/inbox", headers=adm["headers"])).json()
    assert inbox["unread"] >= 1
    await client.post("/api/v1/org/inbox/read", headers=adm["headers"], json={})
    assert (await client.get("/api/v1/org/inbox", headers=adm["headers"])).json()["unread"] == 0


async def test_app_screens_my_day_and_today(client, org):
    s = await _activity(client, org)
    d = local_today("Asia/Kolkata")
    await generate_for_tenant(org["tenant_id"], "morning_plan", d)
    md = (await client.get("/api/v1/app/my-day", headers=s["headers"])).json()
    assert md["morning_plan"]["voice"].startswith("Good morning") and md["morning_plan"]["intro"]
    kinds = [t["kind"] for t in md["todo"]]
    assert "missed_call" in kinds
    t = (await client.get("/api/v1/app/me/today", headers=s["headers"])).json()
    assert t["type"] == "evening_summary"
    adm = await login(client, org["owner"])
    await client.post("/api/v1/org/notes", headers=adm["headers"], json={
        "lead_id": md["todo"][0]["lead"]["id"] if md["todo"][0].get("lead") else None,
        "call_id": md["todo"][0].get("call_id"), "body": "@Ravi please call back", "mentions": [str(org["t1"]["id"])]})
    ib = (await client.get("/api/v1/app/inbox", headers=s["headers"])).json()
    assert any(i["type"] == "note_mention" for i in ib["items"])
