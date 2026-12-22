"""Role scoping inside a tenant (rule 2): telecallers see their own records,
managers their team's, client admins (and support grants) the whole tenant."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import Role
from app.errors import ApiError
from app.models_tenancy import Team, User
from app.services.policy import Cap


async def team_ids_managed(db: AsyncSession, tenant_id: uuid.UUID, manager_id: uuid.UUID) -> list[uuid.UUID]:
    return list((await db.execute(select(Team.id).where(Team.tenant_id == tenant_id,
                                                        Team.manager_id == manager_id))).scalars())


async def team_member_ids(db: AsyncSession, tenant_id: uuid.UUID, manager_id: uuid.UUID) -> list[uuid.UUID]:
    teams = await team_ids_managed(db, tenant_id, manager_id)
    conds = [User.manager_id == manager_id, User.id == manager_id]
    if teams:
        conds.append(User.team_id.in_(teams))
    return list((await db.execute(select(User.id).where(User.tenant_id == tenant_id, or_(*conds)))).scalars())


async def visible_user_ids(ctx: Any, cap: Cap = Cap.own_records) -> list[uuid.UUID] | None:
    """None = every user of the tenant."""
    sc = ctx.scope(cap)
    if sc in ("tenant", "all"):
        return None
    if sc == "team":
        if "team_ids" not in ctx.extras:
            ctx.extras["team_ids"] = await team_member_ids(ctx.db, ctx.tenant_id, ctx.user_id)
        return ctx.extras["team_ids"]
    if sc in ("own", "if_allowed"):
        return [ctx.user_id]
    raise ApiError(403, "forbidden", "Your role cannot see these records")


async def ensure_user_visible(ctx: Any, user_id: uuid.UUID | None, cap: Cap = Cap.own_records) -> None:
    ids = await visible_user_ids(ctx, cap)
    if ids is not None and user_id not in ids:
        raise ApiError(404, "not_found", "Not found")


def apply_user_filter(stmt: Any, column: Any, ids: list[uuid.UUID] | None) -> Any:
    return stmt if ids is None else stmt.where(column.in_(ids))


async def narrow(ctx: Any, ids: list[uuid.UUID] | None, team_id: uuid.UUID | None,
                 user_id: uuid.UUID | None) -> list[uuid.UUID] | None:
    """Intersect the visible set with the global team / telecaller filters."""
    out = ids
    if team_id:
        members = list((await ctx.db.execute(select(User.id).where(User.tenant_id == ctx.tenant_id,
                                                                   User.team_id == team_id))).scalars())
        out = members if out is None else [u for u in out if u in members]
    if user_id:
        out = [user_id] if out is None or user_id in out else []
    return out


def is_manager_of(ctx: Any) -> bool:
    return ctx.role == Role.manager
