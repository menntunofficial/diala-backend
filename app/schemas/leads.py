from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.enums import AssignmentRule, SharedDecision


class LeadCreateIn(BaseModel):
    name: str | None = Field(None, max_length=160)
    phone: str = Field(min_length=6, max_length=20)
    alt_phone: str | None = Field(None, max_length=20)
    email: str | None = Field(None, max_length=254)
    source: str | None = Field(None, max_length=60)
    campaign: str | None = Field(None, max_length=120)
    project_id: uuid.UUID | None = None
    budget_min: Decimal | None = Field(None, ge=0)
    budget_max: Decimal | None = Field(None, ge=0)
    bhk: str | None = Field(None, max_length=20)
    purpose: str | None = Field(None, max_length=40)
    location_pref: str | None = Field(None, max_length=200)
    temperature: Literal["hot", "warm", "cold"] | None = None
    custom: dict[str, Any] | None = None
    owner_id: uuid.UUID | None = Field(None, description="Assign to this user; default by round robin")
    assignment_rule: AssignmentRule | None = None
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "name": "Rahul Sharma", "phone": "98765 43210", "source": "99acres", "campaign": "Diwali offer",
        "budget_min": 6500000, "budget_max": 8000000, "bhk": "2", "location_pref": "Wakad"}]})


class LeadUpdateIn(BaseModel):
    name: str | None = Field(None, max_length=160)
    alt_phone: str | None = Field(None, max_length=20)
    email: str | None = Field(None, max_length=254)
    source: str | None = Field(None, max_length=60)
    campaign: str | None = Field(None, max_length=120)
    project_id: uuid.UUID | None = None
    budget_min: Decimal | None = Field(None, ge=0)
    budget_max: Decimal | None = Field(None, ge=0)
    bhk: str | None = Field(None, max_length=20)
    purpose: str | None = Field(None, max_length=40)
    location_pref: str | None = Field(None, max_length=200)
    status: str | None = Field(None, max_length=60)
    temperature: Literal["hot", "warm", "cold"] | None = None
    lost_reason: str | None = Field(None, max_length=60)
    custom: dict[str, Any] | None = None
    opted_out: bool | None = None
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"status": "Interested", "temperature": "hot"}, {"status": "Lost", "lost_reason": "Budget"}]})


class BulkAssignIn(BaseModel):
    lead_ids: list[uuid.UUID] = Field(min_length=1, max_length=5000)
    user_id: uuid.UUID | None = None
    rule: Literal["round_robin"] | None = None
    model_config = ConfigDict(json_schema_extra={"examples": [{"lead_ids": ["5d1f..."], "user_id": "6f1c..."},
                                                              {"lead_ids": ["5d1f...", "7a2e..."],
                                                               "rule": "round_robin"}]})


class ArchiveIn(BaseModel):
    lead_ids: list[uuid.UUID] = Field(min_length=1, max_length=5000)
    archived: bool = True


class SharedDecisionIn(BaseModel):
    decision: Literal["keep", "handover", "co_own"]

    def value(self) -> SharedDecision:
        return SharedDecision(self.decision)


class NoteIn(BaseModel):
    lead_id: uuid.UUID | None = None
    call_id: uuid.UUID | None = None
    body: str = Field(min_length=1, max_length=5000)
    mentions: list[uuid.UUID] = Field(default_factory=list, description="User ids @mentioned")
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "lead_id": "5d1f...", "body": "@Ravi customer wants a weekend site visit", "mentions": ["6f1c..."]}]})


class CapturePayload(BaseModel):
    """Documented lead-capture JSON (websites, 99acres, MagicBricks, Housing, form tools)."""
    event_id: str | None = Field(None, max_length=200, description="Your unique id for this lead; retries with "
                                                                   "the same id are ignored")
    name: str | None = Field(None, max_length=160)
    phone: str = Field(min_length=6, max_length=20)
    email: str | None = Field(None, max_length=254)
    source: str | None = Field(None, max_length=60)
    campaign: str | None = Field(None, max_length=120)
    project: str | None = Field(None, max_length=160)
    budget: str | None = Field(None, max_length=60, description="e.g. '65 lakh', '1.2 crore' or a number")
    bhk: str | None = Field(None, max_length=20)
    message: str | None = Field(None, max_length=2000)
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "event_id": "99a-55120931", "name": "Priya Nair", "phone": "+91 98200 12345", "email": "priya@example.com",
        "source": "99acres", "campaign": "Wakad 2BHK", "project": "Skyline Towers", "budget": "75 lakh",
        "bhk": "2", "message": "Please call after 6 pm"}]})
