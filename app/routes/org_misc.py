"""Client admin / manager: alerts, notes, dashboard inbox, bookings, exports,
subscription (read-only), tenant audit log, exit request."""
from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from app.deps import ADMIN_ONLY, ORG, Ctx, get_ctx, tenant_roles
from app.enums import AlertStatus, JobStatus, Role, Severity
from app.errors import ApiError
from app.models_leads import ExportJob, Lead, Note
from app.models_calls import Call
from app.models_ops import Alert, AuditLog, InboxItem
from app.models_tenancy import User
from app.models_work import Booking
from app.schemas.app import BookingIn
from app.schemas.leads import NoteIn
from app.services import audit as A
from app.services import inbox, work
from app.services import subscriptions as subs
from app.services.alerts import alert_out
from app.services.leads import get_visible, user_names
from app.services.listing import (PageParams, RawFilters, global_filters, iso, page_params, paginate,
                                  resolve_filters)
from app.services.policy import Cap
from app.services.scope import narrow, visible_user_ids
from app.utils.presign import download_url
from app.utils.time import utcnow

router = APIRouter(prefix="/org", tags=["org"])
ORG_DEP = Depends(tenant_roles(*ORG))
ADMIN_DEP = Depends(tenant_roles(*ADMIN_ONLY))


def ex(example: Any) -> dict:
    return {200: {"content": {"application/json": {"example": example}}}}


# ------------------------------------------------------------------ alerts
@router.get("/alerts", responses=ex({"items": [{"id": "...", "type": "missed_call_not_returned", "severity": "red",
                                                 "colour": "red", "message": "Diala noticed 3 missed callbacks.",
                                                 "colour_reason": "Missed call not returned in 60 min",
                                                 "status": "open"}], "counts": {"red": 3, "yellow": 5}}))
async def list_alerts(p: PageParams = Depends(page_params), f: RawFilters = Depends(global_filters),
                      status: AlertStatus | None = AlertStatus.open, severity: Severity | None = None,
                      type: str | None = None, ctx: Ctx = ORG_DEP) -> dict:
    stmt = select(Alert).where(Alert.tenant_id == ctx.tenant_id)
    ids = await narrow(ctx, await visible_user_ids(ctx, Cap.others_records), f.team_id, f.user_id)
    if ids is not None:
        stmt = stmt.where(Alert.user_id.in_(ids))
    if f.range or f.date_from or f.date_to:
        flt = resolve_filters(f, ctx.tz)
        stmt = stmt.where(Alert.created_at >= flt.start, Alert.created_at < flt.end)
    if status:
        stmt = stmt.where(Alert.status == status)
    if severity:
        stmt = stmt.where(Alert.severity == severity)
    if type:
        stmt = stmt.where(Alert.type == type)
    names = await user_names(ctx.db, ctx.tenant_id)
    out = await paginate(ctx.db, stmt, p, {"created_at": Alert.created_at, "severity": Alert.severity, "id": Alert.id},
                         "-created_at", lambda a: alert_out(a, names))
    counts = dict((await ctx.db.execute(select(Alert.severity, func.count()).where(
        Alert.tenant_id == ctx.tenant_id, Alert.status == AlertStatus.open,
        *( [Alert.user_id.in_(ids)] if ids is not None else [])).group_by(Alert.severity))).all())
    out["counts"] = {"red": counts.get(Severity.red, 0), "yellow": counts.get(Severity.yellow, 0)}
    return out


async def _alert(ctx: Ctx, alert_id: uuid.UUID) -> Alert:
    a = await ctx.db.get(Alert, alert_id)
    if a is None or a.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Alert not found")
    ids = await visible_user_ids(ctx, Cap.others_records)
    if ids is not None and a.user_id not in ids:
        raise ApiError(404, "not_found", "Alert not found")
    if ctx.support_mode:
        raise ApiError(403, "support_access_read_only", "Support access is read-only")
    return a


