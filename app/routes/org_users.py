"""Client admin / manager: users, teams, devices, leave and holidays,
support-access approvals."""
from __future__ import annotations

import uuid
from datetime import date, timedelta

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import delete, or_, select

from app.deps import ADMIN_ONLY, ORG, Ctx, tenant_roles
from app.enums import RequestStatus, Role, UserStatus
from app.errors import ApiError
from app.models_tenancy import Device, DeviceChangeRequest, SupportAccessGrant, Team, User
from app.models_work import Holiday, Leave
from app.schemas.org import (DeactivateIn, GrantDecisionIn, HolidayIn, LeaveIn, TeamIn, UserCreateIn, UserUpdateIn,
                             WorkSimIn)
from app.services import audit as A
from app.services import auth as auth_svc
from app.services import platform
from app.services import users as user_svc
from app.services.listing import PageParams, iso, page_params, paginate
from app.services.policy import Cap
from app.services.scope import visible_user_ids
from app.utils.time import utcnow

router = APIRouter(prefix="/org", tags=["org-users"])
ORG_DEP = Depends(tenant_roles(*ORG))
ADMIN_DEP = Depends(tenant_roles(*ADMIN_ONLY))


def ex(example: object) -> dict:
    return {200: {"content": {"application/json": {"example": example}}}}


async def _user_in_scope(ctx: Ctx, user_id: uuid.UUID) -> User:
    u = await ctx.db.get(User, user_id)
    if u is None or u.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "User not found")
    ids = await visible_user_ids(ctx, Cap.others_records)
    if ids is not None and u.id not in ids:
        raise ApiError(404, "not_found", "User not found")
    return u


def _no_writes_in_support(ctx: Ctx) -> None:
    if ctx.support_mode:
        raise ApiError(403, "support_access_read_only", "Support access is read-only")


# ------------------------------------------------------------------- users
@router.post("/users", status_code=201, responses={201: {"content": {"application/json": {"example": {
    "user": {"id": "...", "email": "ravi@acmerealty.in", "role": "telecaller"},
    "temporary_password": "Xk7#p2Lm9QaZr4", "temporary_password_expires_at": "2026-12-24T03:00:00+00:00",
    "note": "Shown once."}}}}}, summary="Create a user; temporary password returned once; seat limit enforced")
async def create_user(body: UserCreateIn, ctx: Ctx = ADMIN_DEP) -> dict:
    for ref in (body.team_id,):
        if ref and (await ctx.db.get(Team, ref)) is None:
            raise ApiError(400, "invalid_team", "Team not found")
    if body.manager_id:
        m = await ctx.db.get(User, body.manager_id)
        if m is None or m.role not in (Role.manager, Role.client_admin):
            raise ApiError(400, "invalid_manager", "Manager not found")
    return await user_svc.create_user(ctx.db, ctx, ctx.tenant, body.model_dump())


@router.get("/users", responses=ex({"items": [{"id": "...", "name": "Ravi", "role": "telecaller",
                                                "status": "active"}], "page": 1, "size": 50, "total": 1,
                                     "has_more": False, "seats": {"paid": 10, "used": 8}}))
async def list_users(p: PageParams = Depends(page_params), role: Role | None = None,
                     team_id: uuid.UUID | None = None, status: UserStatus | None = None,
                     q: str | None = Query(None, max_length=100), ctx: Ctx = ORG_DEP) -> dict:
    stmt = select(User).where(User.tenant_id == ctx.tenant_id)
    ids = await visible_user_ids(ctx, Cap.others_records)
    if ids is not None:
        stmt = stmt.where(User.id.in_(ids))
    if role:
        stmt = stmt.where(User.role == role)
    if team_id:
        stmt = stmt.where(User.team_id == team_id)
    if status:
        stmt = stmt.where(User.status == status)
    if q:
        stmt = stmt.where(or_(User.name.ilike(f"%{q}%"), User.email.ilike(f"%{q}%")))
    out = await paginate(ctx.db, stmt, p, {"name": User.name, "created_at": User.created_at,
                                           "last_login_at": User.last_login_at, "id": User.id},
                         "name", auth_svc.public_user)
    out["seats"] = {"paid": await user_svc.paid_seats(ctx.db, ctx.tenant),
                    "used": await user_svc.active_telecallers(ctx.db, ctx.tenant_id)}
    return out


