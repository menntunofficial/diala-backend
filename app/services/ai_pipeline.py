"""Diala AI call analysis: one Gemini call per recording returns the
transcript and the analysis together as strict JSON.

Flow: S3 recording -> ffmpeg (16 kHz, silence trimmed) -> Gemini with the
tenant's summary language, project names (for spelling) and a speaker hint ->
Pydantic validation (one retry on invalid JSON, then ``failed``) -> call
fields, ``call_ai_results`` (tokens + INR cost), lead hot flag, after-call
pre-fill (poll + WebSocket). Only low-confidence results and calls a
manager asks to re-check are re-run with the deeper (pricier) model; long
calls and hot leads are not re-run automatically, to keep AI cost per seat
well inside the plan price. The customer's name
and number are never sent.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from app.bootstrap import s3_storage
from app.database import tenant_session
from app.enums import AIStatus, Direction, RecordingStatus, TranscriptStatus
from app.integrations import gemini_client
from app.models_calls import Call, CallAIResult
from app.models_leads import Lead, Project
from app.models_tenancy import Tenant
from app.redis_client import get_redis, lkey, safe
from app.services.ai_config import get_config
from app.services.audio import prepare
from app.utils.time import utcnow

log = logging.getLogger("diala.ai")
LANG_NAMES = {"hi": "Hindi in Devanagari script", "hinglish": "Hinglish (Hindi and English mixed) in Roman script",
              "en": "English"}


class Turn(BaseModel):
    speaker: Literal["Telecaller", "Customer"]
    start_seconds: float = Field(ge=0)
    text: str


class ScriptChecklist(BaseModel):
    project_mentioned: bool
    price_discussed: bool
    site_visit_asked: bool
    next_step_agreed: bool


class CallAnalysis(BaseModel):
    conversation_present: bool = Field(True, description="false when no two-way conversation can be heard")
    transcript: list[Turn]
    summary: str = Field(description="2-4 lines in the tenant summary language")
    customer_intent: str
    sentiment: Literal["positive", "neutral", "negative"]
    temperature_suggested: Literal["hot", "warm", "cold"]
    objections: list[str]
    next_step: str
    suggested_result_tag: str
    suggested_followup_at: str | None = Field(None, description="ISO 8601 or null")
    script_checklist: ScriptChecklist
    script_score: int = Field(ge=0, le=100)
    hot_lead: bool
    recording_consent_line_said: bool
    budget_mentioned: str | None = None
    bhk_mentioned: str | None = None
    location_mentioned: str | None = None
    site_visit_requested_at: str | None = Field(None, description="ISO 8601 or null")
    confidence: float = Field(ge=0, le=1)
    low_confidence: bool
    unclear_segments: list[str]


INSTRUCTION = """You are Diala, an assistant that reviews Indian real-estate sales phone calls between a \
telecaller and a customer. Speakers often mix Hindi and English in one sentence.
Rules:
- First decide conversation_present. It is true only if a telecaller and a customer can actually be heard \
talking to each other. If the audio is silence, noise, a tone, ringing, music, an operator/IVR/voicemail \
message or a greeting nobody answers, set conversation_present false, return an empty transcript, say in the \
summary that no conversation could be heard (and what was heard, e.g. ringing or a switched-off message), \
pick the matching suggested_result_tag, and set hot_lead false, script_score 0, every script_checklist item false.
- Use only what is heard in the audio. The Context is metadata: never take a project name, price or any other \
detail from it unless it is actually spoken in the call.
- Work out any day or date the customer agrees to ("Saturday", "kal", "next Monday 11 baje") from \
call_local_time in the Context, and give it as ISO 8601 with the timezone offset. Never return a date \
before the call.
- Transcribe exactly what is said. Hindi words in Devanagari or Roman exactly as spoken, English in Roman.
- Label every turn "Telecaller" or "Customer". {speaker_rule}
- Never invent facts. Keep numbers, money (lakh, crore), BHK, project names, dates and times exactly as spoken.
- If something is unclear, list it in unclear_segments instead of guessing.
- Write the summary (2-4 lines), customer_intent, objections and next_step in {language}.
- script_checklist: project_mentioned, price_discussed, site_visit_asked, next_step_agreed (true/false);
  script_score 0-100 for how well the telecaller followed a good sales call.