@router.post("/alerts/{alert_id}/acknowledge")
async def ack(alert_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    a = await _alert(ctx, alert_id)
    if a.status == AlertStatus.open:
        a.status, a.acknowledged_by, a.acknowledged_at = AlertStatus.acknowledged, ctx.user_id, utcnow()
    return alert_out(a)


@router.post("/alerts/{alert_id}/resolve")
async def resolve(alert_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    a = await _alert(ctx, alert_id)
    a.status, a.resolved_by, a.resolved_at = AlertStatus.resolved, ctx.user_id, utcnow()
    return alert_out(a)


# ------------------------------------------------------------------- notes
@router.post("/notes", status_code=201, summary="Note on a lead or call with @mentions (goes to their inbox)")
async def create_note(body: NoteIn, ctx: Ctx = Depends(get_ctx)) -> dict:
    if ctx.tenant is None or ctx.support_mode or ctx.role == Role.super_admin:
        raise ApiError(403, "forbidden", "Notes are written inside a tenant")
    if not body.lead_id and not body.call_id:
        raise ApiError(400, "target_required", "Attach the note to a lead or a call")
    lead_id = body.lead_id
    if body.call_id:
        call = await ctx.db.get(Call, body.call_id)
        if call is None or call.tenant_id != ctx.tenant_id:
            raise ApiError(404, "not_found", "Call not found")
        lead_id = lead_id or call.lead_id
        ids = await visible_user_ids(ctx)
        if ids is not None and call.user_id not in ids:
            raise ApiError(404, "not_found", "Call not found")
    lead = await get_visible(ctx, lead_id) if lead_id else None
    mentions = [m for m in body.mentions]
    if mentions:
        valid = set((await ctx.db.execute(select(User.id).where(User.tenant_id == ctx.tenant_id,
                                                                User.id.in_(mentions)))).scalars())
        mentions = [m for m in mentions if m in valid]
    n = Note(id=uuid.uuid4(), tenant_id=ctx.tenant_id, lead_id=lead.id if lead else None, call_id=body.call_id,
             author_id=ctx.user_id, body=body.body, mentions=[str(m) for m in mentions])
    ctx.db.add(n)
    targets = set(mentions)
    if lead is not None and lead.owner_id and lead.owner_id != ctx.user_id and ctx.role != Role.telecaller:
        targets.add(lead.owner_id)
    await inbox.push_many(ctx.db, ctx.tenant_id, [t for t in targets if t != ctx.user_id],
                          "note_mention" if mentions else "manager_note",
                          f"{ctx.user.name} wrote a note" + (f" on {lead.name or lead.phone}" if lead else ""),
                          {"note_id": str(n.id), "lead_id": iso(lead.id if lead else None),
                           "call_id": iso(body.call_id), "body": body.body[:300]})
    if lead is not None:
        from app.services.assignment import add_event
        await add_event(ctx.db, ctx.tenant_id, lead.id, "note", ctx.user_id, {"note_id": str(n.id)})
    return {"id": str(n.id), "lead_id": iso(n.lead_id), "call_id": iso(n.call_id), "body": n.body,
            "mentions": n.mentions}


# ------------------------------------------------------------------- inbox
def inbox_out(i: InboxItem) -> dict:
    return {"id": str(i.id), "type": i.type, "title": i.title, "payload": i.payload, "created_at": iso(i.created_at),
            "read_at": iso(i.read_at)}


@router.get("/inbox", summary="Dashboard inbox (device requests, first logins, reports, suggestions, notes)")
async def my_inbox(p: PageParams = Depends(page_params), unread: bool = False, ctx: Ctx = ORG_DEP) -> dict:
    stmt = select(InboxItem).where(InboxItem.tenant_id == ctx.tenant_id, InboxItem.user_id == ctx.user_id)
    if unread:
        stmt = stmt.where(InboxItem.read_at.is_(None))
    out = await paginate(ctx.db, stmt, p, {"created_at": InboxItem.created_at, "id": InboxItem.id}, "-created_at",
                         inbox_out)
    out["unread"] = (await ctx.db.execute(select(func.count()).select_from(InboxItem).where(
        InboxItem.user_id == ctx.user_id, InboxItem.read_at.is_(None)))).scalar()
    return out


class ReadIn(BaseModel):
    ids: list[uuid.UUID] | None = Field(None, description="Omit to mark everything read")


@router.post("/inbox/read")
async def mark_read(body: ReadIn, ctx: Ctx = ORG_DEP) -> dict:
    stmt = update(InboxItem).where(InboxItem.user_id == ctx.user_id, InboxItem.read_at.is_(None))
    if body.ids:
        stmt = stmt.where(InboxItem.id.in_(body.ids))
    res = await ctx.db.execute(stmt.values(read_at=utcnow()))
    return {"marked": res.rowcount}


# ---------------------------------------------------------------- bookings
@router.get("/bookings")
async def list_bookings(p: PageParams = Depends(page_params), f: RawFilters = Depends(global_filters),
                        ctx: Ctx = ORG_DEP) -> dict:
    flt = resolve_filters(f, ctx.tz, default_range="this_month")
    stmt = select(Booking).where(Booking.tenant_id == ctx.tenant_id, Booking.booked_on >= flt.d_from,
                                 Booking.booked_on <= flt.d_to)
    ids = await narrow(ctx, await visible_user_ids(ctx, Cap.others_records), f.team_id, f.user_id)
    if ids is not None:
        stmt = stmt.where(Booking.user_id.in_(ids))
    if f.project_id:
        stmt = stmt.where(Booking.project_id == f.project_id)
    names = await user_names(ctx.db, ctx.tenant_id)
    return await paginate(ctx.db, stmt, p, {"booked_on": Booking.booked_on, "booking_value": Booking.booking_value,
                                            "id": Booking.id}, "-booked_on", lambda b: work.booking_out(b, names))


class OrgBookingIn(BookingIn):
    user_id: uuid.UUID | None = None


class BookingUpdateIn(BaseModel):
    unit: str | None = None
    booking_value: float | None = Field(None, ge=0)
    booked_on: str | None = None
    project_id: uuid.UUID | None = None
    cancelled: bool | None = None


@router.post("/bookings", status_code=201)
async def create_booking(body: OrgBookingIn, ctx: Ctx = ORG_DEP) -> dict:
    if ctx.support_mode:
        raise ApiError(403, "support_access_read_only", "Support access is read-only")
    lead = await get_visible(ctx, body.lead_id)
    uid = body.user_id or lead.owner_id
    if uid is None:
        raise ApiError(400, "user_required", "Choose the telecaller who closed this booking")
    await_ids = await visible_user_ids(ctx, Cap.others_records)
    if await_ids is not None and uid not in await_ids:
        raise ApiError(403, "forbidden", "Managers record bookings for their team only")
    b = await work.create_booking(ctx.db, ctx.tenant, lead, uid, body.model_dump(exclude={"user_id"}), ctx.user_id)
    return work.booking_out(b)


@router.patch("/bookings/{booking_id}", summary="Update or cancel a booking (commission recomputed)")
async def update_booking(booking_id: uuid.UUID, body: BookingUpdateIn, ctx: Ctx = ORG_DEP) -> dict:
    b = await ctx.db.get(Booking, booking_id)
    if b is None or b.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Booking not found")
    ids = await visible_user_ids(ctx, Cap.others_records)
    if ids is not None and b.user_id not in ids:
        raise ApiError(404, "not_found", "Booking not found")
    await work.update_booking(ctx.db, ctx.tenant, b, body.model_dump(exclude_unset=True))
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="booking", target_id=b.id,
                      meta={k: str(v) for k, v in body.model_dump(exclude_unset=True).items()})
    return work.booking_out(b)


# ----------------------------------------------------------------- exports
EXPORT_TYPES = ("leads", "calls", "followups", "telecallers", "attendance", "alerts", "bookings", "audit",
                "shared_customers", "site_visits")


class ExportIn(BaseModel):
    type: Literal["leads", "calls", "followups", "telecallers", "attendance", "alerts", "bookings", "audit",
                  "shared_customers", "site_visits"]
    format: Literal["xlsx", "csv", "pdf"] = "xlsx"
    range: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    team_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    source: str | None = None


def export_out(j: ExportJob) -> dict:
    out = {"id": str(j.id), "type": j.type, "format": j.format, "status": j.status.value, "params": j.params,
           "row_counts": j.row_counts, "created_at": iso(j.created_at), "finished_at": iso(j.finished_at),
           "download": None, "errors": j.errors}
    if j.status == JobStatus.done and j.result_s3_key:
        out["download"] = download_url("exports", j.result_s3_key, j.result_s3_key.rsplit("/", 1)[-1])
    return out


@router.post("/exports", status_code=202, summary="Export any table view (XLSX/CSV/PDF) as a background job")
async def create_export(body: ExportIn, ctx: Ctx = ORG_DEP) -> dict:
    if ctx.support_mode or ctx.scope(Cap.export) == "none":
        raise ApiError(403, "forbidden", "Your role cannot export")
    if body.type == "audit" and ctx.role != Role.client_admin:
        raise ApiError(403, "forbidden", "Only client admins can export the audit log")
    params = body.model_dump(exclude={"type", "format"}, mode="json")
    params["visible_user_ids"] = [str(u) for u in (await visible_user_ids(ctx, Cap.export) or [])] or None
    params["requested_role"] = ctx.role.value
    j = ExportJob(id=uuid.uuid4(), tenant_id=ctx.tenant_id, requested_by=ctx.user_id, type=body.type,
                  format=body.format, params=params, status=JobStatus.queued)
    ctx.db.add(j)
    await A.audit_ctx(ctx, A.EXPORT, target_type="export", target_id=j.id, meta={"type": body.type,
                                                                                 "format": body.format})
    from app.workers.queue import enqueue
    tid, jid = str(ctx.tenant_id), str(j.id)
    ctx.extras.setdefault("after_commit", []).append(lambda: enqueue("export_job", tid, jid, job_id=f"export:{jid}"))
    return {"id": jid, "status": "queued"}


@router.get("/exports")
async def list_exports(p: PageParams = Depends(page_params), ctx: Ctx = ORG_DEP) -> dict:
    stmt = select(ExportJob).where(ExportJob.tenant_id == ctx.tenant_id, ExportJob.requested_by == ctx.user_id)
    return await paginate(ctx.db, stmt, p, {"created_at": ExportJob.created_at, "id": ExportJob.id}, "-created_at",
                          export_out)


@router.get("/exports/{export_id}", summary="Export status and pre-signed download link (audited)")
async def get_export(export_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    j = await ctx.db.get(ExportJob, export_id)
    if j is None or j.tenant_id != ctx.tenant_id or (j.requested_by != ctx.user_id and ctx.role != Role.client_admin):
        raise ApiError(404, "not_found", "Export not found")
    out = export_out(j)
    if out["download"]:
        await A.audit_ctx(ctx, A.EXPORT, target_type="export_download", target_id=j.id)
    return out


# ------------------------------------------------------ subscription (read)
@router.get("/subscription", summary="Plan, seats used / paid, period end (changes are requested from Menntun)")
async def subscription(ctx: Ctx = ADMIN_DEP) -> dict:
    from app.services.users import active_telecallers, paid_seats
    cur = await subs.current(ctx.db, ctx.tenant_id)
    return {"plan": ctx.tenant.plan.value, "status": ctx.tenant.status.value,
            "seats_paid": await paid_seats(ctx.db, ctx.tenant),
            "seats_used": await active_telecallers(ctx.db, ctx.tenant_id),
            "period_end": iso(cur.period_end) if cur else None,
            "trial_ends_at": iso(ctx.tenant.trial_ends_at), "subscription_status": cur.status.value if cur else None,
            "how_to_change": "Contact Menntun to change plan or seats."}


# --------------------------------------------------------------- audit log
@router.get("/audit", summary="Tenant audit log (client admin)")
async def tenant_audit(p: PageParams = Depends(page_params), action: str | None = None,
                       actor_id: uuid.UUID | None = None, ctx: Ctx = ADMIN_DEP) -> dict:
    if ctx.support_mode:
        raise ApiError(403, "forbidden", "Not available in support access")
    from app.routes.admin import audit_out
    stmt = select(AuditLog).where(AuditLog.tenant_id == ctx.tenant_id)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if actor_id:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    return await paginate(ctx.db, stmt, p, {"occurred_at": AuditLog.occurred_at, "id": AuditLog.id},
                          "-occurred_at", audit_out)


# -------------------------------------------------------------------- exit
@router.post("/exit", summary="Request full data export, then deletion after 30 days")
async def request_exit(ctx: Ctx = ADMIN_DEP) -> dict:
    if ctx.support_mode:
        raise ApiError(403, "forbidden", "Not available in support access")
    from app.services.tenants import start_exit
    out = await start_exit(ctx.db, ctx, ctx.tenant)
    from app.workers.queue import enqueue
    tid, jid = str(ctx.tenant_id), out["export_job_id"]
    ctx.extras.setdefault("after_commit", []).append(lambda: enqueue("export_job", tid, jid, job_id=f"export:{jid}"))
    return out


_ = Lead
