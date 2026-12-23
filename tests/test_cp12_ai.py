"""Checkpoint 12: Diala AI pipeline with a mocked Gemini client (the real API
is never called in tests)."""
from __future__ import annotations

import json
import subprocess
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text, update

from app.bootstrap import s3_storage
from app.config import reset_settings_cache
from app.database import admin_session, raw_session, tenant_session
from app.enums import AIStatus, Channel, Direction, RecordingStatus
from app.integrations import gemini_client
from app.integrations.gemini_client import GeminiResult
from app.models_calls import Call
from app.models_leads import Lead
from app.models_tenancy import Device, Tenant
from tests.conftest import login, make_tenant, make_user

UTC = timezone.utc


_SOON = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0).isoformat()


def analysis(**over):
    base = {"transcript": [{"speaker": "Telecaller", "start_seconds": 0, "text": "Namaste, Skyline Towers se bol raha hoon"},
                           {"speaker": "Customer", "start_seconds": 4, "text": "Haan, 2BHK chahiye 75 lakh tak"}],
            "summary": "Customer wants 2BHK under 75 lakh in Wakad. Site visit Saturday.",
            "customer_intent": "Buy 2BHK for self use", "sentiment": "positive", "temperature_suggested": "hot",
            "objections": ["Price is high", "Location far"], "next_step": "Site visit Saturday 11am",
            "suggested_result_tag": "Connected", "suggested_followup_at": _SOON,
            "script_checklist": {"project_mentioned": True, "price_discussed": True, "site_visit_asked": True,
                                 "next_step_agreed": True},
            "script_score": 86, "hot_lead": False, "recording_consent_line_said": True,
            "budget_mentioned": "75 lakh", "bhk_mentioned": "2", "location_mentioned": "Wakad",
            "site_visit_requested_at": _SOON, "confidence": 0.92, "low_confidence": False,
            "unclear_segments": []}
    base.update(over)
    return json.dumps(base)


@pytest.fixture
def ai_on(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    reset_settings_cache()
    yield
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    reset_settings_cache()


class FakeGemini:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def __call__(self, cfg, *, instruction, prompt, schema, audio_path=None, audio_mime="audio/flac"):
        self.calls.append({"model": cfg["model"], "instruction": instruction, "prompt": prompt,
                           "audio": audio_path, "mime": audio_mime, "schema": schema.__name__})
        txt = self.replies.pop(0) if self.replies else analysis()
        return GeminiResult(text=txt, model=cfg["model"], tokens_in=1200, audio_tokens=1000, tokens_out=400,
                            thinking_tokens=0, latency_ms=900,
                            cost_usd=gemini_client.price(cfg, 1200, 1000, 400, 0))


def _audio(seconds=60, channels=1) -> bytes:
    out = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                          f"sine=frequency=440:duration={seconds}", "-ac", str(channels), "-f", "mp4", "-c:a", "aac",
                          "-movflags", "frag_keyframe+empty_moov", "pipe:1"], capture_output=True, check=True)
    return out.stdout


async def _call(tid, uid, duration=90, plan_lead_phone="+919876500001", channels=1, started_at=None):
    key = f"t/{tid}/rec/2026/12/17/{uid}/{uuid.uuid4()}.m4a"
    await s3_storage.put_bytes("recordings", key, _audio(5, channels), "audio/mp4")
    async with admin_session() as db:
        dev = Device(id=uuid.uuid4(), tenant_id=tid, user_id=uid, device_id=uuid.uuid4().hex, status="revoked")
        lead = Lead(id=uuid.uuid4(), tenant_id=tid, phone=plan_lead_phone, name="Rahul Sharma", owner_id=uid,
                    status="Contacted", created_via="outgoing_call")
        db.add_all([dev, lead])
        await db.flush()
        c = Call(id=uuid.uuid4(), tenant_id=tid, channel=Channel.sim, user_id=uid, device_id=dev.id,
                 device_call_id=uuid.uuid4().hex, customer_phone=plan_lead_phone, direction=Direction.outgoing,
                 started_at=started_at or datetime.now(UTC) - timedelta(minutes=30), duration_seconds=duration,
                 recording_status=RecordingStatus.uploaded, recording_s3_key=key, recording_seconds=duration,
                 recording_uploaded_at=datetime.now(UTC), ai_status=AIStatus.queued, lead_id=lead.id)
        db.add(c)
    return c.id, lead.id