- suggested_result_tag: one of {result_tags}.
- hot_lead true only if the customer shows clear buying intent soon.
- recording_consent_line_said: true if the telecaller said a line like "{consent_line}".
- Dates/times as ISO 8601 with +05:30 offset unless the call says otherwise; null when not discussed.
- confidence 0-1 for the overall transcript quality; low_confidence true when below 0.7.
Return only JSON matching the schema."""

MIN_SPEECH_SECONDS = 2.0  # audio left after trimming silence; below this there is nothing to analyse
NO_CONVERSATION = {"hinglish": "Recording mein koi baat-cheet sunai nahi di (khaali ya sirf silence).",
                   "hi": "रिकॉर्डिंग में कोई बातचीत सुनाई नहीं दी (खाली या सिर्फ़ सन्नाटा)।",
                   "en": "No conversation could be heard in this recording (empty or silent)."}

RESULT_TAGS = ["Connected", "Not answered", "Busy", "Switched off", "Wrong number", "Callback requested",
               "Short call"]


def build_prompt(*, direction: str, channels: int, language: str, projects: list[str], duration: int,
                 consent_line: str | None = None, call_time: datetime | None = None,
                 tz: str = "Asia/Kolkata") -> tuple[str, str]:
    if channels >= 2:
        speaker_rule = "The audio is stereo: the left channel is the telecaller's phone, the right channel the customer."
    elif direction == "outgoing":
        speaker_rule = "Mono audio. The telecaller placed this call; decide the speaker of each turn from content."
    else:
        speaker_rule = "Mono audio. The customer called the telecaller; decide the speaker of each turn from content."
    from app.services.tenant_settings import DEFAULT_SETTINGS
    instruction = INSTRUCTION.format(speaker_rule=speaker_rule, language=LANG_NAMES.get(language, "English"),
                                     result_tags=", ".join(RESULT_TAGS),
                                     consent_line=consent_line or DEFAULT_SETTINGS["recording_consent_line"])
    context = {"call_direction": direction, "duration_seconds": duration, "summary_language": language,
               "project_names_for_spelling": projects[:50], "channel_layout": "stereo" if channels >= 2 else "mono"}
    if call_time is not None:
        local = call_time.astimezone(_zone(tz))
        context["call_local_time"] = local.strftime("%Y-%m-%d %H:%M (%A)") + f" {tz}"
    return instruction, "Context: " + json.dumps(context, ensure_ascii=False)


def _zone(tz: str):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(tz)
    except Exception:  # noqa: BLE001
        return ZoneInfo("Asia/Kolkata")


def clean_dates(a: CallAnalysis, call_time: datetime | None, tz: str = "Asia/Kolkata") -> CallAnalysis:
    """Drop suggested dates that cannot be right: before the call, or more than a year after it.
    Dates without an offset are read in the client's timezone."""
    if call_time is None:
        return a
    out: dict[str, Any] = {}
    for f in ("site_visit_requested_at", "suggested_followup_at"):
        v = getattr(a, f)
        if not v:
            continue
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            out[f] = None
            continue
        if d.tzinfo is None:
            d = d.replace(tzinfo=_zone(tz))
        if d < call_time - timedelta(hours=1) or d > call_time + timedelta(days=366):
            out[f] = None
        else:
            out[f] = d.isoformat()
    return a.model_copy(update=out) if out else a


def no_conversation_guard(a: CallAnalysis) -> CallAnalysis:
    """When no conversation was heard, nothing about the customer may be kept, even if the
    model filled other fields in."""
    if a.conversation_present:
        return a
    return a.model_copy(update={
        "transcript": [], "hot_lead": False, "script_score": 0, "temperature_suggested": "cold",
        "sentiment": "neutral", "objections": [], "budget_mentioned": None, "bhk_mentioned": None,
        "location_mentioned": None, "site_visit_requested_at": None, "suggested_followup_at": None,
        "recording_consent_line_said": False, "low_confidence": False, "unclear_segments": [],
        "script_checklist": ScriptChecklist(project_mentioned=False, price_discussed=False,
                                            site_visit_asked=False, next_step_agreed=False),
        "suggested_result_tag": a.suggested_result_tag if a.suggested_result_tag in RESULT_TAGS
        and a.suggested_result_tag not in ("Connected", "Callback requested") else "Not answered"})


