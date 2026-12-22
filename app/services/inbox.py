"""In-app / in-dashboard inbox (nothing is pushed to phones).

Item types: followup_due, missed_call, new_lead, lead_reassigned_to_me,
lead_reassigned_from_me, shared_customer, note_mention, target_nudge,
duplicate_lead, reassign_warning, device_change_request, first_login,
report, settings_suggestion, ai_cap_reached, recording_expiry.
"""
from __future__ import annotations

import uuid
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import Role, UserStatus
from app.models_ops import InboxItem
from app.models_tenancy import User


async def push(db: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID, type_: str, title: str,
               payload: dict[str, Any] | None = None, dedupe_key: str | None = None) -> None:
    stmt = insert(InboxItem).values(id=uuid.uuid4(), tenant_id=tenant_id, user_id=user_id, type=type_, title=title,
                                    payload=payload or {}, dedupe_key=dedupe_key)
    if dedupe_key:
        stmt = stmt.on_conflict_do_nothing(index_elements=["dedupe_key"])
    await db.execute(stmt)


async def push_many(db: AsyncSession, tenant_id: uuid.UUID, user_ids: Iterable[uuid.UUID], type_: str,
                    title: str, payload: dict[str, Any] | None = None, dedupe_prefix: str | None = None) -> None:
    for uid in {u for u in user_ids if u}:
        await push(db, tenant_id, uid, type_, title, payload,
                   f"{dedupe_prefix}:{uid}" if dedupe_prefix else None)


async def client_admin_ids(db: AsyncSession, tenant_id: uuid.UUID) -> list[uuid.UUID]:
    return list((await db.execute(select(User.id).where(
        User.tenant_id == tenant_id, User.role == Role.client_admin, User.status == UserStatus.active))).scalars())