async def test_analyse_call_success_fields_cost_and_prefill(client, org, ai_on, monkeypatch):
    fake = FakeGemini([analysis(hot_lead=True), analysis(hot_lead=True, summary="deeper")])
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    cid, lid = await _call(org["tenant_id"], org["t1"]["id"])
    from app.services.ai_pipeline import analyse_call
    out = await analyse_call(org["tenant_id"], cid)
    assert out["done"] and out["deep_queued"] is False  # hot leads are not re-run with the deep model
    assert [c["model"] for c in fake.calls] == ["gemini-3.1-flash-lite"]
    first = fake.calls[0]
    assert "Rahul" not in first["prompt"] + first["instruction"] and "9876500001" not in first["prompt"]
    assert "Hinglish" in first["instruction"] and first["mime"] == "audio/flac" and first["schema"] == "CallAnalysis"
    async with raw_session() as db:
        c = (await db.execute(text("select ai_status, sentiment, script_score, hot_lead, transcript_status, "
                                   "consent_line_said, ai_suggestion from calls where id=:i"), {"i": cid})).one()
        costs = (await db.execute(text("select purpose, tokens_in, tokens_out, cost_inr from call_ai_results "
                                       "order by created_at"), {})).all()
        hot = (await db.execute(text("select hot_flag, budget_max from leads where id=:l"), {"l": lid})).one()
    assert c[0] == "done" and c[1] == "positive" and c[2] == 86 and c[3] is True and c[4] == "available" and c[5]
    assert c[6]["field_suggestions"]["budget_max"] == 7500000 and c[6]["status"] == "Site visit scheduled"
    assert [x[0] for x in costs] == ["call_analysis"] and float(costs[0][3]) > 0
    # cost = (200 text * 0.25 + 1000 audio * 0.50 + 400 out * 1.50) / 1e6 USD * 88 (migration 0002 prices)
    assert abs(float(costs[0][3]) - round((200 * .25 + 1000 * .50 + 400 * 1.50) / 1e6 * 88, 4)) < 1e-6
    assert hot[0] is True and hot[1] is None  # suggestions are never written to the lead automatically
    # idempotent re-run does not call Gemini again
    assert (await analyse_call(org["tenant_id"], cid))["skipped"] == "already_done"
    assert len(fake.calls) == 1


async def test_invalid_json_retry_then_fail(client, org, ai_on, monkeypatch):
    fake = FakeGemini(["{not json", analysis()])
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    cid, _ = await _call(org["tenant_id"], org["t1"]["id"])
    from app.services.ai_pipeline import analyse_call
    assert (await analyse_call(org["tenant_id"], cid))["done"]
    assert len(fake.calls) == 2
    fake2 = FakeGemini(["oops", json.dumps({"summary": "missing fields"})])
    monkeypatch.setattr(gemini_client, "generate_json", fake2)
    cid2, _ = await _call(org["tenant_id"], org["t1"]["id"], plan_lead_phone="+919876500002")
    out = await analyse_call(org["tenant_id"], cid2)
    assert "failed" in out and len(fake2.calls) == 2
    async with raw_session() as db:
        st = (await db.execute(text("select ai_status, ai_error from calls where id=:i"), {"i": cid2})).one()
    assert st[0] == "failed" and "invalid JSON" in st[1]


async def test_only_low_confidence_reruns_deep(client, org, ai_on, monkeypatch):
    fake = FakeGemini([analysis(confidence=0.5, low_confidence=True), analysis()])
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    cid, _ = await _call(org["tenant_id"], org["t1"]["id"])
    from app.services.ai_pipeline import analyse_call
    await analyse_call(org["tenant_id"], cid)
    assert len(fake.calls) == 2
    fake = FakeGemini([analysis(), analysis()])
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    cid, _ = await _call(org["tenant_id"], org["t1"]["id"], duration=330, plan_lead_phone="+919876500009")
    await analyse_call(org["tenant_id"], cid)
    assert len(fake.calls) == 1  # a long, confident call is not re-run