@router.get("/users/{user_id}")
async def get_user(user_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    return auth_svc.public_user(await _user_in_scope(ctx, user_id))


@router.patch("/users/{user_id}", summary="Update role / team / manager (audited)")
async def update_user(user_id: uuid.UUID, body: UserUpdateIn, ctx: Ctx = ADMIN_DEP) -> dict:
    u = await _user_in_scope(ctx, user_id)
    return auth_svc.public_user(await user_svc.update_user(ctx.db, ctx, u, body.model_dump(exclude_unset=True)))


@router.post("/users/{user_id}/reset-password", summary="Reset a manager's or telecaller's password; "
                                                        "temporary password returned once")
async def reset_password(user_id: uuid.UUID, ctx: Ctx = ADMIN_DEP) -> dict:
    u = await _user_in_scope(ctx, user_id)
    if u.role not in (Role.manager, Role.telecaller):
        raise ApiError(403, "forbidden", "Client admins reset managers and telecallers; Menntun resets admins")
    return await auth_svc.reset_password(ctx.db, ctx, u)


@router.put("/users/{user_id}/work-sim", summary="Set the telecaller's work SIM (only this SIM is tracked)")
async def set_work_sim(user_id: uuid.UUID, body: WorkSimIn, ctx: Ctx = ADMIN_DEP) -> dict:
    u = await _user_in_scope(ctx, user_id)
    return auth_svc.public_user(await user_svc.set_work_sim(ctx.db, ctx, u, body.work_sim_number,
                                                            body.work_sim_subscription_id))


@router.post("/users/{user_id}/deactivate", summary="Deactivate: revoke tokens, free seat, reassign leads")
async def deactivate(user_id: uuid.UUID, body: DeactivateIn, ctx: Ctx = ADMIN_DEP) -> dict:
    u = await _user_in_scope(ctx, user_id)
    return await user_svc.deactivate(ctx.db, ctx, u, body.reassign_to)


# ------------------------------------------------------------------- teams
def _team_out(t: Team) -> dict:
    return {"id": str(t.id), "name": t.name, "manager_id": iso(t.manager_id)}


@router.get("/teams")
async def list_teams(ctx: Ctx = ORG_DEP) -> list[dict]:
    stmt = select(Team).where(Team.tenant_id == ctx.tenant_id).order_by(Team.name)
    if ctx.role == Role.manager and not ctx.support_mode:
        stmt = stmt.where(Team.manager_id == ctx.user_id)
    return [_team_out(t) for t in (await ctx.db.execute(stmt)).scalars()]


@router.post("/teams", status_code=201)
async def create_team(body: TeamIn, ctx: Ctx = ADMIN_DEP) -> dict:
    t = Team(id=uuid.uuid4(), tenant_id=ctx.tenant_id, name=body.name, manager_id=body.manager_id)
    ctx.db.add(t)
    await ctx.db.flush()
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="team", target_id=t.id, meta={"created": body.name})
    return _team_out(t)


@router.patch("/teams/{team_id}")
async def update_team(team_id: uuid.UUID, body: TeamIn, ctx: Ctx = ADMIN_DEP) -> dict:
    t = await ctx.db.get(Team, team_id)
    if t is None or t.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Team not found")
    t.name, t.manager_id = body.name, body.manager_id
    await A.audit_ctx(ctx, A.ROLE_TEAM_CHANGED, target_type="team", target_id=t.id,
                      meta={"manager_id": iso(body.manager_id)})
    return _team_out(t)


# ----------------------------------------------------------------- devices
@router.get("/devices", summary="Phones of the team / tenant with health colour")
async def devices(colour: str | None = Query(None, pattern="^(red|yellow|green|grey)$"), ctx: Ctx = ORG_DEP) -> dict:
    stmt = select(Device, User).join(User, User.id == Device.user_id).where(Device.tenant_id == ctx.tenant_id)
    ids = await visible_user_ids(ctx, Cap.usage)
    if ids is not None:
        stmt = stmt.where(Device.user_id.in_(ids))
    now = utcnow()
    items = [platform.device_out(d, u, ctx.tenant, now) for d, u in (await ctx.db.execute(stmt)).all()]
    if colour:
        items = [i for i in items if i["colour"] == colour]
    return {"items": items, "total": len(items)}


