"""Tenant settings and lookups. Client admins set; managers may only suggest."""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Response
from sqlalchemy import select

from app.deps import ADMIN_ONLY, ORG, Ctx, tenant_roles
from app.enums import Role
from app.errors import ApiError
from app.models_leads import CustomField, LeadCaptureKey, LeadStatus, Project, Tag
from app.models_work import CommissionSlab, Target
from app.schemas.org import (CaptureKeyIn, CommissionSlabIn, CustomFieldIn, LookupIn, ProjectIn, SettingsIn,
                             SuggestionIn, TargetIn)
from app.services import audit as A
from app.services import inbox
from app.services.commission import validate_rules
from app.services.listing import iso
from app.services.tenant_settings import effective
from app.services.tenants import tenant_out
from app.utils import crypto
from app.utils.time import WEEKDAYS, parse_hhmm, tz

router = APIRouter(prefix="/org/settings", tags=["org-settings"])
ORG_DEP = Depends(tenant_roles(*ORG))
ADMIN_DEP = Depends(tenant_roles(*ADMIN_ONLY))
TENANT_FIELDS = {"timezone", "summary_language", "working_hours"}


def _validate_hours(wh: dict[str, Any]) -> None:
    for d, v in wh.items():
        if d not in WEEKDAYS or not isinstance(v, dict):
            raise ApiError(400, "invalid_working_hours", f"Unknown weekday {d}")
        if not v.get("off"):
            try:
                if parse_hhmm(v["start"]) >= parse_hhmm(v["end"]):
                    raise ValueError
            except (KeyError, ValueError) as exc:
                raise ApiError(400, "invalid_working_hours", f"{d}: start must be before end (HH:MM)") from exc


@router.get("", summary="Effective tenant settings (defaults merged)")
async def get_settings_(ctx: Ctx = ORG_DEP) -> dict:
    t = tenant_out(ctx.tenant)
    return {"tenant": {k: t[k] for k in ("id", "name", "timezone", "summary_language", "working_hours", "plan")},
            "settings": effective(ctx.tenant.settings)}


@router.patch("", summary="Update settings (client admin)")
async def update_settings(body: SettingsIn, ctx: Ctx = ADMIN_DEP) -> dict:
    data = body.model_dump(exclude_unset=True)
    t = ctx.tenant
    if "timezone" in data:
        try:
            tz(data["timezone"])
        except Exception as exc:  # noqa: BLE001
            raise ApiError(400, "invalid_timezone", "Unknown timezone") from exc
    if "working_hours" in data:
        _validate_hours(data["working_hours"])
        data["working_hours"] = {**(t.working_hours or {}), **data["working_hours"]}
    if "auto_reassign" in data:
        ar = data["auto_reassign"]
        if int(ar.get("days", 7)) < 2:
            raise ApiError(400, "invalid_auto_reassign", "Auto-reassign needs at least 2 days")
    for k in TENANT_FIELDS & data.keys():
        setattr(t, k, data.pop(k))
    if data:
        merged = dict(t.settings or {})
        for k, v in data.items():
            merged[k] = {**merged.get(k, {}), **v} if isinstance(v, dict) and isinstance(merged.get(k), dict) else v
        t.settings = merged
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="tenant_settings", target_id=t.id,
                      meta={"fields": sorted(body.model_dump(exclude_unset=True))})
    return await get_settings_(ctx)


@router.post("/suggestions", status_code=201, summary="Manager suggests a settings change to the client admins")
async def suggest(body: SuggestionIn, ctx: Ctx = ORG_DEP) -> dict:
    if ctx.role != Role.manager:
        raise ApiError(400, "admins_edit_directly", "Client admins can change settings directly")
    ids = await inbox.client_admin_ids(ctx.db, ctx.tenant_id)
    await inbox.push_many(ctx.db, ctx.tenant_id, ids, "settings_suggestion",
                          f"{ctx.user.name} suggests a change to {body.area}",
                          {"area": body.area, "suggestion": body.suggestion, "from": str(ctx.user_id)})
    return {"sent_to": len(ids)}


