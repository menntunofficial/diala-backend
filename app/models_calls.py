"""Calls, AI results, AI model config, recording diagnostics."""
from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Index, Integer, Numeric, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.enums import AIStatus, Channel, Direction, RecordingStatus, TranscriptStatus
from app.models_base import Base, IdMixin, TenantMixin, fk, jsonb, pg_enum, tstz


class Call(Base, TenantMixin):
    __tablename__ = "calls"
    channel: Mapped[Channel] = mapped_column(pg_enum(Channel), default=Channel.sim, server_default="sim")
    lead_id: Mapped[uuid.UUID | None] = fk("leads.id")
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    device_id: Mapped[uuid.UUID | None] = fk("devices.id")
    device_call_id: Mapped[str | None] = mapped_column(String(128))
    customer_phone: Mapped[str] = mapped_column(String(20), index=True)
    direction: Mapped[Direction] = mapped_column(pg_enum(Direction), index=True)
    sim_slot: Mapped[int | None] = mapped_column(Integer)
    subscription_id: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime] = tstz(nullable=False, index=True)
    ring_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    in_working_hours: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    result_tag: Mapped[str | None] = mapped_column(String(60), index=True)
    is_callback: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    callback_of_call_id: Mapped[uuid.UUID | None] = fk("calls.id")
    returned_at: Mapped[datetime | None] = tstz()
    returned_in_minutes: Mapped[int | None] = mapped_column(Integer)
    return_call_id: Mapped[uuid.UUID | None] = fk("calls.id")
    missed_alert_level: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    recording_status: Mapped[RecordingStatus] = mapped_column(pg_enum(RecordingStatus), index=True)
    recording_s3_key: Mapped[str | None] = mapped_column(String(400))
    recording_seconds: Mapped[int | None] = mapped_column(Integer)
    recording_size_bytes: Mapped[int | None] = mapped_column(Integer)
    recording_uploaded_at: Mapped[datetime | None] = tstz()
    recording_file_name: Mapped[str | None] = mapped_column(String(255))
    ai_status: Mapped[AIStatus] = mapped_column(pg_enum(AIStatus), default=AIStatus.not_eligible,
                                                server_default="not_eligible", index=True)
    ai_error: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    transcript_status: Mapped[TranscriptStatus] = mapped_column(pg_enum(TranscriptStatus),
                                                                default=TranscriptStatus.none, server_default="none")
    sentiment: Mapped[str | None] = mapped_column(String(10))
    temperature_suggested: Mapped[str | None] = mapped_column(String(10))
    objections: Mapped[list[Any]] = jsonb(list)
    next_step: Mapped[str | None] = mapped_column(Text)
    script_score: Mapped[int | None] = mapped_column(Integer)
    hot_lead: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    low_confidence: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    consent_line_said: Mapped[bool | None] = mapped_column(Boolean)
    ai_suggestion: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    outcome_note: Mapped[str | None] = mapped_column(Text)
    outcome_submitted_at: Mapped[datetime | None] = tstz()
    deep_requested: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    processed_at: Mapped[datetime | None] = tstz()  # lead link / missed / callback / alerts done
    __table_args__ = (
        Index("ix_calls_unprocessed", "tenant_id", "user_id", "started_at", postgresql_where=text("processed_at IS NULL")),
        UniqueConstraint("tenant_id", "device_id", "device_call_id"),
        Index("ix_calls_tenant_user_started", "tenant_id", "user_id", "started_at"),
        Index("ix_calls_tenant_phone_started", "tenant_id", "customer_phone", "started_at"),
        Index("ix_calls_lead_started", "lead_id", "started_at"),
    )


class CallAIResult(Base, TenantMixin):
    __tablename__ = "call_ai_results"
    call_id: Mapped[uuid.UUID] = fk("calls.id", nullable=False, ondelete="CASCADE")
    purpose: Mapped[str] = mapped_column(String(40))
    model: Mapped[str] = mapped_column(String(80))
    language: Mapped[str] = mapped_column(String(10))
    summary: Mapped[str | None] = mapped_column(Text)
    transcript: Mapped[list[Any]] = jsonb(list)
    result: Mapped[dict[str, Any]] = jsonb()
    audio_seconds: Mapped[int] = mapped_column(Integer, default=0)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    thinking_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_inr: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)


class AIModelConfig(Base, IdMixin):
    __tablename__ = "ai_model_config"
    purpose: Mapped[str] = mapped_column(String(40), unique=True)
    provider: Mapped[str] = mapped_column(String(20), default="gemini")
    model: Mapped[str] = mapped_column(String(80))
    temperature: Mapped[Decimal] = mapped_column(Numeric(3, 2), default=Decimal("0.2"))
    max_tokens: Mapped[int] = mapped_column(Integer, default=8192)
    thinking_budget: Mapped[int | None] = mapped_column(Integer)
    input_price_per_m_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=0)
    audio_input_price_per_m_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=0)
    output_price_per_m_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    validated_at: Mapped[datetime | None] = tstz()


class RecordingDiagnostic(Base, TenantMixin):
    """Files the app could not match to a call (``POST /app/recordings/unmatched``)."""
    __tablename__ = "recording_diagnostics"
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    device_id: Mapped[uuid.UUID | None] = fk("devices.id")
    file_name: Mapped[str] = mapped_column(String(255))
    file_timestamp: Mapped[datetime | None] = tstz()
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    path: Mapped[str | None] = mapped_column(String(400))
    reason: Mapped[str | None] = mapped_column(String(200))
    candidates: Mapped[list[Any]] = jsonb(list)
