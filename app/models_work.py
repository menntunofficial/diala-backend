"""Follow-ups, site visits, bookings, commission, targets, attendance, leave."""
from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Date, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.enums import FollowupStatus, FollowupType, Period, TargetScope
from app.models_base import Base, TenantMixin, fk, jsonb, pg_enum, tstz


class Followup(Base, TenantMixin):
    __tablename__ = "followups"
    lead_id: Mapped[uuid.UUID] = fk("leads.id", nullable=False, ondelete="CASCADE")
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    type: Mapped[FollowupType] = mapped_column(pg_enum(FollowupType))
    due_at: Mapped[datetime] = tstz(nullable=False, index=True)
    status: Mapped[FollowupStatus] = mapped_column(pg_enum(FollowupStatus), index=True)
    done_at: Mapped[datetime | None] = tstz()
    delay_minutes: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = fk("users.id")
    source_call_id: Mapped[uuid.UUID | None] = fk("calls.id")
    __table_args__ = (Index("ix_followups_tenant_user_due", "tenant_id", "user_id", "due_at"),)


class SiteVisit(Base, TenantMixin):
    __tablename__ = "site_visits"
    lead_id: Mapped[uuid.UUID] = fk("leads.id", nullable=False, ondelete="CASCADE")
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    project_id: Mapped[uuid.UUID | None] = fk("projects.id")
    scheduled_at: Mapped[datetime] = tstz(nullable=False, index=True)
    checkin_at: Mapped[datetime | None] = tstz()
    checkin_lat: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    checkin_lng: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    checkin_photo_s3_key: Mapped[str | None] = mapped_column(String(400))
    outcome: Mapped[str | None] = mapped_column(String(60))
    outcome_note: Mapped[str | None] = mapped_column(Text)
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    followup_id: Mapped[uuid.UUID | None] = fk("followups.id")


class CommissionSlab(Base, TenantMixin):
    """rules: {"type": "flat", "amount": 5000}
             {"type": "percent", "percent": 0.5}
             {"type": "tiered", "period": "month", "tiers": [{"min": 1, "max": 3, "amount": 3000},
                                                            {"min": 4, "max": null, "percent": 0.75}]}"""
    __tablename__ = "commission_slabs"
    name: Mapped[str] = mapped_column(String(80))
    rules: Mapped[dict[str, Any]] = jsonb()
    __table_args__ = (UniqueConstraint("tenant_id", "name"),)


class Booking(Base, TenantMixin):
    __tablename__ = "bookings"
    lead_id: Mapped[uuid.UUID] = fk("leads.id", nullable=False, ondelete="CASCADE")
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    project_id: Mapped[uuid.UUID | None] = fk("projects.id")
    unit: Mapped[str | None] = mapped_column(String(80))
    booking_value: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    booked_on: Mapped[date] = mapped_column(Date, index=True)
    commission_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class Target(Base, TenantMixin):
    __tablename__ = "targets"
    scope: Mapped[TargetScope] = mapped_column(pg_enum(TargetScope))
    scope_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))  # user or team id
    period: Mapped[Period] = mapped_column(pg_enum(Period))
    metric: Mapped[str] = mapped_column(String(40))
    value: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    effective_from: Mapped[date] = mapped_column(Date)
    __table_args__ = (UniqueConstraint("tenant_id", "scope", "scope_id", "period", "metric", "effective_from"),
                      Index("ix_targets_scope", "tenant_id", "scope_id"))


class AttendanceDay(Base, TenantMixin):
    __tablename__ = "attendance_days"
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    date: Mapped[date] = mapped_column(Date, index=True)
    checkin_at: Mapped[datetime | None] = tstz()
    first_call_at: Mapped[datetime | None] = tstz()
    last_call_at: Mapped[datetime | None] = tstz()
    checkout_at: Mapped[datetime | None] = tstz()
    checkin_lat: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    checkin_lng: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    active_minutes: Mapped[int] = mapped_column(Integer, default=0)
    idle_minutes: Mapped[int] = mapped_column(Integer, default=0)
    leave_type: Mapped[str | None] = mapped_column(String(30))
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", "date"),)


class Leave(Base, TenantMixin):
    __tablename__ = "leaves"
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    date: Mapped[date] = mapped_column(Date, index=True)
    type: Mapped[str] = mapped_column(String(30), default="leave")
    note: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", "date"),)


class Holiday(Base, TenantMixin):
    __tablename__ = "holidays"
    date: Mapped[date] = mapped_column(Date, index=True)
    type: Mapped[str] = mapped_column(String(30), default="holiday")
    name: Mapped[str] = mapped_column(String(120), default="Holiday")
    __table_args__ = (UniqueConstraint("tenant_id", "date"),)