async def test_fair_use_cap_and_plan_gate(client, org, ai_on):
    from app.services import ai_gate
    async with admin_session() as db:
        await db.execute(update(Tenant).where(Tenant.id == org["tenant_id"]).values(ai_minutes_cap=2))
    cid1, _ = await _call(org["tenant_id"], org["t1"]["id"], duration=90)
    cid2, _ = await _call(org["tenant_id"], org["t1"]["id"], duration=90, plan_lead_phone="+919876500003")
    # cap 2 minutes: first 1.5-min call fits, second does not
    async with admin_session() as db:
        await db.execute(update(Call).values(ai_status="not_eligible"))
    async with tenant_session(org["tenant_id"]) as db:
        t = await db.get(Tenant, org["tenant_id"])
        c1, c2 = await db.get(Call, cid1), await db.get(Call, cid2)
        assert await ai_gate.decide(db, t, c1) == AIStatus.queued
        await db.flush()
        assert await ai_gate.decide(db, t, c2) == AIStatus.skipped_cap
        await db.flush()
        c3 = await db.get(Call, cid2)
        assert await ai_gate.decide(db, t, c3) == AIStatus.skipped_cap
    async with raw_session() as db:
        n = (await db.execute(text("select count(*) from alerts where type='ai_cap_reached'"))).scalar()
        inbox = (await db.execute(text("select count(*) from inbox_items where type='ai_cap_reached'"))).scalar()
    assert n == 1 and inbox == 1  # one-time alert to the client admin
    # Basic plan: AI blocked
    async with admin_session() as db:
        await db.execute(update(Tenant).where(Tenant.id == org["tenant_id"]).values(plan="basic"))
    async with tenant_session(org["tenant_id"]) as db:
        t = await db.get(Tenant, org["tenant_id"])
        c = await db.get(Call, cid1)
        assert await ai_gate.decide(db, t, c) == AIStatus.skipped_plan
    adm = await login(client, org["owner"])
    r = await client.post(f"/api/v1/org/calls/{cid1}/transcript", headers=adm["headers"])
    assert r.status_code == 402 and r.json()["error"]["code"] == "plan_required"


async def test_no_key_marks_skipped(client, org):
    from app.services import ai_gate
    cid, _ = await _call(org["tenant_id"], org["t1"]["id"])
    async with tenant_session(org["tenant_id"]) as db:
        t = await db.get(Tenant, org["tenant_id"])
        assert await ai_gate.decide(db, t, await db.get(Call, cid)) == AIStatus.skipped_no_key


async def test_transcript_on_demand_and_prefill_poll(client, org, ai_on, monkeypatch):
    fake = FakeGemini([analysis(), analysis(summary="Deep summary")])
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    from tests.conftest import app_ready
    s = await app_ready(client, org["t1"])
    cid, _ = await _call(org["tenant_id"], org["t1"]["id"])
    r = await client.get(f"/api/v1/app/calls/{cid}/ai-suggestion", headers=s["headers"])
    assert r.status_code == 202
    from app.services.ai_pipeline import analyse_call
    await analyse_call(org["tenant_id"], cid)
    r = await client.get(f"/api/v1/app/calls/{cid}/ai-suggestion", headers=s["headers"])
    assert r.status_code == 200 and r.json()["suggestion"]["generated_by"] == "Diala AI"
    assert "gemini" not in r.text.lower()
    adm = await login(client, org["owner"])
    r = await client.get(f"/api/v1/org/calls/{cid}/transcript", headers=adm["headers"])
    assert r.status_code == 200 and r.json()["turns"][0]["speaker"] == "Telecaller" and "gemini" not in r.text.lower()
    r = await client.post(f"/api/v1/org/calls/{cid}/transcript", headers=adm["headers"])
    assert r.status_code == 202
    r = await client.get(f"/api/v1/org/calls/{cid}/transcript", headers=adm["headers"])
    assert r.json()["deep"] is True
    async with raw_session() as db:
        n = (await db.execute(text("select count(*) from audit_log where action='transcript_viewed'"))).scalar()
    assert n == 2
    # after-call sheet returns the pre-fill
    r = await client.post(f"/api/v1/app/calls/{cid}/outcome", headers=s["headers"],
                          json={"status": "Interested", "fields": {"bhk": "2"}})
    assert r.status_code == 200 and r.json()["ai_suggestion"]["temperature"] == "hot"


