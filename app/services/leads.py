"""Leads: create with duplicate merge, update with validation, scope,
serialisation with colours, timeline, search, bulk assignment, archive."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import AssignmentRule, CreatedVia, OwnerRole, Role
from app.errors import ApiError
from app.models_calls import Call
from app.models_leads import CustomField, Lead, LeadEvent, LeadOwner, LeadStatus, Note, Project, Tag
from app.models_tenancy import Tenant, User
from app.models_work import Booking, Followup, SiteVisit
from app.redis_client import get_redis, key, safe
from app.services import inbox
from app.services.assignment import add_event, change_owner, pick_assignee
from app.services.listing import iso
from app.services.reference_data import LOST_REASONS, TEMPERATURES
from app.services.tenant_settings import working_hours
from app.utils.phone import InvalidPhone, normalize
from app.utils.time import in_working_hours, local_today, utcnow

EDITABLE = ("name", "alt_phone", "email", "source", "campaign", "project_id", "budget_min", "budget_max", "bhk",
            "purpose", "location_pref", "custom", "temperature", "status", "lost_reason", "opted_out")
FILLABLE = ("name", "alt_phone", "email", "campaign", "project_id", "budget_min", "budget_max", "bhk", "purpose",
            "location_pref")


def lead_colour(lead: Lead, status_colour: str | None = None, now: datetime | None = None) -> tuple[str, str]:
    now = now or utcnow()
    if lead.archived:
        return "grey", "Archived"
    if lead.status in ("Lost", "Junk"):
        return "grey", f"Closed: {lead.status}"
    if lead.status == "Booked":
        return "green", "Booked"
    if lead.hot_flag:
        return "purple", "Diala AI flagged this as a hot lead"
    if lead.next_followup_at and lead.next_followup_at < now:
        return "red", "Follow-up is overdue"
    if lead.status == "New" and lead.first_contact_at is None:
        return "blue", "New lead, not contacted yet"
    if lead.next_followup_at and lead.next_followup_at.date() == now.date():
        return "yellow", "Follow-up due today"
    return status_colour or "blue", f"Status: {lead.status}"


def lead_out(lead: Lead, names: dict[uuid.UUID, str] | None = None, status_colour: str | None = None,
             full: bool = False) -> dict[str, Any]:
    colour, reason = lead_colour(lead, status_colour)
    out = {"id": str(lead.id), "name": lead.name, "phone": lead.phone, "alt_phone": lead.alt_phone,
           "email": lead.email, "source": lead.source, "campaign": lead.campaign,
           "project_id": iso(lead.project_id), "owner_id": iso(lead.owner_id),
           "owner": (names or {}).get(lead.owner_id) if lead.owner_id else None, "status": lead.status,
           "temperature": lead.temperature, "lost_reason": lead.lost_reason, "is_shared": lead.is_shared,
           "archived": lead.archived, "hot_flag": lead.hot_flag, "created_via": lead.created_via.value,
           "first_contact_at": iso(lead.first_contact_at), "last_contact_at": iso(lead.last_contact_at),
           "next_followup_at": iso(lead.next_followup_at), "created_at": iso(lead.created_at),
           "colour": colour, "colour_reason": reason}
    if full:
        out.update({"budget_min": float(lead.budget_min) if lead.budget_min is not None else None,
                    "budget_max": float(lead.budget_max) if lead.budget_max is not None else None,
                    "bhk": lead.bhk, "purpose": lead.purpose, "location_pref": lead.location_pref,
                    "custom": lead.custom, "opted_out": lead.opted_out, "source_history": lead.source_history,
                    "best_time_to_call": lead.best_time_to_call})
    return out


async def user_names(db: AsyncSession, tenant_id: uuid.UUID) -> dict[uuid.UUID, str]:
    return dict((await db.execute(select(User.id, User.name).where(User.tenant_id == tenant_id))).all())


# ----------------------------------------------------------------- scope
async def scope_leads(ctx: Any, stmt: Select[Any]) -> Select[Any]:
    from app.services.scope import visible_user_ids
    stmt = stmt.where(Lead.tenant_id == ctx.tenant_id)
    ids = await visible_user_ids(ctx)
    if ids is None:
        return stmt
    co = exists().where(LeadOwner.lead_id == Lead.id, LeadOwner.user_id.in_(ids))
    if ctx.role == Role.telecaller and not ctx.support_mode:
        return stmt.where(or_(Lead.owner_id == ctx.user_id, co))
    return stmt.where(or_(Lead.owner_id.in_(ids), Lead.owner_id.is_(None), co))


async def get_visible(ctx: Any, lead_id: uuid.UUID) -> Lead:
    lead = (await ctx.db.execute(await scope_leads(ctx, select(Lead).where(Lead.id == lead_id)))).scalars().first()
    if lead is None:
        raise ApiError(404, "not_found", "Lead not found")
    return lead


# ---------------------------------------------------------------- create
def _clean(data: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k in EDITABLE + ("phone",):
        v = data.get(k)
        if isinstance(v, str):
            v = v.strip() or None
        if v is not None:
            out[k] = v
    if out.get("alt_phone"):
        try:
            out["alt_phone"] = normalize(out["alt_phone"])
        except InvalidPhone:
            out.pop("alt_phone")
    for k in ("budget_min", "budget_max"):
        if k in out:
            try:
                out[k] = Decimal(str(out[k]).replace(",", ""))
            except Exception:  # noqa: BLE001
                out.pop(k)
    if "temperature" in out:
        out["temperature"] = str(out["temperature"]).lower()
        if out["temperature"] not in TEMPERATURES:
            out.pop("temperature")
    return out


async def find_by_phone(db: AsyncSession, tenant_id: uuid.UUID, phone: str) -> Lead | None:
    return (await db.execute(select(Lead).where(Lead.tenant_id == tenant_id, or_(Lead.phone == phone,
                                                                                 Lead.alt_phone == phone))
                             .order_by(Lead.phone != phone))).scalars().first()


async def upsert_lead(db: AsyncSession, tenant: Tenant, data: dict[str, Any], *, created_via: CreatedVia,
                      actor_id: uuid.UUID | None, assign_rule: AssignmentRule | str = AssignmentRule.unassigned,
                      assign_user: uuid.UUID | None = None, owner_id: uuid.UUID | None = None,
                      at: datetime | None = None, notify: bool = True,
                      pool: list[uuid.UUID] | None = None) -> tuple[Lead, bool]:
    """Create a lead or merge into the existing one with the same number."""
    try:
        phone = normalize(data.get("phone"))
    except InvalidPhone as exc:
        raise ApiError(400, "invalid_phone", f"Phone number is not valid: {data.get('phone')}") from exc
    vals = _clean(data)
    vals.pop("phone", None)
    now = at or utcnow()
    existing = await find_by_phone(db, tenant.id, phone)
    hist = {"source": vals.get("source"), "campaign": vals.get("campaign"), "via": created_via.value,
            "at": now.isoformat()}
    if existing is not None:
        existing.source_history = [*(existing.source_history or []), hist]
        for k in FILLABLE:
            if vals.get(k) is not None and getattr(existing, k) in (None, ""):
                setattr(existing, k, vals[k])
        if vals.get("custom"):
            existing.custom = {**vals["custom"], **(existing.custom or {})}
        if existing.archived and created_via in (CreatedVia.import_, CreatedVia.portal, CreatedVia.manual):
            existing.archived = False
        await add_event(db, tenant.id, existing.id, "merge", actor_id, hist, at=now)
        if notify and existing.owner_id and created_via not in (CreatedVia.incoming_call, CreatedVia.outgoing_call):
            await inbox.push(db, tenant.id, existing.owner_id, "duplicate_lead",
                             f"Diala noticed {existing.name or existing.phone} came in again"
                             f" from {vals.get('source') or created_via.value}",
                             {"lead_id": str(existing.id), **hist},
                             dedupe_key=f"dup:{existing.id}:{now:%Y%m%d%H%M}")
        return existing, False
    if owner_id is None:
        owner_id = await pick_assignee(db, tenant.id, assign_rule, assign_user, pool=pool)
    lead = Lead(id=uuid.uuid4(), tenant_id=tenant.id, phone=phone, status=vals.pop("status", "New"),
                created_via=created_via, source_history=[hist], owner_id=None, custom=vals.pop("custom", {}) or {},
                in_working_hours=in_working_hours(now, tenant.timezone, working_hours(tenant)), **vals)
    lead.created_at = now
    db.add(lead)
    await db.flush()
    await add_event(db, tenant.id, lead.id, "created", actor_id,
                    {"via": created_via.value, "source": lead.source}, at=now)
    if owner_id:
        await change_owner(db, lead, owner_id, actor_id=actor_id, reason=f"assigned:{created_via.value}",
                           notify=False)
        if notify and created_via not in (CreatedVia.incoming_call, CreatedVia.outgoing_call):
            await inbox.push(db, tenant.id, owner_id, "new_lead", f"New lead: {lead.name or lead.phone}",
                             {"lead_id": str(lead.id), "source": lead.source})
    await safe(get_redis().hincrby(key("live", tenant.id, local_today(tenant.timezone, now)), "leads_created", 1))
    return lead, True


async def validate_status(db: AsyncSession, tenant_id: uuid.UUID, status: str | None, lost_reason: str | None) -> None:
    if status is None:
        return
    ok = (await db.execute(select(LeadStatus.id).where(LeadStatus.tenant_id == tenant_id,
                                                       LeadStatus.name == status))).first()
    if not ok:
        raise ApiError(400, "invalid_status", f"Unknown lead status {status}")
    if status == "Lost":
        if not lost_reason:
            raise ApiError(400, "lost_reason_required", "Choose why this lead was lost")
        custom = set((await db.execute(select(Tag.name).where(Tag.tenant_id == tenant_id,
                                                              Tag.category == "lost_reason"))).scalars())
        if lost_reason not in LOST_REASONS | custom:
            raise ApiError(400, "invalid_lost_reason", "Unknown lost reason")


async def validate_custom(db: AsyncSession, tenant_id: uuid.UUID, custom: dict[str, Any] | None) -> None:
    if not custom:
        return
    fields = {f.name: f for f in (await db.execute(select(CustomField).where(
        CustomField.tenant_id == tenant_id))).scalars()}
    for k, v in custom.items():
        f = fields.get(k)
        if f is None:
            raise ApiError(400, "unknown_custom_field", f"Unknown custom field {k}")
        if f.field_type == "select" and v not in (f.options or []):
            raise ApiError(400, "invalid_custom_value", f"{k} must be one of {f.options}")
        if f.field_type == "number":
            try:
                float(v)
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "invalid_custom_value", f"{k} must be a number") from exc


async def update_lead(db: AsyncSession, ctx: Any, lead: Lead, data: dict[str, Any]) -> Lead:
    vals = {k: v for k, v in data.items() if k in EDITABLE}
    if "temperature" in vals and vals["temperature"] is not None:
        vals["temperature"] = vals["temperature"].lower()
        if vals["temperature"] not in TEMPERATURES:
            raise ApiError(400, "invalid_temperature", "Temperature must be hot, warm or cold")
    new_status = vals.get("status")
    await validate_status(db, lead.tenant_id, new_status, vals.get("lost_reason") or (
        lead.lost_reason if new_status == "Lost" else None))
    await validate_custom(db, lead.tenant_id, vals.get("custom"))
    if "project_id" in vals and vals["project_id"]:
        if (await db.get(Project, vals["project_id"])) is None:
            raise ApiError(400, "invalid_project", "Project not found")
    if "alt_phone" in vals and vals["alt_phone"]:
        try:
            vals["alt_phone"] = normalize(vals["alt_phone"])
        except InvalidPhone as exc:
            raise ApiError(400, "invalid_phone", "Alternate phone is not valid") from exc
    old_status, old_temp = lead.status, lead.temperature
    if "custom" in vals:
        vals["custom"] = {**(lead.custom or {}), **(vals["custom"] or {})}
    for k, v in vals.items():
        setattr(lead, k, v)
    if new_status and new_status != "Lost":
        lead.lost_reason = None
    if new_status and new_status != old_status:
        await add_event(db, lead.tenant_id, lead.id, "status_change", ctx.user_id,
                        {"from": old_status, "to": new_status, "lost_reason": lead.lost_reason})
    if vals.get("temperature") and vals["temperature"] != old_temp:
        await add_event(db, lead.tenant_id, lead.id, "temperature_change", ctx.user_id,
                        {"from": old_temp, "to": vals["temperature"]})
    return lead


async def bulk_assign(ctx: Any, lead_ids: list[uuid.UUID], user_id: uuid.UUID | None, rule: str | None) -> dict:
    from app.services.scope import visible_user_ids
    db = ctx.db
    leads = (await db.execute(await scope_leads(ctx, select(Lead).where(Lead.id.in_(lead_ids))))).scalars().all()
    pool = None
    if ctx.role == Role.manager:
        ids = await visible_user_ids(ctx)
        pool = [u for u in (await db.execute(select(User.id).where(
            User.id.in_(ids or []), User.role == Role.telecaller, User.status == "active"))).scalars()]
        if user_id and user_id not in (ids or []):
            raise ApiError(403, "forbidden", "Managers assign within their team only")
    if user_id:
        u = await db.get(User, user_id)
        if u is None or u.tenant_id != ctx.tenant_id or u.status.value != "active":
            raise ApiError(400, "invalid_user", "Choose an active user")
    moved = 0
    for lead in leads:
        target = user_id if user_id else await pick_assignee(db, ctx.tenant_id, rule or "round_robin", pool=pool)
        if target != lead.owner_id:
            await change_owner(db, lead, target, actor_id=ctx.user_id, reason="bulk_assign")
            moved += 1
    from app.services import audit as A
    await A.audit_ctx(ctx, A.LEAD_REASSIGNED, target_type="leads", target_id=None,
                      meta={"count": moved, "to": str(user_id) if user_id else rule})
    return {"requested": len(lead_ids), "found": len(leads), "moved": moved}


# --------------------------------------------------------------- timeline
def _recording_endpoint(ctx: Any, c: Call) -> str | None:
    """Where this viewer can fetch a playable URL. Telecallers (Android app) may
    play only their own calls' recordings; dashboard roles use the org route."""
    if c.recording_status.value != "uploaded":
        return None
    if getattr(ctx, "client", None) == "app":
        return f"/api/v1/app/calls/{c.id}/recording-url" if c.user_id == ctx.user_id else None
    return f"/api/v1/org/calls/{c.id}/recording-url"