# ---------------------------------------------------------------- projects
def _proj(p: Project) -> dict:
    return {"id": str(p.id), "name": p.name, "location": p.location, "active": p.active}


@router.get("/projects")
async def list_projects(ctx: Ctx = ORG_DEP) -> list[dict]:
    return [_proj(p) for p in (await ctx.db.execute(select(Project).where(Project.tenant_id == ctx.tenant_id)
                                                    .order_by(Project.name))).scalars()]


@router.post("/projects", status_code=201)
async def create_project(body: ProjectIn, ctx: Ctx = ADMIN_DEP) -> dict:
    p = Project(id=uuid.uuid4(), tenant_id=ctx.tenant_id, **body.model_dump())
    ctx.db.add(p)
    await ctx.db.flush()
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="project", target_id=p.id)
    return _proj(p)


@router.put("/projects/{project_id}")
async def update_project(project_id: uuid.UUID, body: ProjectIn, ctx: Ctx = ADMIN_DEP) -> dict:
    p = await ctx.db.get(Project, project_id)
    if p is None or p.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Project not found")
    for k, v in body.model_dump().items():
        setattr(p, k, v)
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="project", target_id=p.id)
    return _proj(p)


# ----------------------------------------------- statuses, tags, custom fields
def _lk(x: Any) -> dict:
    out = {"id": str(x.id), "name": x.name, "colour": x.colour, "order": x.order, "system": x.system}
    if isinstance(x, Tag):
        out["category"] = x.category
    if isinstance(x, LeadStatus):
        out["is_closed"] = x.is_closed
    return out


@router.get("/lead-statuses")
async def list_statuses(ctx: Ctx = ORG_DEP) -> list[dict]:
    return [_lk(s) for s in (await ctx.db.execute(select(LeadStatus).where(LeadStatus.tenant_id == ctx.tenant_id)
                                                  .order_by(LeadStatus.order))).scalars()]


@router.post("/lead-statuses", status_code=201)
async def add_status(body: LookupIn, ctx: Ctx = ADMIN_DEP) -> dict:
    s = LeadStatus(id=uuid.uuid4(), tenant_id=ctx.tenant_id, system=False, name=body.name, colour=body.colour,
                   order=body.order, is_closed=body.is_closed)
    ctx.db.add(s)
    await ctx.db.flush()
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="lead_status", target_id=s.id)
    return _lk(s)


@router.get("/tags")
async def list_tags(category: str | None = None, ctx: Ctx = ORG_DEP) -> list[dict]:
    stmt = select(Tag).where(Tag.tenant_id == ctx.tenant_id).order_by(Tag.category, Tag.order)
    if category:
        stmt = stmt.where(Tag.category == category)
    return [_lk(t) for t in (await ctx.db.execute(stmt)).scalars()]


@router.post("/tags", status_code=201, summary="Add a custom tag (system tags cannot be deleted)")
async def add_tag(body: LookupIn, ctx: Ctx = ADMIN_DEP) -> dict:
    t = Tag(id=uuid.uuid4(), tenant_id=ctx.tenant_id, system=False, category=body.category or "custom",
            name=body.name, colour=body.colour, order=body.order)
    ctx.db.add(t)
    await ctx.db.flush()
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="tag", target_id=t.id)
    return _lk(t)


@router.delete("/lookups/{kind}/{item_id}", status_code=204, response_class=Response, response_model=None,
                summary="Delete a custom status / tag / field (kind: tags, lead-statuses, custom-fields)")