def _dcr_out(r: DeviceChangeRequest, u: User | None) -> dict:
    return {"id": str(r.id), "user_id": str(r.user_id), "user": u.name if u else None,
            "old_device_id": r.old_device_id, "new_device_id": r.new_device_id, "new_device": r.new_device_info,
            "status": r.status.value, "created_at": iso(r.created_at), "decided_at": iso(r.decided_at)}


@router.get("/device-requests")
async def device_requests(status: RequestStatus | None = RequestStatus.pending, ctx: Ctx = ORG_DEP) -> list[dict]:
    stmt = select(DeviceChangeRequest, User).join(User, User.id == DeviceChangeRequest.user_id).where(
        DeviceChangeRequest.tenant_id == ctx.tenant_id)
    if status:
        stmt = stmt.where(DeviceChangeRequest.status == status)
    ids = await visible_user_ids(ctx, Cap.others_records)
    if ids is not None:
        stmt = stmt.where(DeviceChangeRequest.user_id.in_(ids))
    return [_dcr_out(r, u) for r, u in (await ctx.db.execute(stmt.order_by(DeviceChangeRequest.created_at.desc())))]


@router.post("/device-requests/{request_id}/approve", summary="Approve a new phone; the old one is revoked")
async def approve_device(request_id: uuid.UUID, ctx: Ctx = ADMIN_DEP) -> dict:
    r = await ctx.db.get(DeviceChangeRequest, request_id)
    if r is None or r.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Request not found")
    return await user_svc.decide_device_change(ctx.db, ctx, r, True)


@router.post("/device-requests/{request_id}/reject")
async def reject_device(request_id: uuid.UUID, ctx: Ctx = ADMIN_DEP) -> dict:
    r = await ctx.db.get(DeviceChangeRequest, request_id)
    if r is None or r.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Request not found")
    return await user_svc.decide_device_change(ctx.db, ctx, r, False)


# ------------------------------------------------------- leave & holidays
@router.post("/users/{user_id}/leave", status_code=201, summary="Mark a leave day (reports are skipped)")
async def set_leave(user_id: uuid.UUID, body: LeaveIn, ctx: Ctx = ORG_DEP) -> dict:
    _no_writes_in_support(ctx)
    u = await _user_in_scope(ctx, user_id)
    from sqlalchemy.dialects.postgresql import insert
    await ctx.db.execute(insert(Leave).values(id=uuid.uuid4(), tenant_id=ctx.tenant_id, user_id=u.id, date=body.date,
                                              type=body.type, note=body.note)
                         .on_conflict_do_update(index_elements=["tenant_id", "user_id", "date"],
                                                set_={"type": body.type, "note": body.note}))
    return {"user_id": str(u.id), "date": body.date.isoformat(), "type": body.type}


@router.delete("/users/{user_id}/leave/{day}", status_code=204, response_class=Response, response_model=None)
async def remove_leave(user_id: uuid.UUID, day: date, ctx: Ctx = ORG_DEP) -> None:
    _no_writes_in_support(ctx)
    u = await _user_in_scope(ctx, user_id)
    await ctx.db.execute(delete(Leave).where(Leave.tenant_id == ctx.tenant_id, Leave.user_id == u.id,
                                             Leave.date == day))


@router.get("/leaves")
async def list_leaves(date_from: date | None = None, date_to: date | None = None, ctx: Ctx = ORG_DEP) -> list[dict]:
    d0 = date_from or (utcnow().date() - timedelta(days=30))
    d1 = date_to or (utcnow().date() + timedelta(days=60))
    stmt = select(Leave).where(Leave.tenant_id == ctx.tenant_id, Leave.date >= d0, Leave.date <= d1)
    ids = await visible_user_ids(ctx, Cap.others_records)
    if ids is not None:
        stmt = stmt.where(Leave.user_id.in_(ids))
    return [{"user_id": str(l.user_id), "date": l.date.isoformat(), "type": l.type, "note": l.note}
            for l in (await ctx.db.execute(stmt.order_by(Leave.date))).scalars()]


