"""System lookups seeded per tenant (section 7). Idempotent."""
from __future__ import annotations

import uuid

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models_leads import LeadStatus, Tag

LEAD_STATUSES = [
    ("New", "blue", False), ("Contacted", "blue", False), ("Interested", "green", False),
    ("Site visit scheduled", "blue", False), ("Site visit done", "green", False), ("Negotiation", "yellow", False),
    ("Booked", "green", True), ("Lost", "grey", True), ("Junk", "grey", True),
]

SYSTEM_TAGS: dict[str, list[tuple[str, str]]] = {
    "call_result": [("Connected", "green"), ("Not answered", "yellow"), ("Busy", "yellow"),
                    ("Switched off", "yellow"), ("Wrong number", "grey"), ("Callback requested", "blue"),
                    ("Short call", "yellow"), ("Missed", "red"), ("Callback not returned", "red"),
                    ("Callback returned late", "yellow")],
    "temperature": [("Hot", "red"), ("Warm", "yellow"), ("Cold", "blue")],
    "lost_reason": [("Budget", "grey"), ("Location", "grey"), ("Already bought", "grey"),
                    ("Not interested", "grey"), ("Not reachable", "grey"), ("Fake lead", "grey")],
    "source": [("Facebook", "blue"), ("Google", "blue"), ("99acres", "blue"), ("MagicBricks", "blue"),
               ("Housing", "blue"), ("Website", "blue"), ("Referral", "blue"), ("Walk-in", "blue"),
               ("Incoming call", "blue"), ("Outgoing call", "blue"), ("WhatsApp", "blue")],
    "followup": [("Due today", "yellow"), ("Overdue", "red"), ("Done on time", "green"), ("Done late", "yellow")],
    "wa_message": [("Sent", "blue"), ("Delivered", "blue"), ("Read", "green"), ("Replied", "green"),
                   ("Awaiting reply", "yellow"), ("Failed", "red"), ("Opted out", "grey")],
    "recording": [("Uploaded", "green"), ("Pending", "yellow"), ("Missing", "red")],
    "employee": [("Active", "green"), ("Idle", "yellow"), ("On break", "yellow"), ("Offline", "red"),
                 ("Device issue", "red"), ("On leave", "grey")],
    "client_health": [("Healthy", "green"), ("Low usage", "yellow"), ("Payment due", "red"),
                      ("Device issues", "red")],
    "shared": [("Shared", "yellow")],
}

CALL_RESULT_TAGS = {n for n, _ in SYSTEM_TAGS["call_result"]}
LOST_REASONS = {n for n, _ in SYSTEM_TAGS["lost_reason"]}
TEMPERATURES = {"hot", "warm", "cold"}


async def seed_tenant_lookups(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    rows = [{"id": uuid.uuid4(), "tenant_id": tenant_id, "system": True, "name": n, "colour": c, "order": i,
             "is_closed": closed} for i, (n, c, closed) in enumerate(LEAD_STATUSES)]
    await db.execute(insert(LeadStatus).values(rows).on_conflict_do_nothing(
        index_elements=["tenant_id", "name"]))
    tag_rows = []
    for cat, items in SYSTEM_TAGS.items():
        for i, (n, c) in enumerate(items):
            tag_rows.append({"id": uuid.uuid4(), "tenant_id": tenant_id, "system": True, "category": cat,
                             "name": n, "colour": c, "order": i})
    await db.execute(insert(Tag).values(tag_rows).on_conflict_do_nothing(
        index_elements=["tenant_id", "category", "name"]))
