"""Alerts in Diala's voice, de-duplicated by ``dedupe_key``."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import AlertStatus, Severity
from app.models_ops import Alert
from app.models_tenancy import User
from app.services.listing import iso
from app.utils.time import utcnow


async def raise_alert(db: AsyncSession, tenant_id: uuid.UUID, type_: str, severity: Severity | str, message: str,
                      colour_reason: str, dedupe_key: str, *, user_id: uuid.UUID | None = None,
                      lead_id: uuid.UUID | None = None, call_id: uuid.UUID | None = None,
                      team_id: uuid.UUID | None = None) -> bool:
    if team_id is None and user_id is not None:
        team_id = (await db.execute(select(User.team_id).where(User.id == user_id))).scalar()
    res = await db.execute(insert(Alert).values(
        id=uuid.uuid4(), tenant_id=tenant_id, type=type_, severity=Severity(severity), user_id=user_id,
        lead_id=lead_id, call_id=call_id, team_id=team_id, message=message, colour_reason=colour_reason,
        status=AlertStatus.open, dedupe_key=f"{tenant_id}:{dedupe_key}").on_conflict_do_nothing(
        index_elements=["dedupe_key"]).returning(Alert.id))
    return res.scalar() is not None


async def resolve_by_key(db: AsyncSession, tenant_id: uuid.UUID, dedupe_key: str) -> None:
    a = (await db.execute(select(Alert).where(Alert.dedupe_key == f"{tenant_id}:{dedupe_key}",
                                              Alert.status != AlertStatus.resolved))).scalars().first()
    if a is not None:
        a.status = AlertStatus.resolved
        a.resolved_at = utcnow()


def alert_out(a: Alert, names: dict[uuid.UUID, str] | None = None) -> dict[str, Any]:
    return {"id": str(a.id), "type": a.type, "severity": a.severity.value, "colour": a.severity.value,
            "colour_reason": a.colour_reason, "message": a.message, "status": a.status.value,
            "user_id": iso(a.user_id), "user": (names or {}).get(a.user_id) if a.user_id else None,
            "lead_id": iso(a.lead_id), "call_id": iso(a.call_id), "created_at": iso(a.created_at),
            "acknowledged_at": iso(a.acknowledged_at), "resolved_at": iso(a.resolved_at)}