async def timeline(ctx: Any, lead: Lead, limit: int = 200) -> dict[str, Any]:
    db = ctx.db
    names = await user_names(db, lead.tenant_id)
    calls = {c.id: c for c in (await db.execute(select(Call).where(Call.lead_id == lead.id)
                                                .order_by(Call.started_at.desc()).limit(limit))).scalars()}
    items: list[dict[str, Any]] = []
    for c in calls.values():
        items.append({"type": "call", "at": iso(c.started_at), "id": str(c.id), "user": names.get(c.user_id),
                      "user_id": str(c.user_id), "channel": c.channel.value, "direction": c.direction.value,
                      "duration_seconds": c.duration_seconds, "result_tag": c.result_tag,
                      "recording_status": c.recording_status.value,
                      "recording_url_endpoint": _recording_endpoint(ctx, c),
                      "summary": (c.summary or {}).get("summary") if c.summary else None,
                      "sentiment": c.sentiment, "next_step": c.next_step, "script_score": c.script_score,
                      "is_callback": c.is_callback})
    for f in (await db.execute(select(Followup).where(Followup.lead_id == lead.id))).scalars():
        items.append({"type": "followup", "at": iso(f.due_at), "id": str(f.id), "user": names.get(f.user_id),
                      "followup_type": f.type.value, "status": f.status.value, "done_at": iso(f.done_at),
                      "note": f.note})
    for v in (await db.execute(select(SiteVisit).where(SiteVisit.lead_id == lead.id))).scalars():
        items.append({"type": "site_visit", "at": iso(v.checkin_at or v.scheduled_at), "id": str(v.id),
                      "user": names.get(v.user_id), "scheduled_at": iso(v.scheduled_at),
                      "checkin_at": iso(v.checkin_at), "outcome": v.outcome})
    for n in (await db.execute(select(Note).where(Note.lead_id == lead.id))).scalars():
        items.append({"type": "note", "at": iso(n.created_at), "id": str(n.id), "user": names.get(n.author_id),
                      "body": n.body, "mentions": n.mentions, "call_id": iso(n.call_id)})
    for b in (await db.execute(select(Booking).where(Booking.lead_id == lead.id))).scalars():
        items.append({"type": "booking", "at": iso(b.created_at), "id": str(b.id), "user": names.get(b.user_id),
                      "unit": b.unit, "booking_value": float(b.booking_value), "booked_on": iso(b.booked_on),
                      "cancelled": b.cancelled})
    skip = {"call", "followup", "site_visit", "note", "booking"}
    for e in (await db.execute(select(LeadEvent).where(LeadEvent.lead_id == lead.id)
                               .order_by(LeadEvent.occurred_at.desc()).limit(limit))).scalars():
        if e.type in skip:
            continue
        payload = dict(e.payload or {})
        for k in ("from", "to", "owner_id", "other_user_id", "user_id"):
            v = payload.get(k)
            if isinstance(v, str) and len(v) == 36:
                try:
                    payload[f"{k}_name"] = names.get(uuid.UUID(v))
                except ValueError:
                    pass
        items.append({"type": e.type, "at": iso(e.occurred_at), "id": str(e.id), "user": names.get(e.actor_id),
                      "payload": payload})
    items.sort(key=lambda x: x["at"] or "", reverse=True)
    return {"lead": lead_out(lead, names, full=True), "items": items[:limit]}


