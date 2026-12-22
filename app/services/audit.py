"""Append-only audit log (section 15).

Write audit rows in the same transaction as the action so either both persist
or neither. Failed-login rows must persist even when the request fails, so
``audit_detached`` writes in its own admin transaction.
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.database import admin_session
from app.logging_config import request_id_var
from app.models_ops import AuditLog
from app.utils.time import utcnow

# canonical action names
LOGIN = "login"
LOGIN_FAILED = "login_failed"
LOGOUT = "logout"
PASSWORD_CHANGED = "password_changed"
PASSWORD_RESET = "password_reset"
TEMP_PASSWORD_ISSUED = "temp_password_issued"
TWO_FA_ENABLED = "2fa_enabled"
TWO_FA_SETUP_STARTED = "2fa_setup_started"
USER_CREATED = "user_created"
USER_DEACTIVATED = "user_deactivated"
ROLE_TEAM_CHANGED = "role_team_changed"
DEVICE_APPROVED = "device_approved"
DEVICE_REJECTED = "device_rejected"
RECORDING_PLAYED = "recording_played"
TRANSCRIPT_VIEWED = "transcript_viewed"
CHAT_VIEWED = "chat_viewed"
EXPORT = "export"
DELETE = "delete"
SETTINGS_CHANGED = "settings_changed"
TEMPLATE_SUBMIT = "template_submit"
SUPPORT_ACCESS_START = "support_access_start"
SUPPORT_ACCESS_END = "support_access_end"
BILLING_CHANGED = "billing_changed"
TENANT_CREATED = "tenant_created"
TENANT_STATUS_CHANGED = "tenant_status_changed"
LEAD_REASSIGNED = "lead_reassigned"
EXIT_REQUESTED = "exit_requested"

ALL_ACTIONS = {v for k, v in dict(globals()).items() if k.isupper() and isinstance(v, str)}


def _row(*, tenant_id: uuid.UUID | None, actor_id: uuid.UUID | None, actor_role: str | None, action: str,
         target_type: str | None, target_id: Any, ip: str | None, device_id: str | None,
         meta: dict[str, Any] | None) -> AuditLog:
    return AuditLog(id=uuid.uuid4(), tenant_id=tenant_id, actor_id=actor_id, actor_role=actor_role, action=action,
                    target_type=target_type, target_id=str(target_id) if target_id is not None else None,
                    ip=ip, device_id=device_id, request_id=request_id_var.get(), meta=meta or {},
                    occurred_at=utcnow())


async def audit(db: AsyncSession, action: str, *, tenant_id: uuid.UUID | None, actor_id: uuid.UUID | None = None,
                actor_role: str | None = None, target_type: str | None = None, target_id: Any = None,
                ip: str | None = None, device_id: str | None = None, meta: dict[str, Any] | None = None) -> None:
    db.add(_row(tenant_id=tenant_id, actor_id=actor_id, actor_role=actor_role, action=action,
                target_type=target_type, target_id=target_id, ip=ip, device_id=device_id, meta=meta))


async def audit_ctx(ctx: Any, action: str, *, target_type: str | None = None, target_id: Any = None,
                    meta: dict[str, Any] | None = None, tenant_id: uuid.UUID | None = None) -> None:
    m = dict(meta or {})
    if getattr(ctx, "support_mode", False):
        m["support_access"] = True
    await audit(ctx.db, action, tenant_id=tenant_id or ctx.tenant_id, actor_id=ctx.user_id,
                actor_role=ctx.role.value, target_type=target_type, target_id=target_id, ip=ctx.ip,
                device_id=ctx.device_id, meta=m)


async def audit_detached(action: str, **kw: Any) -> None:
    async with admin_session() as db:
        await audit(db, action, **kw)
