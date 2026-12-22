"""Checkpoint 6: leads, duplicates/merge, import, bulk assign, archive, search, timeline, lead capture."""
from __future__ import annotations

import csv
import io
import random

from sqlalchemy import func, select, text

from app.database import raw_session
from tests.conftest import login


async def test_create_merge_never_duplicates(client, org):
    adm = await login(client, org["owner"])
    r = await client.post("/api/v1/org/leads", headers=adm["headers"], json={
        "name": "Rahul", "phone": "98765 43210", "source": "99acres", "owner_id": str(org["t1"]["id"])})
    assert r.status_code == 201 and r.json()["phone"] == "+919876543210" and r.json()["merged_into_existing"] is False
    lid = r.json()["id"]
    r = await client.post("/api/v1/org/leads", headers=adm["headers"], json={
        "name": "Rahul S", "phone": "+91-9876543210", "source": "MagicBricks", "campaign": "Diwali", "bhk": "2"})
    assert r.json()["id"] == lid and r.json()["merged_into_existing"] is True
    d = (await client.get(f"/api/v1/org/leads/{lid}", headers=adm["headers"])).json()
    assert d["name"] == "Rahul" and d["bhk"] == "2"
    assert [h["source"] for h in d["source_history"]] == ["99acres", "MagicBricks"]
    async with raw_session() as db:
        n = (await db.execute(text("select count(*) from leads"))).scalar()
        inbox = (await db.execute(text("select count(*) from inbox_items where type='duplicate_lead' and user_id=:u"),
                                  {"u": org["t1"]["id"]})).scalar()
    assert n == 1 and inbox == 1


async def test_status_validation_and_events(client, org):
    adm = await login(client, org["owner"])
    lid = (await client.post("/api/v1/org/leads", headers=adm["headers"],
                             json={"name": "A", "phone": "9876500001"})).json()["id"]
    r = await client.patch(f"/api/v1/org/leads/{lid}", headers=adm["headers"], json={"status": "Lost"})
    assert r.json()["error"]["code"] == "lost_reason_required"
    r = await client.patch(f"/api/v1/org/leads/{lid}", headers=adm["headers"], json={"status": "Lost",
                                                                                   "lost_reason": "Budget"})
    assert r.status_code == 200 and r.json()["colour"] == "grey"
    r = await client.patch(f"/api/v1/org/leads/{lid}", headers=adm["headers"], json={"status": "Nonsense"})
    assert r.status_code == 400
    tl = (await client.get(f"/api/v1/org/customers/{lid}/timeline", headers=adm["headers"])).json()
    types = [i["type"] for i in tl["items"]]
    assert "status_change" in types and "created" in types


def _messy_csv(n=1000, seed=7):
    random.seed(seed)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Customer Name", "Mobile Number", "Email ID", "Lead Source", "Campaign", "Budget", "BHK", "Area"])
    expected = {"valid_unique": set(), "invalid": 0, "dups": 0}
    used = []
    for i in range(n):
        r = random.random()
        if r < 0.05:
            phone = random.choice(["12345", "abcd", "", "000", "+1 202"])
            expected["invalid"] += 1
        elif r < 0.12 and used:
            phone = random.choice(used)
            fmt = random.choice(["{}", "0{}", "+91 {}", "91{}", "{}.0"])
            phone = fmt.format(phone)
            expected["dups"] += 1
        else:
            num = f"9{random.randint(100000000, 999999999)}"
            while num in expected["valid_unique"]:
                num = f"9{random.randint(100000000, 999999999)}"
            used.append(num)
            expected["valid_unique"].add(num)
            phone = random.choice(["{}", "+91-{}", "0{}", "{} "]).format(num)
        w.writerow([f"Lead {i}", phone, random.choice(["a@b.in", "bad-email", ""]), "Facebook", "C1",
                    random.choice(["65 lakh", ""]), "2", "Wakad"])
    return buf.getvalue().encode(), expected


async def test_import_messy_1000_rows(client, org):
    adm = await login(client, org["owner"])
    # one lead already exists -> merged, not duplicated
    data, exp = _messy_csv()
    first_valid = sorted(exp["valid_unique"])[0]
    await client.post("/api/v1/org/leads", headers=adm["headers"], json={"name": "Existing", "phone": first_valid})
    r = await client.post("/api/v1/org/leads/import", headers=adm["headers"],
                          files={"file": ("leads.csv", data, "text/csv")},
                          data={"assignment_rule": "round_robin", "default_source": "Facebook"})
    assert r.status_code == 202, r.text
    job = (await client.get(f"/api/v1/org/leads/imports/{r.json()['id']}", headers=adm["headers"])).json()
    c = job["row_counts"]
    assert job["status"] == "done"
    assert c["total"] == 1000
    assert c["invalid"] == exp["invalid"]
    assert c["duplicates_in_file"] == exp["dups"]
    assert c["created"] == len(exp["valid_unique"]) - 1 and c["merged_existing"] == 1
    assert c["created"] + c["merged_existing"] + c["invalid"] + c["duplicates_in_file"] == 1000
    assert job["errors_file"]["url"]
    assert any("invalid phone" in e["error"] for e in job["errors"])
    async with raw_session() as db:
        n = (await db.execute(text("select count(*) from leads"))).scalar()
        owners = dict((await db.execute(text("select owner_id, count(*) from leads where owner_id is not null "
                                             "group by owner_id"))).all())
    assert n == len(exp["valid_unique"])
    # round robin across the 3 telecallers, balanced within 1
    counts = sorted(owners.values())
    assert len(owners) == 3 and counts[-1] - counts[0] <= 2
    # re-running the job does nothing
    from app.services.lead_import import run_import
    import uuid
    assert (await run_import(org["tenant_id"], uuid.UUID(r.json()["id"])))["skipped"]


