"""Diala AI must never invent a conversation: silent recordings skip Gemini, and when the
model says no conversation was heard nothing about the customer is kept."""
from __future__ import annotations

import subprocess
import uuid

from sqlalchemy import text, update

from app.bootstrap import s3_storage
from app.database import admin_session, raw_session
from app.integrations import gemini_client
from app.models_calls import Call
from tests.test_cp12_ai import FakeGemini, _call, ai_on, analysis  # noqa: F401  (fixture re-export)


def _silence(seconds=40) -> bytes:
    return subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                           f"anullsrc=r=16000:cl=mono", "-t", str(seconds), "-f", "mp4", "-c:a", "aac",
                           "-movflags", "frag_keyframe+empty_moov", "pipe:1"], capture_output=True, check=True).stdout


async def test_silent_recording_skips_gemini(client, org, ai_on, monkeypatch):
    fake = FakeGemini([analysis(hot_lead=True)])
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    cid, lid = await _call(org["tenant_id"], org["t1"]["id"])
    key = f"t/{org['tenant_id']}/rec/silent/{uuid.uuid4()}.m4a"
    await s3_storage.put_bytes("recordings", key, _silence(), "audio/mp4")
    async with admin_session() as db:
        await db.execute(update(Call).where(Call.id == cid).values(recording_s3_key=key))
    from app.services.ai_pipeline import analyse_call
    out = await analyse_call(org["tenant_id"], cid)
    assert out["done"] and out["deep_queued"] is False
    assert fake.calls == []  # no model call, no cost
    async with raw_session() as db:
        c = (await db.execute(text("select ai_status, hot_lead, script_score, summary, ai_suggestion, "
                                   "temperature_suggested from calls where id=:i"), {"i": cid})).one()
        cost = (await db.execute(text("select model, cost_inr, transcript from call_ai_results where call_id=:i"),
                                 {"i": cid})).one()
        hot = (await db.execute(text("select hot_flag from leads where id=:l"), {"l": lid})).scalar()
    assert c[0] == "done" and c[1] is False and c[2] == 0 and c[5] is None
    assert c[3]["conversation_present"] is False and "sunai nahi" in c[3]["summary"]
    assert c[4]["suggested_result_tag"] == "Not answered" and c[4]["temperature"] is None
    assert cost[0] == "silence-check" and float(cost[1]) == 0 and cost[2] == []
    assert hot is False


async def test_model_reports_no_conversation_details_are_dropped(client, org, ai_on, monkeypatch):
    # the model says nobody talked but still filled customer details in: none of it may be kept
    fake = FakeGemini([analysis(conversation_present=False, hot_lead=True, summary="Phone ringing, nobody picked up.",
                                suggested_result_tag="Connected", confidence=0.4, low_confidence=True)])
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    cid, lid = await _call(org["tenant_id"], org["t1"]["id"])
    from app.services.ai_pipeline import analyse_call
    out = await analyse_call(org["tenant_id"], cid)
    assert out["done"] and out["deep_queued"] is False  # no deep re-run for an empty call
    assert "conversation_present" in fake.calls[0]["instruction"]
    assert "never take a project name" in fake.calls[0]["instruction"]
    async with raw_session() as db:
        c = (await db.execute(text("select hot_lead, script_score, ai_suggestion, summary from calls where id=:i"),
                              {"i": cid})).one()
        tr = (await db.execute(text("select transcript from call_ai_results where call_id=:i"), {"i": cid})).scalar()
        hot = (await db.execute(text("select hot_flag from leads where id=:l"), {"l": lid})).scalar()
    assert c[0] is False and c[1] == 0 and tr == [] and hot is False
    assert c[2]["field_suggestions"] == {} and c[2]["suggested_result_tag"] == "Not answered"
    assert c[2]["status"] is None and c[3]["summary"] == "Phone ringing, nobody picked up."


async def test_real_conversation_unchanged(client, org, ai_on, monkeypatch):
    fake = FakeGemini([analysis(hot_lead=True)])
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    cid, _ = await _call(org["tenant_id"], org["t1"]["id"])
    from app.services.ai_pipeline import analyse_call
    assert (await analyse_call(org["tenant_id"], cid))["done"]
    async with raw_session() as db:
        c = (await db.execute(text("select hot_lead, summary from calls where id=:i"), {"i": cid})).one()
    assert c[0] is True and c[1]["conversation_present"] is True


async def test_call_date_given_to_ai_and_wrong_dates_dropped(client, org, ai_on, monkeypatch):
    # the model resolved "Saturday" to a 2024 date: that must not reach the after-call sheet
    fake = FakeGemini([analysis(site_visit_requested_at="2024-05-25T11:00:00+05:30",
                                suggested_followup_at="2024-05-24T10:00:00")])
    monkeypatch.setattr(gemini_client, "generate_json", fake)
    cid, _ = await _call(org["tenant_id"], org["t1"]["id"])
    from app.services.ai_pipeline import analyse_call
    assert (await analyse_call(org["tenant_id"], cid))["done"]
    ctx = fake.calls[0]["prompt"]
    assert "call_local_time" in ctx and "Asia/Kolkata" in ctx and "Never return a date" in fake.calls[0]["instruction"]
    async with raw_session() as db:
        sug = (await db.execute(text("select ai_suggestion from calls where id=:i"), {"i": cid})).scalar()
    assert sug["site_visit_requested_at"] is None and sug["next_followup_at"] is None
    assert sug["status"] != "Site visit scheduled"


def test_clean_dates_keeps_future_and_reads_naive_as_local():
    from datetime import UTC, datetime, timedelta
    from app.services.ai_pipeline import CallAnalysis, clean_dates
    from tests.test_cp12_ai import analysis as mk
    import json as _json
    call_time = datetime(2026, 12, 23, 3, 0, tzinfo=UTC)  # 08:30 IST Wednesday
    a = CallAnalysis(**_json.loads(mk(site_visit_requested_at="2026-12-26T11:00:00",
                                       suggested_followup_at="2028-01-01T10:00:00+05:30")))
    out = clean_dates(a, call_time, "Asia/Kolkata")
    assert out.site_visit_requested_at == "2026-12-26T11:00:00+05:30"
    assert out.suggested_followup_at is None
    assert clean_dates(a, None).site_visit_requested_at == a.site_visit_requested_at
    assert timedelta  # keep import used
