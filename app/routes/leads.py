"""Leads for client admins and managers: CRUD, import, assignment, archive,
Customer 360 timeline, global search, shared-customer decisions."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from sqlalchemy import exists, or_, select

from app.bootstrap import s3_storage
from app.deps import ORG, Ctx, tenant_roles
from app.enums import AssignmentRule, CreatedVia, JobStatus, Role, SharedDecision
from app.errors import ApiError
from app.models_leads import ImportJob, Lead, LeadStatus, SharedCustomerEvent
from app.schemas.leads import ArchiveIn, BulkAssignIn, LeadCreateIn, LeadUpdateIn, SharedDecisionIn
from app.services import leads as svc
from app.services import shared as shared_svc
from app.services.lead_import import sniff_and_validate
from app.services.listing import (PageParams, RawFilters, global_filters, iso, page_params, paginate,
                                  resolve_filters)
from app.services.policy import Cap
from app.services.scope import visible_user_ids
from app.utils.presign import download_url

router = APIRouter(prefix="/org", tags=["leads"])
ORG_DEP = Depends(tenant_roles(*ORG))

LEAD_EXAMPLE = {"id": "5d1f...", "name": "Rahul Sharma", "phone": "+919876543210", "source": "99acres",
                "owner": "Ravi", "status": "Interested", "temperature": "hot", "colour": "purple",
                "colour_reason": "Diala AI flagged this as a hot lead", "next_followup_at": "2026-12-18T05:30:00Z"}


def ex(example: object) -> dict:
    return {200: {"content": {"application/json": {"example": example}}}}


def _manage(ctx: Ctx) -> None:
    if ctx.support_mode or ctx.scope(Cap.manage_leads) == "none":
        raise ApiError(403, "forbidden", "Your role cannot change leads")


async def _colours(ctx: Ctx) -> dict[str, str]:
    return dict((await ctx.db.execute(select(LeadStatus.name, LeadStatus.colour).where(
        LeadStatus.tenant_id == ctx.tenant_id))).all())


@router.get("/leads", responses=ex({"items": [LEAD_EXAMPLE], "page": 1, "size": 50, "total": 1, "has_more": False}),
            summary="Leads with filters; global filters apply to created date")
async def list_leads(p: PageParams = Depends(page_params), f: RawFilters = Depends(global_filters),
                     status: str | None = None, temperature: str | None = None, owner_id: uuid.UUID | None = None,
                     unassigned: bool = False, archived: bool = False,
                     untouched_days: int | None = Query(None, ge=1, le=365), shared: bool | None = None,
                     q: str | None = Query(None, max_length=100), ctx: Ctx = ORG_DEP) -> dict:
    stmt = await svc.scope_leads(ctx, select(Lead))
    stmt = stmt.where(Lead.archived.is_(archived))
    if f.range or f.date_from or f.date_to:
        flt = resolve_filters(f, ctx.tz)
        stmt = stmt.where(Lead.created_at >= flt.start, Lead.created_at < flt.end)
    if f.project_id:
        stmt = stmt.where(Lead.project_id == f.project_id)
    if f.source:
        stmt = stmt.where(Lead.source == f.source)
    if f.user_id or owner_id:
        stmt = stmt.where(Lead.owner_id == (owner_id or f.user_id))
    if f.team_id:
        from app.models_tenancy import User
        stmt = stmt.where(Lead.owner_id.in_(select(User.id).where(User.team_id == f.team_id)))
    if unassigned:
        stmt = stmt.where(Lead.owner_id.is_(None))
    if status:
        stmt = stmt.where(Lead.status == status)
    if temperature:
        stmt = stmt.where(Lead.temperature == temperature.lower())
    if untouched_days:
        stmt = stmt.where(svc.untouched_filter(untouched_days))
    if shared is not None:
        stmt = stmt.where(Lead.is_shared.is_(shared))
    if q:
        stmt = stmt.where(or_(Lead.name.ilike(f"%{q}%"), Lead.phone.like(f"%{''.join(c for c in q if c.isdigit())}%")
                              if any(c.isdigit() for c in q) else Lead.name.ilike(f"%{q}%")))
    names = await svc.user_names(ctx.db, ctx.tenant_id)
    colours = await _colours(ctx)
    return await paginate(ctx.db, stmt, p, {"created_at": Lead.created_at, "last_contact_at": Lead.last_contact_at,
                                            "next_followup_at": Lead.next_followup_at, "name": Lead.name,
                                            "status": Lead.status, "id": Lead.id}, "-created_at",
                          lambda x: svc.lead_out(x, names, colours.get(x.status)))


@router.post("/leads", status_code=201, summary="Create a lead (an existing number is merged, never duplicated)")
async def create_lead(body: LeadCreateIn, ctx: Ctx = ORG_DEP) -> dict:
    _manage(ctx)
    data = body.model_dump(exclude_none=True)
    owner = data.pop("owner_id", None)
    rule = data.pop("assignment_rule", None) or AssignmentRule.round_robin
    if owner:
        ids = await visible_user_ids(ctx)
        if ids is not None and owner not in ids:
            raise ApiError(403, "forbidden", "Managers assign within their team only")
    pool = None
    if ctx.role == Role.manager and not owner:
        from app.services.assignment import active_telecallers
        ids = await visible_user_ids(ctx)
        pool = [u for u in await active_telecallers(ctx.db, ctx.tenant_id) if ids is None or u in ids]
    await svc.validate_custom(ctx.db, ctx.tenant_id, data.get("custom"))
    lead, created = await svc.upsert_lead(ctx.db, ctx.tenant, data, created_via=CreatedVia.manual,
                                          actor_id=ctx.user_id, assign_rule=rule, owner_id=owner, pool=pool)
    names = await svc.user_names(ctx.db, ctx.tenant_id)
    return {**svc.lead_out(lead, names, full=True), "merged_into_existing": not created}


# ---------------------------------------------------------------- imports
def _job_out(j: ImportJob) -> dict:
    out = {"id": str(j.id), "status": j.status.value, "row_counts": j.row_counts, "errors": j.errors[:200],
           "error_count": len(j.errors), "created_at": iso(j.created_at), "finished_at": iso(j.finished_at),
           "options": j.options, "errors_file": None}
    if j.result_s3_key:
        out["errors_file"] = download_url("exports", j.result_s3_key, "import-errors.csv")
    return out


@router.post("/leads/import", status_code=202, summary="Upload CSV/XLSX (<= 10 MB); runs as a background job")
async def import_leads(file: UploadFile = File(...), assignment_rule: AssignmentRule = Form(AssignmentRule.round_robin),
                       assign_user_id: uuid.UUID | None = Form(None), default_source: str | None = Form(None),
                       ctx: Ctx = ORG_DEP) -> dict:
    _manage(ctx)
    data = await file.read(10 * 1024 * 1024 + 1)
    kind = sniff_and_validate(file.filename or "", data)
    ids = await visible_user_ids(ctx)
    if assign_user_id and ids is not None and assign_user_id not in ids:
        raise ApiError(403, "forbidden", "Managers assign within their team only")
    if assignment_rule == AssignmentRule.fixed_user and not assign_user_id:
        raise ApiError(400, "assign_user_required", "Choose the user for fixed assignment")
    options = {"assignment_rule": assignment_rule.value, "assign_user_id": str(assign_user_id) if assign_user_id
               else None, "default_source": default_source, "filename": file.filename}
    if ctx.role == Role.manager:
        from app.services.assignment import active_telecallers
        options["pool"] = [str(u) for u in await active_telecallers(ctx.db, ctx.tenant_id) if u in (ids or [])]
    job = ImportJob(id=uuid.uuid4(), tenant_id=ctx.tenant_id, requested_by=ctx.user_id, type="leads",
                    status=JobStatus.queued, options=options)
    job.file_s3_key = f"t/{ctx.tenant_id}/imports/{job.id}/source.{kind}"
    await s3_storage.put_bytes("exports", job.file_s3_key, data,
                               "text/csv" if kind == "csv" else
                               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    ctx.db.add(job)
    from app.workers.queue import enqueue
    tid, jid = str(ctx.tenant_id), str(job.id)
    ctx.extras.setdefault("after_commit", []).append(lambda: enqueue("lead_import", tid, jid, job_id=f"import:{jid}"))
    return {"id": jid, "status": "queued"}


@router.get("/leads/imports")
async def list_imports(p: PageParams = Depends(page_params), ctx: Ctx = ORG_DEP) -> dict:
    stmt = select(ImportJob).where(ImportJob.tenant_id == ctx.tenant_id)
    if ctx.role == Role.manager:
        stmt = stmt.where(ImportJob.requested_by == ctx.user_id)
    return await paginate(ctx.db, stmt, p, {"created_at": ImportJob.created_at, "id": ImportJob.id},
                          "-created_at", _job_out)


@router.get("/leads/imports/{job_id}", responses=ex({"id": "...", "status": "done", "row_counts": {
    "total": 1000, "created": 812, "merged_existing": 103, "duplicates_in_file": 51, "invalid": 34},
    "errors": [{"row": 17, "error": "invalid phone: '12345'"}]}))
async def get_import(job_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    j = await ctx.db.get(ImportJob, job_id)
    if j is None or j.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Import not found")
    return _job_out(j)


@router.get("/leads/{lead_id}")
async def get_lead(lead_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    lead = await svc.get_visible(ctx, lead_id)
    return svc.lead_out(lead, await svc.user_names(ctx.db, ctx.tenant_id), (await _colours(ctx)).get(lead.status),
                        full=True)


@router.patch("/leads/{lead_id}")
async def update_lead(lead_id: uuid.UUID, body: LeadUpdateIn, ctx: Ctx = ORG_DEP) -> dict:
    _manage(ctx)
    lead = await svc.get_visible(ctx, lead_id)
    await svc.update_lead(ctx.db, ctx, lead, body.model_dump(exclude_unset=True))
    return svc.lead_out(lead, await svc.user_names(ctx.db, ctx.tenant_id), full=True)


@router.post("/leads/bulk-assign", summary="Assign / reassign leads to a user or round robin")
async def bulk_assign(body: BulkAssignIn, ctx: Ctx = ORG_DEP) -> dict:
    _manage(ctx)
    if not body.user_id and not body.rule:
        raise ApiError(400, "target_required", "Choose a user or round_robin")
    return await svc.bulk_assign(ctx, body.lead_ids, body.user_id, body.rule)


@router.post("/leads/archive", summary="Archive or unarchive leads (no deletes)")
async def archive(body: ArchiveIn, ctx: Ctx = ORG_DEP) -> dict:
    _manage(ctx)
    leads = (await ctx.db.execute(await svc.scope_leads(ctx, select(Lead).where(Lead.id.in_(body.lead_ids)))
                                  )).scalars().all()
    from app.services.assignment import add_event
    for lead in leads:
        if lead.archived != body.archived:
            lead.archived = body.archived
            await add_event(ctx.db, ctx.tenant_id, lead.id, "archived" if body.archived else "unarchived",
                            ctx.user_id)
    return {"updated": len(leads)}


# ----------------------------------------------------- customer 360 / search
@router.get("/customers/{lead_id}/timeline", summary="Customer 360: calls, summaries, follow-ups, visits, notes, "
                                                     "owner changes, shared events")
async def timeline(lead_id: uuid.UUID, ctx: Ctx = ORG_DEP) -> dict:
    return await svc.timeline(ctx, await svc.get_visible(ctx, lead_id))


@router.get("/search", summary="Search leads by name or phone; returns recent calls")
async def search(q: str = Query(min_length=2, max_length=100), ctx: Ctx = ORG_DEP) -> dict:
    return await svc.search(ctx, q)


# ------------------------------------------------------- shared customers
@router.post("/shared-customers/{event_id}/decide", summary="Keep, hand over or co-own a shared customer")
async def decide_shared(event_id: uuid.UUID, body: SharedDecisionIn, ctx: Ctx = ORG_DEP) -> dict:
    if ctx.support_mode or ctx.scope(Cap.decide_shared) == "none":
        raise ApiError(403, "forbidden", "Your role cannot decide this")
    ev = await ctx.db.get(SharedCustomerEvent, event_id)
    if ev is None or ev.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Not found")
    ids = await visible_user_ids(ctx, Cap.decide_shared)
    if ids is not None and ev.original_owner_id not in ids and ev.other_user_id not in ids:
        raise ApiError(404, "not_found", "Not found")
    return await shared_svc.decide(ctx.db, ctx, ev, SharedDecision(body.decision))


_ = exists
