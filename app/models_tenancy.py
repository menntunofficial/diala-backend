"""Tenants, plans, subscriptions, users, teams, auth tokens, devices."""
from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (Boolean, CheckConstraint, Date, ForeignKey, Index, Integer, Numeric, String, Text,
                        UniqueConstraint, func, text)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.enums import (ConsentType, DeviceStatus, PaymentMode, Plan, RequestStatus, Role, SubscriptionStatus,
                       SummaryLanguage, TenantStatus, UserStatus)
from app.models_base import Base, IdMixin, TenantMixin, fk, jsonb, pg_enum, tstz


class Tenant(Base, IdMixin):
    __tablename__ = "tenants"
    name: Mapped[str] = mapped_column(String(200))
    legal_name: Mapped[str | None] = mapped_column(String(250))
    gst_number: Mapped[str | None] = mapped_column(String(20))
    address: Mapped[str | None] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(String(64), server_default="Asia/Kolkata", default="Asia/Kolkata")
    summary_language: Mapped[SummaryLanguage] = mapped_column(pg_enum(SummaryLanguage), default=SummaryLanguage.hinglish,
                                                              server_default="hinglish")
    working_hours: Mapped[dict[str, Any]] = jsonb()
    plan: Mapped[Plan] = mapped_column(pg_enum(Plan), default=Plan.pro, server_default="pro")
    seats_paid: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    trial_ends_at: Mapped[datetime | None] = tstz()
    renewal_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[TenantStatus] = mapped_column(pg_enum(TenantStatus), default=TenantStatus.trial,
                                                 server_default="trial", index=True)
    health_tag: Mapped[str | None] = mapped_column(String(40), index=True)
    settings: Mapped[dict[str, Any]] = jsonb()
    ai_minutes_cap: Mapped[int | None] = mapped_column(Integer)  # per telecaller / month override
    exit_requested_at: Mapped[datetime | None] = tstz()
    exit_delete_after: Mapped[datetime | None] = tstz()
    owner_phone: Mapped[str | None] = mapped_column(String(20))


class PlanConfig(Base, IdMixin):
    """Plans and prices (super-admin editable)."""
    __tablename__ = "plans"
    code: Mapped[Plan] = mapped_column(pg_enum(Plan), unique=True)
    name: Mapped[str] = mapped_column(String(60))
    price_per_seat_inr: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    min_seats: Mapped[int] = mapped_column(Integer, default=1)
    trial_days: Mapped[int] = mapped_column(Integer, default=14)
    features: Mapped[dict[str, Any]] = jsonb()
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")


class Subscription(Base, TenantMixin):
    __tablename__ = "subscriptions"
    plan: Mapped[Plan] = mapped_column(pg_enum(Plan))
    seats: Mapped[int] = mapped_column(Integer)
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date, index=True)
    amount_inr: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    status: Mapped[SubscriptionStatus] = mapped_column(pg_enum(SubscriptionStatus), index=True)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", index=True)
    notes: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (Index("uq_subscriptions_current", "tenant_id", unique=True,
                            postgresql_where=text("is_current")),)


class PaymentReceived(Base, TenantMixin):
    __tablename__ = "payments_received"
    subscription_id: Mapped[uuid.UUID | None] = fk("subscriptions.id")
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    date: Mapped[date] = mapped_column(Date)
    mode: Mapped[PaymentMode] = mapped_column(pg_enum(PaymentMode))
    reference: Mapped[str | None] = mapped_column(String(120))
    recorded_by: Mapped[uuid.UUID | None] = fk("users.id")


class Team(Base, TenantMixin):
    __tablename__ = "teams"
    name: Mapped[str] = mapped_column(String(120))
    manager_id: Mapped[uuid.UUID | None] = fk("users.id", use_alter=True)
    __table_args__ = (UniqueConstraint("tenant_id", "name"),)