async def test_stereo_layout_hint(client, org, ai_on, monkeypatch):
    fake = FakeGemini([analysis()])
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    cid, _ = await _call(org["tenant_id"], org["t1"]["id"], channels=2, duration=60)
    from app.services.ai_pipeline import analyse_call
    await analyse_call(org["tenant_id"], cid)
    assert "stereo" in fake.calls[0]["instruction"] and '"channel_layout": "stereo"' in fake.calls[0]["prompt"]


async def test_listen_list_coaching_and_insights(client, org, ai_on, monkeypatch):
    fake = FakeGemini([analysis(sentiment="negative", script_score=40), analysis(), analysis(script_score=70),
                       analysis(), json.dumps({"what_worked": ["Clear pricing"], "where_customers_dropped": ["Visit"],
                                               "top_objections": [{"objection": "price", "suggested_handling": "x"}],
                                               "one_thing_to_try": "Ask for visit"})])
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    from app.services.ai_pipeline import analyse_call
    # Today's listen list covers yesterday up to noon today: keep the calls inside that window whatever
    # time of day the test runs.
    eleven = datetime.now(ZoneInfo("Asia/Kolkata")).replace(hour=11, minute=0, second=0, microsecond=0)
    called_at = min(datetime.now(UTC) - timedelta(minutes=30), eleven.astimezone(UTC))
    for i in range(3):
        cid, _ = await _call(org["tenant_id"], org["t1"]["id"], duration=60 + i * 30,
                             plan_lead_phone=f"+91987650010{i}", started_at=called_at)
        await analyse_call(org["tenant_id"], cid)
    from app.services.coaching import build_listen_lists, weekly_coaching
    from app.utils.time import local_today
    today = local_today("Asia/Kolkata")
    assert await build_listen_lists(org["tenant_id"], today) >= 1
    assert await build_listen_lists(org["tenant_id"], today) == 0  # once per day
    n = await weekly_coaching(org["tenant_id"], today + timedelta(days=1))
    assert n == 1
    mgr = await login(client, org["manager"])
    r = await client.get("/api/v1/org/dashboard/ai-insights", headers=mgr["headers"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["listen_list"]) == 3 and body["listen_list"][0]["why"]
    assert {"objection": "price is high", "count": 3} in body["top_objections"]
    assert body["script_score_trend"] and body["coaching_cards"][0]["source"] == "Diala AI"


async def test_ai_eval_cli(tmp_path, ai_on, monkeypatch):
    from app.cli import ai_eval
    (tmp_path / "a.m4a").write_bytes(_audio(3))
    (tmp_path / "b.m4a").write_bytes(_audio(4))
    fake = FakeGemini([analysis(), analysis(), analysis(), "bad"])

    async def names():
        return {"gemini-3.1-flash-lite", "gemini-3.6-flash"}
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    monkeypatch.setattr(gemini_client, "list_model_names", names)
    import argparse
    out = tmp_path / "eval.csv"
    rc = await ai_eval.run(argparse.Namespace(dir=str(tmp_path), configs="call_analysis,call_analysis_deep",
                                             configs_extra="", language="hinglish", direction="outgoing",
                                             projects="", out=str(out), with_transcript=False))
    assert rc == 0
    import csv as _csv
    rows = list(_csv.DictReader(open(out, encoding="utf-8")))
    assert len(rows) == 4 and sum(1 for r in rows if r["error"]) == 1
    assert rows[0]["cost_inr"] and rows[0]["latency_ms"] == "900"