async def delete_lookup(kind: str, item_id: uuid.UUID, ctx: Ctx = ADMIN_DEP) -> None:
    model = {"tags": Tag, "lead-statuses": LeadStatus, "custom-fields": CustomField}.get(kind)
    if model is None:
        raise ApiError(404, "not_found", "Unknown list")
    obj = await ctx.db.get(model, item_id)
    if obj is None or obj.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Not found")
    if obj.system:
        raise ApiError(409, "system_item", "System items cannot be deleted")
    await ctx.db.delete(obj)
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type=kind, target_id=item_id, meta={"deleted": True})


@router.get("/custom-fields")
async def list_fields(ctx: Ctx = ORG_DEP) -> list[dict]:
    rows = (await ctx.db.execute(select(CustomField).where(CustomField.tenant_id == ctx.tenant_id)
                                 .order_by(CustomField.order))).scalars()
    return [{"id": str(f.id), "name": f.name, "label": f.label, "field_type": f.field_type, "options": f.options,
             "order": f.order, "system": f.system} for f in rows]


@router.post("/custom-fields", status_code=201)
async def add_field(body: CustomFieldIn, ctx: Ctx = ADMIN_DEP) -> dict:
    f = CustomField(id=uuid.uuid4(), tenant_id=ctx.tenant_id, system=False, **body.model_dump())
    ctx.db.add(f)
    await ctx.db.flush()
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="custom_field", target_id=f.id)
    return {"id": str(f.id), **body.model_dump()}


# ------------------------------------------------------------------ targets
def _target(t: Target) -> dict:
    return {"id": str(t.id), "scope": t.scope.value, "scope_id": str(t.scope_id), "period": t.period.value,
            "metric": t.metric, "value": float(t.value), "effective_from": t.effective_from.isoformat()}


@router.get("/targets")
async def list_targets(ctx: Ctx = ORG_DEP) -> list[dict]:
    rows = (await ctx.db.execute(select(Target).where(Target.tenant_id == ctx.tenant_id)
                                 .order_by(Target.effective_from.desc()))).scalars()
    return [_target(t) for t in rows]


@router.post("/targets", status_code=201, summary="Set a day/week/month target for a user or team")
async def set_target(body: TargetIn, ctx: Ctx = ADMIN_DEP) -> dict:
    from sqlalchemy.dialects.postgresql import insert
    vals = body.model_dump()
    stmt = insert(Target).values(id=uuid.uuid4(), tenant_id=ctx.tenant_id, **vals).on_conflict_do_update(
        index_elements=["tenant_id", "scope", "scope_id", "period", "metric", "effective_from"],
        set_={"value": body.value}).returning(Target.id)
    tid = (await ctx.db.execute(stmt)).scalar()
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="target", target_id=tid,
                      meta={k: str(v) for k, v in vals.items()})
    t = await ctx.db.get(Target, tid)
    await ctx.db.refresh(t)
    return _target(t)  # type: ignore[arg-type]


@router.delete("/targets/{target_id}", status_code=204, response_class=Response, response_model=None)
async def delete_target(target_id: uuid.UUID, ctx: Ctx = ADMIN_DEP) -> None:
    t = await ctx.db.get(Target, target_id)
    if t is None or t.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Target not found")
    await ctx.db.delete(t)
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="target", target_id=target_id, meta={"deleted": True})


# ------------------------------------------------------- commission slabs
@router.get("/commission-slabs")
async def list_slabs(ctx: Ctx = ORG_DEP) -> list[dict]:
    rows = (await ctx.db.execute(select(CommissionSlab).where(CommissionSlab.tenant_id == ctx.tenant_id))).scalars()
    return [{"id": str(s.id), "name": s.name, "rules": s.rules} for s in rows]


@router.post("/commission-slabs", status_code=201)
async def add_slab(body: CommissionSlabIn, ctx: Ctx = ADMIN_DEP) -> dict:
    validate_rules(body.rules)
    s = CommissionSlab(id=uuid.uuid4(), tenant_id=ctx.tenant_id, name=body.name, rules=body.rules)
    ctx.db.add(s)
    await ctx.db.flush()
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="commission_slab", target_id=s.id)
    return {"id": str(s.id), "name": s.name, "rules": s.rules}


