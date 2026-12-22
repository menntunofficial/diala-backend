"""WhatsApp tables. Created in the first migration so the later WhatsApp build
needs no schema rework; no endpoint or job in this build uses them
(``WHATSAPP_ENABLED=false``). See docs/WHATSAPP_READINESS.md."""
from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Date, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.enums import (WaDirection, WaMessageStatus, WaMessageType, WaPermissionStatus, WaPricingCategory,
                       WaRoutingRule, WaTemplateStatus, WaVerificationStatus)
from app.models_base import Base, IdMixin, TenantMixin, fk, jsonb, pg_enum, tstz


class WhatsappAccount(Base, TenantMixin):
    __tablename__ = "whatsapp_accounts"
    business_id: Mapped[str] = mapped_column(String(64))
    waba_id: Mapped[str] = mapped_column(String(64), index=True)
    business_token: Mapped[str | None] = mapped_column(Text)  # AES-GCM encrypted
    token_expires_at: Mapped[datetime | None] = tstz()
    verification_status: Mapped[WaVerificationStatus] = mapped_column(pg_enum(WaVerificationStatus))
    connected_at: Mapped[datetime | None] = tstz()
    connected_by: Mapped[uuid.UUID | None] = fk("users.id")
    __table_args__ = (UniqueConstraint("tenant_id", "waba_id"),)


class WhatsappNumber(Base, TenantMixin):
    __tablename__ = "whatsapp_numbers"
    whatsapp_account_id: Mapped[uuid.UUID] = fk("whatsapp_accounts.id", nullable=False, ondelete="CASCADE")
    phone_number_id: Mapped[str] = mapped_column(String(64), unique=True)
    display_phone: Mapped[str] = mapped_column(String(20))
    display_name: Mapped[str | None] = mapped_column(String(120))
    verified_name: Mapped[str | None] = mapped_column(String(120))
    quality_rating: Mapped[str | None] = mapped_column(String(20))
    messaging_limit: Mapped[str | None] = mapped_column(String(30))
    calling_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    routing_rule: Mapped[WaRoutingRule] = mapped_column(pg_enum(WaRoutingRule))
    routing_user_id: Mapped[uuid.UUID | None] = fk("users.id")
    project_id: Mapped[uuid.UUID | None] = fk("projects.id")
    status: Mapped[str] = mapped_column(String(20), default="pending")


class WhatsappTemplate(Base, TenantMixin):
    __tablename__ = "whatsapp_templates"
    waba_id: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(120))
    language: Mapped[str] = mapped_column(String(10))
    category: Mapped[WaPricingCategory] = mapped_column(pg_enum(WaPricingCategory))
    status: Mapped[WaTemplateStatus] = mapped_column(pg_enum(WaTemplateStatus))
    components: Mapped[list[Any]] = jsonb(list)
    last_synced_at: Mapped[datetime | None] = tstz()
    __table_args__ = (UniqueConstraint("tenant_id", "waba_id", "name", "language"),)


class WhatsappMessage(Base, TenantMixin):
    __tablename__ = "whatsapp_messages"
    lead_id: Mapped[uuid.UUID | None] = fk("leads.id", ondelete="CASCADE")
    user_id: Mapped[uuid.UUID | None] = fk("users.id")
    whatsapp_number_id: Mapped[uuid.UUID | None] = fk("whatsapp_numbers.id")
    wa_message_id: Mapped[str] = mapped_column(String(128), unique=True)
    direction: Mapped[WaDirection] = mapped_column(pg_enum(WaDirection))
    type: Mapped[WaMessageType] = mapped_column(pg_enum(WaMessageType))
    template_name: Mapped[str | None] = mapped_column(String(120))
    body: Mapped[str | None] = mapped_column(Text)
    media_s3_key: Mapped[str | None] = mapped_column(String(400))
    status: Mapped[WaMessageStatus] = mapped_column(pg_enum(WaMessageStatus), index=True)
    sent_at: Mapped[datetime | None] = tstz(index=True)
    delivered_at: Mapped[datetime | None] = tstz()
    read_at: Mapped[datetime | None] = tstz()
    failed_reason: Mapped[str | None] = mapped_column(Text)
    replied_at: Mapped[datetime | None] = tstz()
    pricing_category: Mapped[WaPricingCategory | None] = mapped_column(pg_enum(WaPricingCategory))
    billable: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    cost_inr: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=0)


