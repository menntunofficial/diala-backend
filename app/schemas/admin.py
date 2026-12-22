from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.enums import PaymentMode, Plan, SubscriptionStatus, SummaryLanguage


class OwnerIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    phone: str | None = Field(None, max_length=20)


class TenantCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    legal_name: str | None = Field(None, max_length=250)
    gst_number: str | None = Field(None, max_length=20)
    address: str | None = Field(None, max_length=1000)
    timezone: str = "Asia/Kolkata"
    summary_language: SummaryLanguage = SummaryLanguage.hinglish
    plan: Plan = Plan.pro
    seats_paid: int | None = Field(None, ge=0, le=10000)
    trial_days: int | None = Field(None, ge=0, le=365)
    working_hours: dict[str, Any] | None = None
    owner: OwnerIn
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "name": "Acme Realty", "legal_name": "Acme Realty Pvt Ltd", "gst_number": "27ABCDE1234F1Z5",
        "address": "Baner, Pune", "plan": "pro", "seats_paid": 10, "trial_days": 14,
        "owner": {"name": "Asha Mehta", "email": "asha@acmerealty.in", "phone": "+919812345678"}}]})


class TenantUpdateIn(BaseModel):
    name: str | None = Field(None, max_length=200)
    legal_name: str | None = Field(None, max_length=250)
    gst_number: str | None = Field(None, max_length=20)
    address: str | None = Field(None, max_length=1000)
    timezone: str | None = None
    plan: Plan | None = None
    seats_paid: int | None = Field(None, ge=0, le=10000)
    trial_ends_at: datetime | None = None
    ai_minutes_cap: int | None = Field(None, ge=0, le=100000, description="Per telecaller per month override")
    model_config = ConfigDict(json_schema_extra={"examples": [{"seats_paid": 15, "ai_minutes_cap": 3000}]})


class StatusChangeIn(BaseModel):
    reason: str | None = Field(None, max_length=500)


class SubscriptionIn(BaseModel):
    plan: Plan
    seats: int = Field(ge=0, le=10000)
    period_start: date
    period_end: date
    status: SubscriptionStatus
    amount_inr: Decimal = Field(default=Decimal(0), ge=0)
    notes: str | None = Field(None, max_length=1000)
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "plan": "pro", "seats": 10, "period_start": "2026-12-01", "period_end": "2027-02-28", "status": "active",
        "amount_inr": 29970, "notes": "Quarterly invoice INV-2026-118"}]})


class PaymentIn(BaseModel):
    amount: Decimal = Field(gt=0)
    date: date
    mode: PaymentMode
    reference: str | None = Field(None, max_length=120)
    mark_active: bool = True
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "amount": 29970, "date": "2026-12-05", "mode": "bank_transfer", "reference": "UTR123456789"}]})


class PlanUpdateIn(BaseModel):
    name: str | None = Field(None, max_length=60)
    price_per_seat_inr: Decimal | None = Field(None, ge=0)
    min_seats: int | None = Field(None, ge=1)
    trial_days: int | None = Field(None, ge=0, le=365)
    features: dict[str, Any] | None = None
    active: bool | None = None


class SuperAdminCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    support_only: bool = Field(False, description="Read-only support sub-role (tenant health only)")


class SupportAccessRequestIn(BaseModel):
    tenant_id: uuid.UUID
    reason: str = Field(min_length=5, max_length=500)
    hours: int = Field(24, ge=1, le=72)
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "tenant_id": "7b0e...", "reason": "Customer reported missing recordings for Ravi", "hours": 4}]})


class DeviceModelIn(BaseModel):
    manufacturer: str = Field(max_length=80)
    model: str = Field(max_length=80)
    recording_paths: list[str] = []
    filename_patterns: list[str] = []
    notes: str | None = None
    is_supported: bool = True


class ReleaseUploadIn(BaseModel):
    version_code: int = Field(ge=1)
    version_name: str = Field(max_length=40)


class ReleaseIn(BaseModel):
    version_code: int = Field(ge=1)
    version_name: str = Field(max_length=40)
    apk_s3_key: str = Field(max_length=300)
    min_supported: int = Field(ge=1)
    force_update: bool = False
    notes: str | None = None
    published: bool = True


class ReleaseUpdateIn(BaseModel):
    min_supported: int | None = Field(None, ge=1)
    force_update: bool | None = None
    notes: str | None = None
    published: bool | None = None


class AIModelUpdateIn(BaseModel):
    model: str | None = Field(None, max_length=80)
    temperature: Decimal | None = Field(None, ge=0, le=2)
    max_tokens: int | None = Field(None, ge=256, le=65536)
    thinking_budget: int | None = Field(None, ge=0, le=32768)
    input_price_per_m_usd: Decimal | None = Field(None, ge=0)
    audio_input_price_per_m_usd: Decimal | None = Field(None, ge=0)
    output_price_per_m_usd: Decimal | None = Field(None, ge=0)
    enabled: bool | None = None


class ResetPasswordOut(BaseModel):
    user_id: str
    email: str
    temporary_password: str
    temporary_password_expires_at: str
    note: str


Decision = Literal["approve", "reject"]
