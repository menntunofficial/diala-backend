from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.enums import AssignmentRule, FollowupType, Period, Role, SummaryLanguage, TargetScope


class UserCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    phone: str | None = Field(None, max_length=20)
    role: Literal["client_admin", "manager", "telecaller"]
    team_id: uuid.UUID | None = None
    manager_id: uuid.UUID | None = None
    work_sim_number: str | None = Field(None, max_length=20)
    work_sim_subscription_id: str | None = Field(None, max_length=64)
    language: str | None = Field(None, max_length=10)
    commission_slab_id: uuid.UUID | None = None
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "name": "Ravi Kumar", "email": "ravi@acmerealty.in", "phone": "9876543210", "role": "telecaller",
        "team_id": "1c4e...", "manager_id": "9a2b...", "work_sim_number": "+919812300001"}]})


class UserUpdateIn(BaseModel):
    name: str | None = Field(None, max_length=120)
    phone: str | None = Field(None, max_length=20)
    role: Literal["client_admin", "manager", "telecaller"] | None = None
    team_id: uuid.UUID | None = None
    manager_id: uuid.UUID | None = None
    language: str | None = Field(None, max_length=10)
    commission_slab_id: uuid.UUID | None = None


class WorkSimIn(BaseModel):
    work_sim_number: str | None = Field(None, max_length=20)
    work_sim_subscription_id: str | None = Field(None, max_length=64)
    model_config = ConfigDict(json_schema_extra={"examples": [{"work_sim_number": "+919812300001",
                                                               "work_sim_subscription_id": "2"}]})


class DeactivateIn(BaseModel):
    reassign_to: uuid.UUID = Field(description="Active user who receives the leads and follow-ups")


class TeamIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    manager_id: uuid.UUID | None = None


class LeaveIn(BaseModel):
    date: date
    type: str = Field("leave", max_length=30)
    note: str | None = Field(None, max_length=500)


class HolidayIn(BaseModel):
    date: date
    name: str = Field("Holiday", max_length=120)


class SettingsIn(BaseModel):
    """Partial update of tenant settings (client admin)."""
    timezone: str | None = None
    summary_language: SummaryLanguage | None = None
    working_hours: dict[str, Any] | None = None
    report_times: dict[str, str] | None = None
    report_channels: dict[str, list[str]] | None = None
    alert_thresholds: dict[str, Any] | None = None
    leaderboard_visible_to_telecallers: bool | None = None
    track_working_hours_only: bool | None = None
    auto_reassign: dict[str, Any] | None = None
    recording_consent_line: str | None = Field(None, max_length=500)
    default_targets: dict[str, Any] | None = None
    leaderboard_metric: str | None = None
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "working_hours": {"mon": {"start": "10:00", "end": "19:00", "off": False}},
        "alert_thresholds": {"missed_return": {"green_max_min": 10, "yellow_max_min": 45}},
        "auto_reassign": {"enabled": True, "days": 5, "rule": "round_robin"},
        "leaderboard_visible_to_telecallers": True}]})


class SuggestionIn(BaseModel):
    area: str = Field(max_length=60)
    suggestion: str = Field(min_length=3, max_length=2000)


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    location: str | None = Field(None, max_length=200)
    active: bool = True


class LookupIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    colour: Literal["green", "yellow", "red", "blue", "purple", "grey"] = "blue"
    order: int = 0
    category: str | None = Field(None, max_length=30, description="Tags only")
    is_closed: bool = False


class CustomFieldIn(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,59}$")
    label: str = Field(max_length=80)
    field_type: Literal["text", "number", "date", "select", "bool"] = "text"
    options: list[str] = []
    order: int = 0


class TargetIn(BaseModel):
    scope: TargetScope
    scope_id: uuid.UUID
    period: Period
    metric: Literal["calls_made", "connected", "talk_seconds", "followups_done_on_time", "site_visits_done",
                    "site_visits_booked", "bookings", "booking_value"]
    value: Decimal = Field(ge=0)
    effective_from: date
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "scope": "user", "scope_id": "6f1c...", "period": "day", "metric": "calls_made", "value": 120,
        "effective_from": "2026-12-01"}]})


class CommissionSlabIn(BaseModel):
    name: str = Field(max_length=80)
    rules: dict[str, Any]
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"name": "Flat 5k", "rules": {"type": "flat", "amount": 5000}},
        {"name": "Tiered", "rules": {"type": "tiered", "period": "month", "tiers": [
            {"min": 1, "max": 3, "amount": 3000}, {"min": 4, "max": None, "percent": 0.75}]}}]})


class CaptureKeyIn(BaseModel):
    name: str = Field(max_length=80)
    source: str | None = Field(None, max_length=60)
    default_project_id: uuid.UUID | None = None
    assignment_rule: AssignmentRule = AssignmentRule.round_robin
    assign_user_id: uuid.UUID | None = None


class ReportPreferenceIn(BaseModel):
    report_type: str = Field(max_length=40)
    channels: list[Literal["dashboard_inbox", "pdf", "app"]] = ["dashboard_inbox"]
    enabled: bool = True


class GrantDecisionIn(BaseModel):
    decision: Literal["approve", "reject"]


class RoleFilter(BaseModel):
    role: Role | None = None


class FollowupIn(BaseModel):
    lead_id: uuid.UUID
    type: FollowupType = FollowupType.call
    due_at: datetime
    note: str | None = Field(None, max_length=2000)
    user_id: uuid.UUID | None = None