async def test_import_rejects_bad_files(client, org):
    adm = await login(client, org["owner"])
    r = await client.post("/api/v1/org/leads/import", headers=adm["headers"],
                          files={"file": ("x.pdf", b"%PDF-1.4", "application/pdf")})
    assert r.status_code == 415
    r = await client.post("/api/v1/org/leads/import", headers=adm["headers"],
                          files={"file": ("x.xlsx", b"not a zip", "application/octet-stream")})
    assert r.status_code == 415
    r = await client.post("/api/v1/org/leads/import", headers=adm["headers"],
                          files={"file": ("big.csv", b"a" * (10 * 1024 * 1024 + 10), "text/csv")})
    assert r.status_code == 413


async def test_xlsx_import(client, org):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Name", "Phone", "Project"])
    ws.append(["X1", 9876511111, "Skyline"])
    ws.append(["X2", "9876522222", ""])
    buf = io.BytesIO()
    wb.save(buf)
    adm = await login(client, org["owner"])
    r = await client.post("/api/v1/org/leads/import", headers=adm["headers"],
                          files={"file": ("l.xlsx", buf.getvalue(), "application/octet-stream")},
                          data={"assignment_rule": "fixed_user", "assign_user_id": str(org["t2"]["id"])})
    job = (await client.get(f"/api/v1/org/leads/imports/{r.json()['id']}", headers=adm["headers"])).json()
    assert job["row_counts"]["created"] == 2


async def test_scope_bulk_assign_archive_search(client, org):
    adm = await login(client, org["owner"])
    mgr = await login(client, org["manager"])
    ids = []
    for i, owner in enumerate([org["t1"], org["t2"], org["t3"]]):
        r = await client.post("/api/v1/org/leads", headers=adm["headers"],
                              json={"name": f"Cust {i}", "phone": f"98111000{i:02d}", "owner_id": str(owner["id"])})
        ids.append(r.json()["id"])
    mine = (await client.get("/api/v1/org/leads", headers=mgr["headers"])).json()
    assert {x["name"] for x in mine["items"]} == {"Cust 0", "Cust 1"}
    assert (await client.get(f"/api/v1/org/leads/{ids[2]}", headers=mgr["headers"])).status_code == 404
    r = await client.post("/api/v1/org/leads/bulk-assign", headers=mgr["headers"],
                          json={"lead_ids": ids[:2], "user_id": str(org["t3"]["id"])})
    assert r.status_code == 403
    r = await client.post("/api/v1/org/leads/bulk-assign", headers=mgr["headers"],
                          json={"lead_ids": ids[:2], "user_id": str(org["t2"]["id"])})
    assert r.json()["moved"] == 1
    r = await client.post("/api/v1/org/leads/archive", headers=adm["headers"], json={"lead_ids": [ids[0]]})
    assert r.json()["updated"] == 1
    lst = (await client.get("/api/v1/org/leads", headers=adm["headers"])).json()
    assert ids[0] not in [x["id"] for x in lst["items"]]
    s = (await client.get("/api/v1/org/search?q=8111000", headers=adm["headers"])).json()
    assert len(s["items"]) == 3
    s = (await client.get("/api/v1/org/search?q=Cust 2", headers=mgr["headers"])).json()
    assert s["items"] == []
    tc = await login(client, org["t1"])
    assert (await client.get("/api/v1/org/leads", headers=tc["headers"])).status_code == 403


async def test_lead_capture_webhook(client, org):
    adm = await login(client, org["owner"])
    k = (await client.post("/api/v1/org/settings/lead-capture-keys", headers=adm["headers"],
                           json={"name": "Website", "source": "Website", "assignment_rule": "fixed_user",
                                 "assign_user_id": str(org["t2"]["id"])})).json()
    key = k["api_key"]
    payload = {"event_id": "web-1", "name": "Priya", "phone": "+91 98200 12345", "budget": "60-75 lakh",
               "bhk": "2", "message": "call after 6"}
    r = await client.post(f"/api/v1/webhooks/leads/{key}", json=payload)
    assert r.status_code == 201 and r.json()["created"] is True
    r2 = await client.post(f"/api/v1/webhooks/leads/{key}", json=payload)
    assert r2.status_code == 200 and r2.json()["duplicate_event"] is True and r2.json()["lead_id"] == r.json()["lead_id"]
    lead = (await client.get(f"/api/v1/org/leads/{r.json()['lead_id']}", headers=adm["headers"])).json()
    assert lead["owner_id"] == str(org["t2"]["id"]) and lead["budget_min"] == 6000000 and lead["budget_max"] == 7500000
    assert lead["created_via"] == "portal" and lead["source"] == "Website"
    assert (await client.post("/api/v1/webhooks/leads/dlc_wrong", json=payload)).status_code == 401
    rot = (await client.post(f"/api/v1/org/settings/lead-capture-keys/{k['id']}/rotate",
                             headers=adm["headers"])).json()
    assert (await client.post(f"/api/v1/webhooks/leads/{key}", json={**payload, "event_id": "x2"})).status_code == 401
    assert (await client.post(f"/api/v1/webhooks/leads/{rot['api_key']}",
                              json={**payload, "event_id": "x2"})).status_code == 201


def test_parse_inr():
    from decimal import Decimal
    from app.routes.webhooks import parse_inr
    assert parse_inr("1.2 Cr") == (None, Decimal("12000000"))
    assert parse_inr("75 lakh") == (None, Decimal("7500000"))
    assert parse_inr("₹ 6,500,000") == (None, Decimal("6500000"))
    assert parse_inr("60 to 70 lac") == (Decimal("6000000"), Decimal("7000000"))
