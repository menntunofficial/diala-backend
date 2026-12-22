"""Shared customers (section 10.2).

When telecaller B calls / is called by / (later) messages a lead owned by A:
``is_shared`` is set, a pending ``shared_customer_events`` row is upserted
(touch count, latest touch), A, B and their managers get a yellow alert and
an inbox item. A customer coming back after 60+ days of silence is flagged
to the original owner (inbox + My Day banner). The decision endpoint keeps
ownership, hands it over or makes B a co-owner, and logs ``lead_events``.
Channel-agnostic so WhatsApp can reuse it.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import Channel, OwnerRole, SharedDecision, Severity
from app.errors import ApiError
from app.models_leads import Lead, LeadOwner, SharedCustomerEvent
from app.models_tenancy import User
from app.services import alerts, inbox
from app.services.assignment import add_event, change_owner
from app.utils.time import utcnow

RETURNING_AFTER_DAYS = 60


async def _owners(db: AsyncSession, lead_id: uuid.UUID) -> set[uuid.UUID]:
    return set((await db.execute(select(LeadOwner.user_id).where(LeadOwner.lead_id == lead_id))).scalars())


async def touch(db: AsyncSession, lead: Lead, user_id: uuid.UUID, channel: Channel, at: datetime) -> bool:
    """Record that ``user_id`` touched ``lead``. Returns True if it is a shared touch."""
    if lead.owner_id is None or lead.owner_id == user_id:
        return False
    if user_id in await _owners(db, lead.id):
        return False
    existing = (await db.execute(select(SharedCustomerEvent).where(
        SharedCustomerEvent.lead_id == lead.id, SharedCustomerEvent.other_user_id == user_id,
        SharedCustomerEvent.decision == SharedDecision.pending))).scalars().first()
    lead.is_shared = True
    if existing is not None:
        existing.touches += 1
        existing.occurred_at = max(existing.occurred_at, at)
        return True
    await db.execute(insert(SharedCustomerEvent).values(
        id=uuid.uuid4(), tenant_id=lead.tenant_id, lead_id=lead.id, original_owner_id=lead.owner_id,
        other_user_id=user_id, channel=channel, first_touch_at=at, occurred_at=at, touches=1,
        decision=SharedDecision.pending).on_conflict_do_nothing())
    users = {u.id: u for u in (await db.execute(select(User).where(User.id.in_([lead.owner_id, user_id])))).scalars()}
    a, b = users.get(lead.owner_id), users.get(user_id)
    name = lead.name or lead.phone
    msg = (f"Diala noticed {b.name if b else 'another telecaller'} is talking to {name}, "
           f"who belongs to {a.name if a else 'another telecaller'}.")
    reason = "Same customer handled by two telecallers"
    for uid in {lead.owner_id, user_id}:
        await alerts.raise_alert(db, lead.tenant_id, "shared_customer", Severity.yellow, msg, reason,
                                 f"shared:{lead.id}:{user_id}:{uid}", user_id=uid, lead_id=lead.id)
    managers = {u.manager_id for u in users.values() if u.manager_id}
    await inbox.push_many(db, lead.tenant_id, [lead.owner_id, user_id, *managers], "shared_customer", msg,
                          {"lead_id": str(lead.id), "owner_id": str(lead.owner_id), "other_user_id": str(user_id),
                           "channel": channel.value}, dedupe_prefix=f"shared:{lead.id}:{user_id}")
    await add_event(db, lead.tenant_id, lead.id, "shared", user_id,
                    {"owner_id": str(lead.owner_id), "other_user_id": str(user_id), "channel": channel.value}, at=at)
    return True


async def returning_customer(db: AsyncSession, lead: Lead, at: datetime) -> None:
    if lead.owner_id and lead.last_contact_at and at - lead.last_contact_at > timedelta(days=RETURNING_AFTER_DAYS):
        days = (at - lead.last_contact_at).days
        await inbox.push(db, lead.tenant_id, lead.owner_id, "returning_customer",
                         f"Diala noticed {lead.name or lead.phone} called back after {days} days",
                         {"lead_id": str(lead.id), "days_silent": days, "banner": True},
                         dedupe_key=f"returning:{lead.id}:{at.date()}")


async def decide(db: AsyncSession, ctx: Any, event: SharedCustomerEvent, decision: SharedDecision) -> dict:
    if event.decision != SharedDecision.pending:
        raise ApiError(409, "already_decided", "A decision was already made")
    lead = await db.get(Lead, event.lead_id)
    if lead is None:
        raise ApiError(404, "not_found", "Lead not found")
    event.decision = decision
    event.decided_by = ctx.user_id
    event.decided_at = utcnow()
    if decision == SharedDecision.handover:
        await change_owner(db, lead, event.other_user_id, actor_id=ctx.user_id, reason="shared_customer_handover")
    elif decision == SharedDecision.co_own:
        await db.execute(insert(LeadOwner).values(id=uuid.uuid4(), tenant_id=lead.tenant_id, lead_id=lead.id,
                                                  user_id=event.other_user_id, role=OwnerRole.co_owner)
                         .on_conflict_do_nothing())
        await add_event(db, lead.tenant_id, lead.id, "co_owner_added", ctx.user_id,
                        {"user_id": str(event.other_user_id)})
    await add_event(db, lead.tenant_id, lead.id, "shared_decision", ctx.user_id,
                    {"decision": decision.value, "other_user_id": str(event.other_user_id)})
    pending = (await db.execute(select(SharedCustomerEvent.id).where(
        SharedCustomerEvent.lead_id == lead.id, SharedCustomerEvent.decision == SharedDecision.pending))).first()
    if pending is None:
        lead.is_shared = decision == SharedDecision.co_own
    await inbox.push_many(db, lead.tenant_id, [event.original_owner_id, event.other_user_id], "shared_customer",
                          f"Decision on {lead.name or lead.phone}: {decision.value.replace('_', ' ')}",
                          {"lead_id": str(lead.id), "decision": decision.value})
    for uid in (event.original_owner_id, event.other_user_id):
        if uid:
            await alerts.resolve_by_key(db, lead.tenant_id, f"shared:{lead.id}:{event.other_user_id}:{uid}")
    return {"id": str(event.id), "decision": decision.value, "owner_id": str(lead.owner_id) if lead.owner_id else None}
