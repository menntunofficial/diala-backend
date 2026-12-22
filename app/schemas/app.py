from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class CallLogEntry(BaseModel):
    device_call_id: str = Field(min_length=1, max_length=128, description="Stable id from the phone's call log")
    number: str = Field(max_length=32)
    direction: Literal["incoming", "outgoing", "missed", "rejected", "blocked"]
    sim_slot: int | None = Field(None, ge=0, le=4)
    subscription_id: str | None = Field(None, max_length=64)
    started_at: datetime
    duration: int = Field(0, ge=0, le=86400)
    ring_seconds: int = Field(0, ge=0, le=3600)


class SyncIn(BaseModel):
    calls: list[CallLogEntry] = Field(max_length=500)
    model_config = ConfigDict(json_schema_extra={"examples": [{"calls": [
        {"device_call_id": "cl-88231", "number": "+919876543210", "direction": "outgoing", "subscription_id": "2",
         "sim_slot": 1, "started_at": "2026-12-17T05:12:03Z", "duration": 184, "ring_seconds": 9},
        {"device_call_id": "cl-88232", "number": "09876500001", "direction": "missed", "subscription_id": "2",
         "sim_slot": 1, "started_at": "2026-12-17T05:20:41Z", "duration": 0, "ring_seconds": 21}]}]})


class HeartbeatIn(BaseModel):
    permissions: dict[str, bool] | None = None
    recorder_enabled: bool | None = None
    battery_optimisation_off: bool | None = None
    autostart_ok: bool | None = None
    storage_free_mb: int | None = Field(None, ge=0)
    recordings_pending: int | None = Field(None, ge=0)
    app_version: int | None = Field(None, ge=1)
    network: Literal["wifi", "mobile", "none", "unknown"] | None = None
    work_sim_present: bool | None = None
    device_time: datetime | None = None
    battery_pct: int | None = Field(None, ge=0, le=100)
    # work-SIM call-log rows the app had seen (or synced) that are no longer in the phone's call log
    deleted_call_log_ids: list[str] | None = Field(None, max_length=500)
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "permissions": {"call_log": True, "phone_state": True, "storage": True, "contacts": True},
        "recorder_enabled": True, "battery_optimisation_off": True, "autostart_ok": True, "storage_free_mb": 5120,
        "recordings_pending": 2, "app_version": 12, "network": "mobile", "work_sim_present": True,
        "device_time": "2026-12-17T05:30:00Z"}]})


class SetupCheckIn(BaseModel):
    permissions: dict[str, bool]
    recorder_enabled: bool
    battery_optimisation_off: bool
    autostart_ok: bool | None = None
    work_sim_detected: bool
    work_sim_subscription_id: str | None = Field(None, max_length=64)
    work_sim_slot: int | None = Field(None, ge=0, le=4)
    test_recording_found: bool | None = None
    recording_path: str | None = Field(None, max_length=300)


class ConsentIn(BaseModel):
    text_version: str = Field(max_length=20)


class UploadUrlIn(BaseModel):
    call_id: uuid.UUID
    file_name: str = Field(max_length=255)
    content_type: str = Field("audio/mp4", pattern=r"^audio/[a-z0-9.+-]+$")
    size_bytes: int = Field(gt=0, le=100 * 1024 * 1024)
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "call_id": "c0a8...", "file_name": "Call_+919876543210_20261217_104203.m4a", "content_type": "audio/mp4",
        "size_bytes": 1482113}]})


class RecordingCompleteIn(BaseModel):
    call_id: uuid.UUID | None = None
    s3_key: str = Field(max_length=400)
    size_bytes: int = Field(gt=0)
    duration_seconds: int | None = Field(None, ge=0)
    file_name: str = Field(max_length=255)
    file_timestamp: datetime


class UnmatchedIn(BaseModel):
    file_name: str = Field(max_length=255)
    file_timestamp: datetime | None = None
    size_bytes: int | None = None
    duration_seconds: int | None = None
    path: str | None = Field(None, max_length=400)
    reason: str | None = Field(None, max_length=200)
    candidates: list[dict[str, Any]] = []


class OutcomeIn(BaseModel):
    result_tag: str | None = Field(None, max_length=60)
    status: str | None = Field(None, max_length=60)
    temperature: Literal["hot", "warm", "cold"] | None = None
    lost_reason: str | None = Field(None, max_length=60)
    next_followup_at: datetime | None = None
    followup_type: Literal["call", "whatsapp", "site_visit"] = "call"
    note: str | None = Field(None, max_length=5000)
    fields: dict[str, Any] | None = Field(None, description="Accepted AI suggestions, e.g. budget/bhk/location")
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "result_tag": "Connected", "status": "Interested", "temperature": "hot",
        "next_followup_at": "2026-12-18T06:30:00Z", "note": "Wants 2BHK under 75L, visit Saturday",
        "fields": {"budget_max": 7500000, "bhk": "2"}}]})


class FollowupCreateIn(BaseModel):
    lead_id: uuid.UUID
    type: Literal["call", "whatsapp", "site_visit"] = "call"
    due_at: datetime
    note: str | None = Field(None, max_length=2000)


class RescheduleIn(BaseModel):
    due_at: datetime
    note: str | None = Field(None, max_length=2000)


class SiteVisitIn(BaseModel):
    lead_id: uuid.UUID
    project_id: uuid.UUID | None = None
    scheduled_at: datetime


class CheckinIn(BaseModel):
    lat: Decimal = Field(ge=-90, le=90)
    lng: Decimal = Field(ge=-180, le=180)
    photo_s3_key: str | None = Field(None, max_length=400)


class VisitOutcomeIn(BaseModel):
    outcome: Literal["interested", "not_interested", "negotiation", "booked", "no_show", "reschedule"]
    note: str | None = Field(None, max_length=2000)
    next_followup_at: datetime | None = None


class AttendanceIn(BaseModel):
    lat: Decimal | None = Field(None, ge=-90, le=90)
    lng: Decimal | None = Field(None, ge=-180, le=180)


class BookingIn(BaseModel):
    lead_id: uuid.UUID
    project_id: uuid.UUID | None = None
    unit: str | None = Field(None, max_length=80)
    booking_value: Decimal = Field(ge=0)
    booked_on: str | None = Field(None, description="YYYY-MM-DD, default today")