def silent_analysis(language: str) -> CallAnalysis:
    return CallAnalysis(conversation_present=False, transcript=[],
                        summary=NO_CONVERSATION.get(language, NO_CONVERSATION["en"]),
                        customer_intent="-", sentiment="neutral", temperature_suggested="cold", objections=[],
                        next_step="-", suggested_result_tag="Not answered",
                        script_checklist=ScriptChecklist(project_mentioned=False, price_discussed=False,
                                                         site_visit_asked=False, next_step_agreed=False),
                        script_score=0, hot_lead=False, recording_consent_line_said=False, confidence=1.0,
                        low_confidence=False, unclear_segments=[])


def parse_result(text: str) -> CallAnalysis:
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw[raw.find("{"):]
    return CallAnalysis.model_validate_json(raw)


def _iso(v: str | None) -> str | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).isoformat()
    except ValueError:
        return None


def suggestion_from(a: CallAnalysis) -> dict[str, Any]:
    from app.routes.webhooks import parse_inr
    status = None
    if a.site_visit_requested_at:
        status = "Site visit scheduled"
    elif a.hot_lead or a.temperature_suggested == "hot":
        status = "Interested"
    fields: dict[str, Any] = {}
    if a.budget_mentioned:
        bmin, bmax = parse_inr(a.budget_mentioned)
        if bmax is not None:
            fields["budget_max"] = float(bmax)
        if bmin is not None:
            fields["budget_min"] = float(bmin)
        fields["budget_text"] = a.budget_mentioned
    if a.bhk_mentioned:
        fields["bhk"] = a.bhk_mentioned
    if a.location_mentioned:
        fields["location_pref"] = a.location_mentioned
    return {"summary": a.summary, "customer_intent": a.customer_intent, "sentiment": a.sentiment,
            "suggested_result_tag": a.suggested_result_tag if a.suggested_result_tag in RESULT_TAGS else None,
            "status": status, "temperature": a.temperature_suggested if a.conversation_present else None,
            "next_followup_at": _iso(a.site_visit_requested_at) or _iso(a.suggested_followup_at),
            "site_visit_requested_at": _iso(a.site_visit_requested_at), "next_step": a.next_step,
            "objections": a.objections, "field_suggestions": fields, "hot_lead": a.hot_lead,
            "low_confidence": a.low_confidence, "conversation_present": a.conversation_present,
            "generated_by": "Diala AI"}


async def _mark(tenant_id: uuid.UUID, call_id: uuid.UUID, status: AIStatus, error: str | None = None) -> None:
    async with tenant_session(tenant_id) as db:
        c = await db.get(Call, call_id)
        if c is not None:
            c.ai_status = status
            c.ai_error = error
            if status == AIStatus.failed and c.transcript_status == TranscriptStatus.requested:
                c.transcript_status = TranscriptStatus.failed


class _Silent(Exception):
    """Recording is silent after trimming: skip the model."""