class WhatsappConversationWindow(Base, TenantMixin):
    __tablename__ = "whatsapp_conversations_window"
    lead_id: Mapped[uuid.UUID] = fk("leads.id", nullable=False, ondelete="CASCADE")
    whatsapp_number_id: Mapped[uuid.UUID] = fk("whatsapp_numbers.id", nullable=False, ondelete="CASCADE")
    window_expires_at: Mapped[datetime] = tstz(nullable=False)
    __table_args__ = (UniqueConstraint("lead_id", "whatsapp_number_id"),)


class WhatsappCall(Base, TenantMixin):
    __tablename__ = "whatsapp_calls"
    call_id: Mapped[uuid.UUID] = fk("calls.id", nullable=False, ondelete="CASCADE")
    whatsapp_number_id: Mapped[uuid.UUID | None] = fk("whatsapp_numbers.id")
    wa_call_id: Mapped[str] = mapped_column(String(128), unique=True)
    direction: Mapped[WaDirection] = mapped_column(pg_enum(WaDirection))
    permission_status: Mapped[WaPermissionStatus] = mapped_column(pg_enum(WaPermissionStatus))
    gateway_session_id: Mapped[str | None] = mapped_column(String(128))
    billable_seconds: Mapped[int] = mapped_column(Integer, default=0)
    cost_inr: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=0)
    end_reason: Mapped[str | None] = mapped_column(String(60))


class WaCallPermission(Base, TenantMixin):
    __tablename__ = "wa_call_permissions"
    lead_id: Mapped[uuid.UUID] = fk("leads.id", nullable=False, ondelete="CASCADE")
    whatsapp_number_id: Mapped[uuid.UUID] = fk("whatsapp_numbers.id", nullable=False, ondelete="CASCADE")
    status: Mapped[WaPermissionStatus] = mapped_column(pg_enum(WaPermissionStatus))
    requests_sent: Mapped[int] = mapped_column(Integer, default=0)
    last_requested_at: Mapped[datetime | None] = tstz()
    granted_at: Mapped[datetime | None] = tstz()
    expires_at: Mapped[datetime | None] = tstz()
    __table_args__ = (UniqueConstraint("lead_id", "whatsapp_number_id"),)


class WaCallRateCard(Base, IdMixin):
    __tablename__ = "wa_call_rate_card"
    country: Mapped[str] = mapped_column(String(2))
    rate_per_min_inr: Mapped[Decimal] = mapped_column(Numeric(10, 4))
    effective_from: Mapped[date] = mapped_column(Date)
    __table_args__ = (UniqueConstraint("country", "effective_from"),)


class WaRateCard(Base, IdMixin):
    __tablename__ = "wa_rate_card"
    country: Mapped[str] = mapped_column(String(2))
    category: Mapped[WaPricingCategory] = mapped_column(pg_enum(WaPricingCategory))
    rate_inr: Mapped[Decimal] = mapped_column(Numeric(10, 4))
    effective_from: Mapped[date] = mapped_column(Date)
    __table_args__ = (UniqueConstraint("country", "category", "effective_from"),)


class WaUsageLedger(Base, TenantMixin):
    __tablename__ = "wa_usage_ledger"
    whatsapp_number_id: Mapped[uuid.UUID | None] = fk("whatsapp_numbers.id")
    source: Mapped[str] = mapped_column(String(10))  # message | call
    pricing_category: Mapped[WaPricingCategory] = mapped_column(pg_enum(WaPricingCategory))
    billable: Mapped[bool] = mapped_column(Boolean, default=True)
    estimated_cost_inr: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=0)
    occurred_at: Mapped[datetime] = tstz(nullable=False, index=True)