@router.put("/commission-slabs/{slab_id}")
async def update_slab(slab_id: uuid.UUID, body: CommissionSlabIn, ctx: Ctx = ADMIN_DEP) -> dict:
    validate_rules(body.rules)
    s = await ctx.db.get(CommissionSlab, slab_id)
    if s is None or s.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Slab not found")
    s.name, s.rules = body.name, body.rules
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="commission_slab", target_id=s.id)
    from app.services.commission import recompute_for_slab
    await recompute_for_slab(ctx.db, ctx.tenant_id, s.id)
    return {"id": str(s.id), "name": s.name, "rules": s.rules}


# --------------------------------------------------------- lead capture keys
def _key_out(k: LeadCaptureKey) -> dict:
    return {"id": str(k.id), "name": k.name, "key_prefix": k.key_prefix, "source": k.source,
            "default_project_id": iso(k.default_project_id), "assignment_rule": k.assignment_rule.value,
            "assign_user_id": iso(k.assign_user_id), "active": k.active, "last_used_at": iso(k.last_used_at)}


@router.get("/lead-capture-keys")
async def list_keys(ctx: Ctx = ADMIN_DEP) -> list[dict]:
    rows = (await ctx.db.execute(select(LeadCaptureKey).where(LeadCaptureKey.tenant_id == ctx.tenant_id))).scalars()
    return [_key_out(k) for k in rows]


async def _new_key(ctx: Ctx, k: LeadCaptureKey) -> str:
    raw = "dlc_" + crypto.new_token(30)
    k.key_prefix = raw[:12]
    k.key_hash = crypto.hash_token(raw)
    return raw


@router.post("/lead-capture-keys", status_code=201, summary="Create a lead-capture API key (shown once)")
async def create_key(body: CaptureKeyIn, ctx: Ctx = ADMIN_DEP) -> dict:
    if body.assignment_rule.value == "fixed_user" and not body.assign_user_id:
        raise ApiError(400, "assign_user_required", "Choose the user for fixed assignment")
    k = LeadCaptureKey(id=uuid.uuid4(), tenant_id=ctx.tenant_id, **body.model_dump(), active=True)
    raw = await _new_key(ctx, k)
    ctx.db.add(k)
    await ctx.db.flush()
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="lead_capture_key", target_id=k.id, meta={"created": True})
    from app.config import get_settings
    return {**_key_out(k), "api_key": raw,
            "endpoint": f"{get_settings().API_BASE_URL}/api/v1/webhooks/leads/{raw}",
            "note": "Shown once. Store it in your website / portal integration."}


@router.post("/lead-capture-keys/{key_id}/rotate", summary="Rotate a key (old key stops working)")
async def rotate_key(key_id: uuid.UUID, ctx: Ctx = ADMIN_DEP) -> dict:
    k = await ctx.db.get(LeadCaptureKey, key_id)
    if k is None or k.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Key not found")
    raw = await _new_key(ctx, k)
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="lead_capture_key", target_id=k.id, meta={"rotated": True})
    from app.config import get_settings
    return {**_key_out(k), "api_key": raw,
            "endpoint": f"{get_settings().API_BASE_URL}/api/v1/webhooks/leads/{raw}"}


@router.post("/lead-capture-keys/{key_id}/deactivate")
async def deactivate_key(key_id: uuid.UUID, ctx: Ctx = ADMIN_DEP) -> dict:
    k = await ctx.db.get(LeadCaptureKey, key_id)
    if k is None or k.tenant_id != ctx.tenant_id:
        raise ApiError(404, "not_found", "Key not found")
    k.active = False
    await A.audit_ctx(ctx, A.SETTINGS_CHANGED, target_type="lead_capture_key", target_id=k.id, meta={"active": False})
    return _key_out(k)
