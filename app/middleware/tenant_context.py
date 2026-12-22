"""Tenant context helpers.

The tenant of a request is fixed by the access token (``tid`` claim) and
applied to the database session in ``app.deps.get_ctx`` through
``SET LOCAL ROLE diala_app`` + ``set_config('app.tenant_id', ...)`` (see
``app.database``). This module offers the scoped-query helpers every
service uses as the first isolation layer, so a query never relies on RLS
alone.
"""
from __future__ import annotations

import uuid
from typing import Any, TypeVar

from sqlalchemy import Select, select

M = TypeVar("M")


def scoped(model: Any, tenant_id: uuid.UUID, *criteria: Any) -> Select[Any]:
    """``SELECT model WHERE model.tenant_id = :tenant_id AND ...``"""
    return select(model).where(model.tenant_id == tenant_id, *criteria)


def where_tenant(stmt: Select[Any], model: Any, tenant_id: uuid.UUID) -> Select[Any]:
    return stmt.where(model.tenant_id == tenant_id)


async def get_scoped(db: Any, model: type[M], obj_id: uuid.UUID | str, tenant_id: uuid.UUID) -> M | None:
    try:
        oid = obj_id if isinstance(obj_id, uuid.UUID) else uuid.UUID(str(obj_id))
    except ValueError:
        return None
    return (await db.execute(select(model).where(model.id == oid,  # type: ignore[attr-defined]
                                                 model.tenant_id == tenant_id))).scalars().first()  # type: ignore
