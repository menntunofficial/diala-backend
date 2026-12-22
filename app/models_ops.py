"""Alerts, inbox, reports, metrics roll-ups, usage, audit, webhooks, badges."""
from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, Index, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.enums import AlertStatus, Severity, WebhookSource
from app.models_base import Base, IdMixin, TenantMixin, fk, jsonb, pg_enum, tstz


class Alert(Base, TenantMixin):
    __tablename__ = "alerts"
    type: Mapped[str] = mapped_column(String(50), index=True)
    severity: Mapped[Severity] = mapped_column(pg_enum(Severity), index=True)
    user_id: Mapped[uuid.UUID | None] = fk("users.id", ondelete="CASCADE")
    lead_id: Mapped[uuid.UUID | None] = fk("leads.id", ondelete="CASCADE")
    call_id: Mapped[uuid.UUID | None] = fk("calls.id", ondelete="CASCADE")
    team_id: Mapped[uuid.UUID | None] = fk("teams.id")
    message: Mapped[str] = mapped_column(Text)
    colour_reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[AlertStatus] = mapped_column(pg_enum(AlertStatus), index=True)
    acknowledged_by: Mapped[uuid.UUID | None] = fk("users.id")
    acknowledged_at: Mapped[datetime | None] = tstz()
    resolved_at: Mapped[datetime | None] = tstz()
    resolved_by: Mapped[uuid.UUID | None] = fk("users.id")
    dedupe_key: Mapped[str] = mapped_column(String(200), unique=True)
    __table_args__ = (Index("ix_alerts_tenant_status_created", "tenant_id", "status", "created_at"),)


class InboxItem(Base, TenantMixin):
    __tablename__ = "inbox_items"
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    type: Mapped[str] = mapped_column(String(50), index=True)
    title: Mapped[str | None] = mapped_column(String(200))
    payload: Mapped[dict[str, Any]] = jsonb()
    read_at: Mapped[datetime | None] = tstz()
    dedupe_key: Mapped[str | None] = mapped_column(String(200), unique=True)
    __table_args__ = (Index("ix_inbox_user_created", "user_id", "created_at"),)


class ReportRun(Base, TenantMixin):
    __tablename__ = "report_runs"
    report_type: Mapped[str] = mapped_column(String(40), index=True)
    recipient_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    period_date: Mapped[date] = mapped_column(Date, index=True)
    channel: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="generated")
    payload: Mapped[dict[str, Any]] = jsonb()
    pdf_s3_key: Mapped[str | None] = mapped_column(String(400))
    sent_at: Mapped[datetime | None] = tstz()
    read_at: Mapped[datetime | None] = tstz()
    __table_args__ = (UniqueConstraint("tenant_id", "report_type", "recipient_id", "period_date", "channel"),)


class ReportPreference(Base, TenantMixin):
    __tablename__ = "report_preferences"
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    report_type: Mapped[str] = mapped_column(String(40))
    channels: Mapped[list[Any]] = jsonb(list)  # list so later channels (whatsapp, email) slot in
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    __table_args__ = (UniqueConstraint("user_id", "report_type"),)