async def search(ctx: Any, q: str, limit: int = 20) -> dict[str, Any]:
    q = q.strip()
    if len(q) < 2:
        raise ApiError(400, "query_too_short", "Type at least 2 characters")
    digits = "".join(ch for ch in q if ch.isdigit())
    conds = [Lead.name.ilike(f"%{q}%")]
    if len(digits) >= 4:
        conds += [Lead.phone.like(f"%{digits[-10:]}%"), Lead.alt_phone.like(f"%{digits[-10:]}%")]
    stmt = await scope_leads(ctx, select(Lead).where(or_(*conds)))
    leads = (await ctx.db.execute(stmt.order_by(Lead.last_contact_at.desc().nulls_last()).limit(limit))).scalars().all()
    names = await user_names(ctx.db, ctx.tenant_id)
    out = []
    for lead in leads:
        recent = (await ctx.db.execute(select(Call).where(Call.lead_id == lead.id)
                                       .order_by(Call.started_at.desc()).limit(3))).scalars().all()
        out.append({**lead_out(lead, names), "recent_calls": [
            {"id": str(c.id), "started_at": iso(c.started_at), "direction": c.direction.value,
             "duration_seconds": c.duration_seconds, "user": names.get(c.user_id), "result_tag": c.result_tag}
            for c in recent]})
    return {"query": q, "items": out}


def untouched_filter(days: int, now: datetime | None = None) -> Any:
    cutoff = (now or utcnow()) - timedelta(days=days)
    return and_(or_(Lead.last_contact_at.is_(None), Lead.last_contact_at < cutoff), Lead.created_at < cutoff)


_ = func