@router.get("/holidays")
async def list_holidays(year: int | None = None, ctx: Ctx = ORG_DEP) -> list[dict]:
    stmt = select(Holiday).where(Holiday.tenant_id == ctx.tenant_id).order_by(Holiday.date)
    if year:
        stmt = stmt.where(Holiday.date >= date(year, 1, 1), Holiday.date <= date(year, 12, 31))
    return [{"id": str(h.id), "date": h.date.isoformat(), "name": h.name} for h in (await ctx.db.execute(stmt)).scalars()]


@router.post("/holidays", status_code=201)
async def add_holiday(body: HolidayIn, ctx: Ctx = ADMIN_DEP) -> dict:
    from sqlalchemy.dialects.postgresql import insert
    await ctx.db.execute(insert(Holiday).values(id=uuid.uuid4(), tenant_id=ctx.tenant_id, date=body.date,
                                                name=body.name, type="holiday")
                         .on_conflict_do_update(index_elements=["tenant_id", "date"], set_={"name": body.name}))
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="holiday", target_id=body.date.isoformat())
    return {"date": body.date.isoformat(), "name": body.name}


@router.delete("/holidays/{day}", status_code=204, response_class=Response, response_model=None)
async def remove_holiday(day: date, ctx: Ctx = ADMIN_DEP) -> None:
    await ctx.db.execute(delete(Holiday).where(Holiday.tenant_id == ctx.tenant_id, Holiday.date == day))
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="holiday", target_id=day.isoformat(),
                      meta={"deleted": True})


# --------------------------------------------------------- support access
def _grant_out(g: SupportAccessGrant) -> dict:
    return {"id": str(g.id), "super_admin_id": str(g.super_admin_id), "reason": g.reason,
            "requested_hours": g.requested_hours, "status": g.status.value, "starts_at": iso(g.starts_at),
            "ends_at": iso(g.ends_at), "revoked_at": iso(g.revoked_at)}


@router.get("/support-access", summary="Menntun support access requests and grants")
async def list_grants(ctx: Ctx = ADMIN_DEP) -> list[dict]:
    rows = (await ctx.db.execute(select(SupportAccessGrant).where(SupportAccessGrant.tenant_id == ctx.tenant_id)
                                 .order_by(SupportAccessGrant.created_at.desc()))).scalars()
    return [_grant_out(g) for g in rows]


@router.post("/support-access/{grant_id}/decide", summary="Approve or reject a support access request")
async def decide_grant(grant_id: uuid.UUID, body: GrantDecisionIn, ctx: Ctx = ADMIN_DEP) -> dict:
    g = await ctx.db.get(SupportAccessGrant, grant_id)
    if g is None or g.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Request not found")
    if g.status != RequestStatus.pending:
        raise ApiError(409, "already_decided", "Already decided")
    g.granted_by = ctx.user_id
    if body.decision == "approve":
        g.status = RequestStatus.approved
        g.starts_at = utcnow()
        g.ends_at = g.starts_at + timedelta(hours=g.requested_hours)
        await A.audit_ctx(ctx, A.SUPPORT_ACCESS_START, target_type="support_access_grant", target_id=g.id,
                          meta={"super_admin_id": str(g.super_admin_id), "ends_at": g.ends_at.isoformat()})
    else:
        g.status = RequestStatus.rejected
    return _grant_out(g)


@router.post("/support-access/{grant_id}/revoke")
async def revoke_grant(grant_id: uuid.UUID, ctx: Ctx = ADMIN_DEP) -> dict:
    g = await ctx.db.get(SupportAccessGrant, grant_id)
    if g is None or g.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Grant not found")
    g.revoked_at = utcnow()
    await A.audit_ctx(ctx, A.SUPPORT_ACCESS_END, target_type="support_access_grant", target_id=g.id)
    return _grant_out(g)
