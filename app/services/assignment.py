"""Lead ownership and routing (shared by import, lead capture, auto-create
from calls, auto-reassign and, later, WhatsApp).

* ``pick_assignee`` – round robin across active telecallers (Redis counter,
  DB fallback), a fixed user, or unassigned.
* ``change_owner`` – one place that moves ownership, writes ``lead_events``,
  audit and in-app inbox items for both users.
* ``reassign_all`` – deactivation hand-over of leads + open follow-ups.
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import AssignmentRule, FollowupStatus, OwnerRole, Role, UserStatus
from app.models_leads import Lead, LeadEvent, LeadOwner
from app.models_tenancy import User
from app.models_work import Followup
from app.redis_client import get_redis, lkey, safe
from app.services import inbox
from app.utils.time import utcnow


async def active_telecallers(db: AsyncSession, tenant_id: uuid.UUID, team_id: uuid.UUID | None = None
                             ) -> list[uuid.UUID]:
    stmt = select(User.id).where(User.tenant_id == tenant_id, User.role == Role.telecaller,
                                 User.status == UserStatus.active).order_by(User.created_at, User.id)
    if team_id:
        stmt = stmt.where(User.team_id == team_id)
    return list((await db.execute(stmt)).scalars())


async def pick_assignee(db: AsyncSession, tenant_id: uuid.UUID, rule: AssignmentRule | str,
                        fixed_user: uuid.UUID | None = None, pool: list[uuid.UUID] | None = None,
                        exclude: set[uuid.UUID] | None = None) -> uuid.UUID | None:
    rule = AssignmentRule(rule)
    if rule == AssignmentRule.unassigned:
        return None
    if rule == AssignmentRule.fixed_user:
        return fixed_user
    users = [u for u in (pool if pool is not None else await active_telecallers(db, tenant_id))
             if not exclude or u not in exclude]
    if not users:
        return None
    n = await safe(get_redis().incr(lkey("rr", tenant_id)), None)
    if n is None:  # redis down: least-loaded fallback
        counts = dict((await db.execute(select(Lead.owner_id, func.count()).where(
            Lead.tenant_id == tenant_id, Lead.owner_id.in_(users), Lead.archived.is_(False))
            .group_by(Lead.owner_id))).all())
        return min(users, key=lambda u: counts.get(u, 0))
    return users[(int(n) - 1) % len(users)]


async def add_event(db: AsyncSession, tenant_id: uuid.UUID, lead_id: uuid.UUID, type_: str,
                    actor_id: uuid.UUID | None, payload: dict[str, Any] | None = None,
                    ref_id: uuid.UUID | None = None, at: Any = None) -> None:
    db.add(LeadEvent(id=uuid.uuid4(), tenant_id=tenant_id, lead_id=lead_id, type=type_, actor_id=actor_id,
                     ref_id=ref_id, payload=payload or {}, occurred_at=at or utcnow()))


async def change_owner(db: AsyncSession, lead: Lead, new_owner: uuid.UUID | None, *, actor_id: uuid.UUID | None,
                       reason: str, notify: bool = True, keep_previous_as_co_owner: bool = False) -> None:
    old = lead.owner_id
    if old == new_owner:
        return
    lead.owner_id = new_owner
    lead.assigned_at = utcnow()
    lead.reassign_warned_at = None
    from sqlalchemy.dialects.postgresql import insert
    if old and not keep_previous_as_co_owner:
        await db.execute(LeadOwner.__table__.delete().where(LeadOwner.lead_id == lead.id, LeadOwner.user_id == old))
    elif old:
        await db.execute(update(LeadOwner).where(LeadOwner.lead_id == lead.id, LeadOwner.user_id == old)
                         .values(role=OwnerRole.co_owner))
    if new_owner:
        await db.execute(insert(LeadOwner).values(id=uuid.uuid4(), tenant_id=lead.tenant_id, lead_id=lead.id,
                                                  user_id=new_owner, role=OwnerRole.owner)
                         .on_conflict_do_update(index_elements=["lead_id", "user_id"], set_={"role": "owner"}))
    await add_event(db, lead.tenant_id, lead.id, "owner_change", actor_id,
                    {"from": str(old) if old else None, "to": str(new_owner) if new_owner else None,
                     "reason": reason})
    if notify:
        name = lead.name or lead.phone
        if new_owner:
            await inbox.push(db, lead.tenant_id, new_owner, "lead_reassigned_to_me",
                             f"New lead for you: {name}", {"lead_id": str(lead.id), "reason": reason})
        if old:
            await inbox.push(db, lead.tenant_id, old, "lead_reassigned_from_me",
                             f"{name} was moved to another telecaller", {"lead_id": str(lead.id), "reason": reason})


async def reassign_all(db: AsyncSession, tenant_id: uuid.UUID, from_user: uuid.UUID, to_user: uuid.UUID,
                       actor_id: uuid.UUID | None) -> dict[str, int]:
    leads = (await db.execute(select(Lead).where(Lead.tenant_id == tenant_id, Lead.owner_id == from_user))
             ).scalars().all()
    for lead in leads:
        await change_owner(db, lead, to_user, actor_id=actor_id, reason="user_deactivated", notify=False)
    res = await db.execute(update(Followup).where(
        Followup.tenant_id == tenant_id, Followup.user_id == from_user,
        Followup.status.in_([FollowupStatus.due, FollowupStatus.overdue])).values(user_id=to_user))
    await db.execute(LeadOwner.__table__.delete().where(LeadOwner.tenant_id == tenant_id,
                                                        LeadOwner.user_id == from_user))
    if leads:
        await inbox.push(db, tenant_id, to_user, "lead_reassigned_to_me",
                         f"{len(leads)} leads and {res.rowcount} follow-ups were handed over to you",
                         {"from_user": str(from_user), "leads": len(leads), "followups": res.rowcount})
    from app.services import audit as A
    await A.audit(db, A.LEAD_REASSIGNED, tenant_id=tenant_id, actor_id=actor_id, target_type="user",
                  target_id=from_user, meta={"to": str(to_user), "leads": len(leads), "followups": res.rowcount})
    return {"leads": len(leads), "followups": res.rowcount}