async def analyse_call(tenant_id: uuid.UUID, call_id: uuid.UUID, *, deep: bool = False,
                       reason: str | None = None) -> dict[str, Any]:
    purpose = "call_analysis_deep" if deep else "call_analysis"
    async with tenant_session(tenant_id) as db:
        call = await db.get(Call, call_id)
        tenant = await db.get(Tenant, tenant_id)
        if call is None or tenant is None:
            return {"skipped": "not_found"}
        if call.recording_status != RecordingStatus.uploaded or not call.recording_s3_key:
            call.ai_status = AIStatus.not_eligible
            return {"skipped": "no_recording"}
        done = (await db.execute(select(CallAIResult.id).where(CallAIResult.call_id == call_id,
                                                               CallAIResult.purpose == purpose))).first()
        if done and reason != "transcript_requested":
            return {"skipped": "already_done"}  # idempotent retry
        cfg = await get_config(purpose)
        if cfg is None or not cfg["enabled"]:
            call.ai_status = AIStatus.failed
            call.ai_error = f"model config {purpose} disabled"
            return {"skipped": "disabled"}
        call.ai_status = AIStatus.processing
        key, direction, duration, user_id = call.recording_s3_key, call.direction.value, call.duration_seconds, call.user_id
        call_time, tz = call.started_at, tenant.timezone or "Asia/Kolkata"
        language = tenant.summary_language.value
        from app.services.tenant_settings import effective
        consent_line = effective(tenant.settings)["recording_consent_line"]
        projects = list((await db.execute(select(Project.name).where(Project.tenant_id == tenant_id,
                                                                     Project.active.is_(True)))).scalars())
    tmpdir = tempfile.mkdtemp(prefix="diala-src-")
    src = os.path.join(tmpdir, "recording" + os.path.splitext(key)[1])
    prepared = None
    try:
        await s3_storage.download_to("recordings", key, src)
        prepared = await prepare(src)
        if prepared.seconds < MIN_SPEECH_SECONDS:
            # nothing but silence: do not spend a Gemini call (and give it nothing to imagine)
            analysis = silent_analysis(language)
            result = gemini_client.GeminiResult(text="", model="silence-check")
            raise _Silent()
        instruction, prompt = build_prompt(direction=direction, channels=prepared.channels, language=language,
                                           projects=projects, duration=duration, consent_line=consent_line,
                                           call_time=call_time, tz=tz)
        analysis, result, attempts = None, None, 0
        last_err = ""
        while attempts < 2 and analysis is None:
            attempts += 1
            result = await gemini_client.generate_json(cfg, instruction=instruction, prompt=prompt,
                                                       schema=CallAnalysis, audio_path=prepared.path,
                                                       audio_mime=prepared.mime)
            try:
                analysis = parse_result(result.text)
            except (ValidationError, ValueError) as exc:
                last_err = f"invalid JSON from model: {type(exc).__name__}"
                log.warning("Diala AI returned invalid JSON for call %s (attempt %d)", call_id, attempts)
        if analysis is None:
            await _mark(tenant_id, call_id, AIStatus.failed, last_err)
            return {"failed": last_err}
    except _Silent:
        pass
    except gemini_client.GeminiUnavailable:
        await _mark(tenant_id, call_id, AIStatus.skipped_no_key)
        return {"skipped": "no_key"}
    except Exception as exc:  # noqa: BLE001
        await _mark(tenant_id, call_id, AIStatus.failed, f"{type(exc).__name__}")
        raise
    finally:
        if prepared is not None:
            prepared.cleanup()
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)

    assert result is not None and analysis is not None
    analysis = clean_dates(no_conversation_guard(analysis), call_time, tz)
    suggestion = suggestion_from(analysis)
    async with tenant_session(tenant_id) as db:
        call = await db.get(Call, call_id)
        db.add(CallAIResult(id=uuid.uuid4(), tenant_id=tenant_id, call_id=call_id, purpose=purpose, model=result.model,
                            language=language, summary=analysis.summary,
                            transcript=[t.model_dump() for t in analysis.transcript],
                            result=analysis.model_dump(exclude={"transcript"}),
                            audio_seconds=int(prepared.seconds) if prepared else duration,
                            tokens_in=result.tokens_in, tokens_out=result.tokens_out,
                            thinking_tokens=result.thinking_tokens, cost_inr=Decimal(str(result.cost_inr())),
                            latency_ms=result.latency_ms))
        call.summary = {"summary": analysis.summary, "customer_intent": analysis.customer_intent,
                        "script_checklist": analysis.script_checklist.model_dump(),
                        "confidence": analysis.confidence, "unclear_segments": analysis.unclear_segments,
                        "conversation_present": analysis.conversation_present,
                        "model_purpose": purpose, "generated_by": "Diala AI"}
        call.sentiment = analysis.sentiment
        call.temperature_suggested = analysis.temperature_suggested if analysis.conversation_present else None
        call.objections = analysis.objections
        call.next_step = analysis.next_step
        call.script_score = analysis.script_score
        call.hot_lead = analysis.hot_lead
        call.low_confidence = analysis.conversation_present and (analysis.low_confidence or analysis.confidence < 0.7)
        call.consent_line_said = analysis.recording_consent_line_said
        call.ai_suggestion = suggestion
        call.transcript_status = TranscriptStatus.available
        call.ai_status = AIStatus.done
        call.ai_error = None
        if call.lead_id and analysis.hot_lead:
            lead = await db.get(Lead, call.lead_id)
            if lead is not None and lead.status not in ("Booked", "Lost", "Junk"):
                lead.hot_flag = True
        needs_deep = (not deep) and (call.low_confidence or call.deep_requested)
        if needs_deep:
            call.ai_status = AIStatus.queued
    await safe(get_redis().publish(lkey("ws", "user", user_id), json.dumps(
        {"type": "ai_suggestion", "call_id": str(call_id), "suggestion": suggestion})))
    if needs_deep:
        from app.workers.queue import enqueue
        await enqueue("analyse_call", str(tenant_id), str(call_id), True, job_id=f"ai:{call_id}:deep")
    log.info("Diala AI analysed call %s (%s)", call_id, purpose)
    return {"done": True, "purpose": purpose, "cost_inr": result.cost_inr(), "deep_queued": needs_deep}


_ = Direction
