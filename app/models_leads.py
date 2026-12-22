"""Leads, lookup lists, timeline, notes, shared customers, imports/exports."""
from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Index, Integer, Numeric, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.enums import AssignmentRule, Channel, CreatedVia, JobStatus, MediaType, OwnerRole, SharedDecision
from app.models_base import Base, TenantMixin, fk, jsonb, pg_enum, tstz


class Project(Base, TenantMixin):
    __tablename__ = "projects"
    name: Mapped[str] = mapped_column(String(160))
    location: Mapped[str | None] = mapped_column(String(200))
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    __table_args__ = (UniqueConstraint("tenant_id", "name"),)


class LeadStatus(Base, TenantMixin):
    __tablename__ = "lead_statuses"
    system: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    name: Mapped[str] = mapped_column(String(60))
    colour: Mapped[str] = mapped_column(String(12), default="blue")
    order: Mapped[int] = mapped_column(Integer, default=0)
    is_closed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    __table_args__ = (UniqueConstraint("tenant_id", "name"),)


class Tag(Base, TenantMixin):
    __tablename__ = "tags"
    system: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    category: Mapped[str] = mapped_column(String(30), index=True)
    name: Mapped[str] = mapped_column(String(60))
    colour: Mapped[str] = mapped_column(String(12), default="grey")
    order: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("tenant_id", "category", "name"),)


class CustomField(Base, TenantMixin):
    __tablename__ = "custom_fields"
    system: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    name: Mapped[str] = mapped_column(String(60))  # key used in leads.custom
    label: Mapped[str] = mapped_column(String(80))
    field_type: Mapped[str] = mapped_column(String(20), default="text")  # text|number|date|select|bool
    options: Mapped[list[Any]] = jsonb(list)
    colour: Mapped[str | None] = mapped_column(String(12))
    order: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("tenant_id", "name"),)


class Lead(Base, TenantMixin):
    __tablename__ = "leads"
    name: Mapped[str | None] = mapped_column(String(160))
    phone: Mapped[str] = mapped_column(String(20))
    alt_phone: Mapped[str | None] = mapped_column(String(20), index=True)
    email: Mapped[str | None] = mapped_column(String(254))
    source: Mapped[str | None] = mapped_column(String(60), index=True)
    campaign: Mapped[str | None] = mapped_column(String(120))
    project_id: Mapped[uuid.UUID | None] = fk("projects.id")
    budget_min: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    budget_max: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    bhk: Mapped[str | None] = mapped_column(String(20))
    purpose: Mapped[str | None] = mapped_column(String(40))
    location_pref: Mapped[str | None] = mapped_column(String(200))
    owner_id: Mapped[uuid.UUID | None] = fk("users.id")
    status: Mapped[str] = mapped_column(String(60), default="New", server_default="New", index=True)
    temperature: Mapped[str | None] = mapped_column(String(10), index=True)
    lost_reason: Mapped[str | None] = mapped_column(String(60))
    custom: Mapped[dict[str, Any]] = jsonb()
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_via: Mapped[CreatedVia] = mapped_column(pg_enum(CreatedVia), default=CreatedVia.manual)
    first_contact_at: Mapped[datetime | None] = tstz()
    last_contact_at: Mapped[datetime | None] = tstz(index=True)
    next_followup_at: Mapped[datetime | None] = tstz(index=True)
    is_shared: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    archived: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", index=True)
    hot_flag: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # AI purple flag
    best_time_to_call: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    source_history: Mapped[list[Any]] = jsonb(list)
    reassign_warned_at: Mapped[datetime | None] = tstz()
    assigned_at: Mapped[datetime | None] = tstz()
    in_working_hours: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    first_outgoing_call_at: Mapped[datetime | None] = tstz()
    __table_args__ = (
        UniqueConstraint("tenant_id", "phone"),
        Index("ix_leads_tenant_created", "tenant_id", "created_at"),
        Index("ix_leads_tenant_owner_status", "tenant_id", "owner_id", "status"),
        Index("ix_leads_name_trgm", "name", postgresql_using="gin", postgresql_ops={"name": "gin_trgm_ops"}),
    )


class LeadOwner(Base, TenantMixin):
    __tablename__ = "lead_owners"
    lead_id: Mapped[uuid.UUID] = fk("leads.id", nullable=False, ondelete="CASCADE")
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    role: Mapped[OwnerRole] = mapped_column(pg_enum(OwnerRole))
    __table_args__ = (UniqueConstraint("lead_id", "user_id"),)