class MetricsDailyUser(Base, TenantMixin):
    __tablename__ = "metrics_daily_user"
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    date: Mapped[date] = mapped_column(Date, index=True)
    team_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    calls_made: Mapped[int] = mapped_column(Integer, default=0)
    connected: Mapped[int] = mapped_column(Integer, default=0)
    connected_outgoing: Mapped[int] = mapped_column(Integer, default=0)
    connect_rate: Mapped[Decimal] = mapped_column(Numeric(6, 4), default=0)
    talk_seconds: Mapped[int] = mapped_column(Integer, default=0)
    avg_call_seconds: Mapped[int] = mapped_column(Integer, default=0)
    short_calls: Mapped[int] = mapped_column(Integer, default=0)
    incoming: Mapped[int] = mapped_column(Integer, default=0)
    missed: Mapped[int] = mapped_column(Integer, default=0)
    rejected: Mapped[int] = mapped_column(Integer, default=0)
    missed_returned_15m: Mapped[int] = mapped_column(Integer, default=0)
    missed_not_returned: Mapped[int] = mapped_column(Integer, default=0)
    avg_return_minutes: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    callbacks: Mapped[int] = mapped_column(Integer, default=0)
    callbacks_missed: Mapped[int] = mapped_column(Integer, default=0)
    followups_due: Mapped[int] = mapped_column(Integer, default=0)
    followups_done_on_time: Mapped[int] = mapped_column(Integer, default=0)
    followups_done_late: Mapped[int] = mapped_column(Integer, default=0)
    followups_overdue: Mapped[int] = mapped_column(Integer, default=0)
    site_visits_booked: Mapped[int] = mapped_column(Integer, default=0)
    site_visits_done: Mapped[int] = mapped_column(Integer, default=0)
    bookings: Mapped[int] = mapped_column(Integer, default=0)
    booking_value: Mapped[Decimal] = mapped_column(Numeric(16, 2), default=0)
    leads_created: Mapped[int] = mapped_column(Integer, default=0)
    idle_minutes: Mapped[int] = mapped_column(Integer, default=0)
    active_minutes: Mapped[int] = mapped_column(Integer, default=0)
    first_call_at: Mapped[datetime | None] = tstz()
    last_call_at: Mapped[datetime | None] = tstz()
    recording_capture_rate: Mapped[Decimal | None] = mapped_column(Numeric(6, 4))
    recording_eligible: Mapped[int] = mapped_column(Integer, default=0)
    recording_captured: Mapped[int] = mapped_column(Integer, default=0)
    script_score_avg: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    script_scored: Mapped[int] = mapped_column(Integer, default=0)
    wa_sent: Mapped[int] = mapped_column(Integer, default=0)
    wa_replied: Mapped[int] = mapped_column(Integer, default=0)
    speed_to_lead_avg_min: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    speed_to_lead_count: Mapped[int] = mapped_column(Integer, default=0)
    finalised: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", "date"),)


class MetricsHourlyTenant(Base, TenantMixin):
    __tablename__ = "metrics_hourly_tenant"
    date: Mapped[date] = mapped_column(Date, index=True)
    hour: Mapped[int] = mapped_column(Integer)
    calls_made: Mapped[int] = mapped_column(Integer, default=0)
    connected: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("tenant_id", "date", "hour"),)


class UsageDailyTenant(Base, TenantMixin):
    __tablename__ = "usage_daily_tenant"
    date: Mapped[date] = mapped_column(Date, index=True)
    ai_minutes: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    ai_cost_inr: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=0)
    ai_calls: Mapped[int] = mapped_column(Integer, default=0)
    storage_gb: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=0)
    wa_messages: Mapped[int] = mapped_column(Integer, default=0)
    wa_cost_inr: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=0)
    calls_synced: Mapped[int] = mapped_column(Integer, default=0)
    active_users: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("tenant_id", "date"),)


class AuditLog(Base):
    """Append-only (UPDATE/DELETE revoked from app roles). tenant_id is not a
    foreign key so the trail survives tenant deletion."""
    __tablename__ = "audit_log"
    __rls__ = True
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    actor_role: Mapped[str | None] = mapped_column(String(20))
    action: Mapped[str] = mapped_column(String(60), index=True)
    target_type: Mapped[str | None] = mapped_column(String(40))
    target_id: Mapped[str | None] = mapped_column(String(64))
    ip: Mapped[str | None] = mapped_column(String(64))
    device_id: Mapped[str | None] = mapped_column(String(128))
    request_id: Mapped[str | None] = mapped_column(String(64))
    meta: Mapped[dict[str, Any]] = jsonb()
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WebhookEvent(Base, IdMixin):
    __tablename__ = "webhook_events"
    source: Mapped[WebhookSource] = mapped_column(pg_enum(WebhookSource))
    event_id: Mapped[str] = mapped_column(String(200))
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    received_at: Mapped[datetime] = tstz(nullable=False)
    processed_at: Mapped[datetime | None] = tstz()
    status: Mapped[str] = mapped_column(String(20), default="received")
    payload: Mapped[dict[str, Any]] = jsonb()
    error: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("source", "event_id"),)


class BadgeAward(Base, TenantMixin):
    __tablename__ = "badge_awards"
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    badge: Mapped[str] = mapped_column(String(40))
    period: Mapped[str] = mapped_column(String(20))  # e.g. 2026-W51, 2026-12, 2026-12-17
    awarded_at: Mapped[datetime] = tstz(nullable=False)
    meta: Mapped[dict[str, Any]] = jsonb()
    __table_args__ = (UniqueConstraint("tenant_id", "badge", "period", "user_id"),)