class User(Base, IdMixin):
    __tablename__ = "users"
    __rls__ = True  # tenant_id nullable (super admins are platform users)
    tenant_id: Mapped[uuid.UUID | None] = fk("tenants.id", ondelete="CASCADE")
    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(254))
    phone: Mapped[str | None] = mapped_column(String(20))
    role: Mapped[Role] = mapped_column(pg_enum(Role), index=True)
    sub_role: Mapped[str | None] = mapped_column(String(20))  # 'support' for read-only super admin
    team_id: Mapped[uuid.UUID | None] = fk("teams.id")
    manager_id: Mapped[uuid.UUID | None] = fk("users.id")
    status: Mapped[UserStatus] = mapped_column(pg_enum(UserStatus), default=UserStatus.active,
                                               server_default="active", index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    temp_password_expires_at: Mapped[datetime | None] = tstz()
    password_changed_at: Mapped[datetime | None] = tstz()
    totp_secret: Mapped[str | None] = mapped_column(String(255))  # AES-GCM encrypted
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    backup_codes: Mapped[list[Any]] = jsonb(list)  # hashed
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = tstz()
    last_login_at: Mapped[datetime | None] = tstz()
    work_sim_number: Mapped[str | None] = mapped_column(String(20))
    work_sim_subscription_id: Mapped[str | None] = mapped_column(String(64))
    commission_slab_id: Mapped[uuid.UUID | None] = fk("commission_slabs.id", use_alter=True)
    language: Mapped[str | None] = mapped_column(String(10))
    created_by: Mapped[uuid.UUID | None] = fk("users.id")
    deactivated_at: Mapped[datetime | None] = tstz()
    __table_args__ = (
        Index("uq_users_email_lower", func.lower(text("email")), unique=True),
        CheckConstraint("(role = 'super_admin') = (tenant_id IS NULL)", name="super_admin_no_tenant"),
        Index("ix_users_tenant_role_status", "tenant_id", "role", "status"),
    )


class RefreshToken(Base, IdMixin):
    __tablename__ = "refresh_tokens"
    __rls__ = True
    tenant_id: Mapped[uuid.UUID | None] = fk("tenants.id", ondelete="CASCADE")
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    family_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    client: Mapped[str] = mapped_column(String(10))  # web | app
    device_id: Mapped[str | None] = mapped_column(String(128))
    expires_at: Mapped[datetime] = tstz(nullable=False)
    idle_ttl_seconds: Mapped[int] = mapped_column(Integer)
    used_at: Mapped[datetime | None] = tstz()
    revoked_at: Mapped[datetime | None] = tstz()
    ip: Mapped[str | None] = mapped_column(String(64))


class Device(Base, TenantMixin):
    __tablename__ = "devices"
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    device_id: Mapped[str] = mapped_column(String(128))
    model: Mapped[str | None] = mapped_column(String(80))
    manufacturer: Mapped[str | None] = mapped_column(String(80))
    android_version: Mapped[str | None] = mapped_column(String(20))
    app_version: Mapped[int | None] = mapped_column(Integer)
    permissions: Mapped[dict[str, Any]] = jsonb()
    recorder_enabled: Mapped[bool | None] = mapped_column(Boolean)
    battery_optimisation_off: Mapped[bool | None] = mapped_column(Boolean)
    autostart_ok: Mapped[bool | None] = mapped_column(Boolean)
    storage_free_mb: Mapped[int | None] = mapped_column(Integer)
    network: Mapped[str | None] = mapped_column(String(20))
    last_heartbeat_at: Mapped[datetime | None] = tstz(index=True)
    last_sync_at: Mapped[datetime | None] = tstz()
    recordings_pending: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    capture_rate_7d: Mapped[float | None] = mapped_column(Numeric(5, 2))
    status: Mapped[DeviceStatus] = mapped_column(pg_enum(DeviceStatus), index=True)
    setup_passed_at: Mapped[datetime | None] = tstz()
    setup_result: Mapped[dict[str, Any]] = jsonb()
    tamper_flags: Mapped[list[Any]] = jsonb(list)
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", "device_id"),
                      Index("uq_devices_active_user", "user_id", unique=True,
                            postgresql_where=text("status = 'active'")))


class DeviceChangeRequest(Base, TenantMixin):
    __tablename__ = "device_change_requests"
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    old_device_id: Mapped[str | None] = mapped_column(String(128))
    new_device_id: Mapped[str] = mapped_column(String(128))
    new_device_info: Mapped[dict[str, Any]] = jsonb()
    status: Mapped[RequestStatus] = mapped_column(pg_enum(RequestStatus), index=True)
    decided_by: Mapped[uuid.UUID | None] = fk("users.id")
    decided_at: Mapped[datetime | None] = tstz()
    __table_args__ = (Index("uq_dcr_pending", "user_id", "new_device_id", unique=True,
                            postgresql_where=text("status = 'pending'")),)


class SupportedDeviceModel(Base, IdMixin):
    __tablename__ = "supported_device_models"
    manufacturer: Mapped[str] = mapped_column(String(80))
    model: Mapped[str] = mapped_column(String(80))
    recording_paths: Mapped[list[Any]] = jsonb(list)
    filename_patterns: Mapped[list[Any]] = jsonb(list)
    notes: Mapped[str | None] = mapped_column(Text)
    is_supported: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    __table_args__ = (UniqueConstraint("manufacturer", "model"),)


class Consent(Base, TenantMixin):
    __tablename__ = "consents"
    user_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    consent_type: Mapped[ConsentType] = mapped_column(pg_enum(ConsentType))
    text_version: Mapped[str] = mapped_column(String(20))
    accepted_at: Mapped[datetime] = tstz(nullable=False)
    device_id: Mapped[str | None] = mapped_column(String(128))
    __table_args__ = (UniqueConstraint("user_id", "consent_type", "text_version"),)


class SupportAccessGrant(Base, TenantMixin):
    __tablename__ = "support_access_grants"
    granted_by: Mapped[uuid.UUID | None] = fk("users.id")
    super_admin_id: Mapped[uuid.UUID] = fk("users.id", nullable=False, ondelete="CASCADE")
    starts_at: Mapped[datetime | None] = tstz()
    ends_at: Mapped[datetime | None] = tstz(index=True)
    reason: Mapped[str] = mapped_column(Text)
    requested_hours: Mapped[int] = mapped_column(Integer, default=24, server_default="24")
    status: Mapped[RequestStatus] = mapped_column(pg_enum(RequestStatus), index=True)
    revoked_at: Mapped[datetime | None] = tstz()


class AppRelease(Base, IdMixin):
    __tablename__ = "app_releases"
    version_code: Mapped[int] = mapped_column(Integer, unique=True)
    version_name: Mapped[str] = mapped_column(String(40))
    apk_s3_key: Mapped[str] = mapped_column(String(300))
    min_supported: Mapped[int] = mapped_column(Integer)
    force_update: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    notes: Mapped[str | None] = mapped_column(Text)
    published: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