class LeadEvent(Base, TenantMixin):
    """Lead timeline. ``type`` is free text so later channels (WhatsApp) can add
    item types without a migration: call, note, followup, site_visit, booking,
    owner_change, shared, status_change, merge, import, whatsapp_message, ..."""
    __tablename__ = "lead_events"
    lead_id: Mapped[uuid.UUID] = fk("leads.id", nullable=False, ondelete="CASCADE")
    type: Mapped[str] = mapped_column(String(40), index=True)
    actor_id: Mapped[uuid.UUID | None] = fk("users.id")
    ref_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    payload: Mapped[dict[str, Any]] = jsonb()
    occurred_at: Mapped[datetime] = tstz(nullable=False, index=True)
    __table_args__ = (Index("ix_lead_events_lead_time", "lead_id", "occurred_at"),)


class Note(Base, TenantMixin):
    __tablename__ = "notes"
    lead_id: Mapped[uuid.UUID | None] = fk("leads.id", ondelete="CASCADE")
    call_id: Mapped[uuid.UUID | None] = fk("calls.id", ondelete="CASCADE")
    author_id: Mapped[uuid.UUID | None] = fk("users.id")
    body: Mapped[str] = mapped_column(Text)
    mentions: Mapped[list[Any]] = jsonb(list)


class SharedCustomerEvent(Base, TenantMixin):
    __tablename__ = "shared_customer_events"
    lead_id: Mapped[uuid.UUID] = fk("leads.id", nullable=False, ondelete="CASCADE")
    original_owner_id: Mapped[uuid.UUID | None] = fk("users.id")
    other_user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    channel: Mapped[Channel] = mapped_column(pg_enum(Channel))
    first_touch_at: Mapped[datetime] = tstz(nullable=False)
    occurred_at: Mapped[datetime] = tstz(nullable=False, index=True)
    touches: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    decision: Mapped[SharedDecision] = mapped_column(pg_enum(SharedDecision), index=True)
    decided_by: Mapped[uuid.UUID | None] = fk("users.id")
    decided_at: Mapped[datetime | None] = tstz()
    __table_args__ = (Index("uq_shared_pending", "lead_id", "other_user_id", unique=True,
                            postgresql_where=text("decision = 'pending'")),)


class LeadCaptureKey(Base, TenantMixin):
    __tablename__ = "lead_capture_keys"
    name: Mapped[str] = mapped_column(String(80))
    key_prefix: Mapped[str] = mapped_column(String(16), unique=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    source: Mapped[str | None] = mapped_column(String(60))
    default_project_id: Mapped[uuid.UUID | None] = fk("projects.id")
    assignment_rule: Mapped[AssignmentRule] = mapped_column(pg_enum(AssignmentRule))
    assign_user_id: Mapped[uuid.UUID | None] = fk("users.id")
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    last_used_at: Mapped[datetime | None] = tstz()


class ImportJob(Base, TenantMixin):
    __tablename__ = "import_jobs"
    requested_by: Mapped[uuid.UUID | None] = fk("users.id")
    type: Mapped[str] = mapped_column(String(30), default="leads")
    status: Mapped[JobStatus] = mapped_column(pg_enum(JobStatus), index=True)
    file_s3_key: Mapped[str | None] = mapped_column(String(400))
    result_s3_key: Mapped[str | None] = mapped_column(String(400))
    options: Mapped[dict[str, Any]] = jsonb()
    row_counts: Mapped[dict[str, Any]] = jsonb()
    errors: Mapped[list[Any]] = jsonb(list)
    finished_at: Mapped[datetime | None] = tstz()


class ExportJob(Base, TenantMixin):
    __tablename__ = "export_jobs"
    requested_by: Mapped[uuid.UUID | None] = fk("users.id")
    type: Mapped[str] = mapped_column(String(40))
    format: Mapped[str] = mapped_column(String(8), default="xlsx")
    params: Mapped[dict[str, Any]] = jsonb()
    status: Mapped[JobStatus] = mapped_column(pg_enum(JobStatus), index=True)
    file_s3_key: Mapped[str | None] = mapped_column(String(400))
    result_s3_key: Mapped[str | None] = mapped_column(String(400))
    row_counts: Mapped[dict[str, Any]] = jsonb()
    errors: Mapped[list[Any]] = jsonb(list)
    finished_at: Mapped[datetime | None] = tstz()


class MediaLibraryItem(Base, TenantMixin):
    __tablename__ = "media_library_items"
    title: Mapped[str] = mapped_column(String(160))
    type: Mapped[MediaType] = mapped_column(pg_enum(MediaType))
    project_id: Mapped[uuid.UUID | None] = fk("projects.id")
    s3_key: Mapped[str] = mapped_column(String(400))
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    uploaded_by: Mapped[uuid.UUID | None] = fk("users.id")
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
