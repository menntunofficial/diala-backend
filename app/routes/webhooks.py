"""Lead-capture API for websites and property portals.

``POST /api/v1/webhooks/leads/{tenant_key}`` with the documented JSON
(``CapturePayload``). The key is a per-tenant secret from
``lead_capture_keys`` (created / rotated by the client admin). Every delivery
is de-duplicated through ``webhook_events`` (``event_id`` or a hash of the
payload), so portal retries never create duplicates. The lead is normalised,
merged with an existing number, assigned by the key's rule and the
speed-to-lead clock starts at receipt.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.database import admin_session, tenant_session
from app.enums import CreatedVia, WebhookSource
from app.errors import ApiError
from app.models_leads import LeadCaptureKey, Note, Project
from app.models_ops import WebhookEvent
from app.models_tenancy import Tenant
from app.schemas.leads import CapturePayload
from app.services.leads import upsert_lead
from app.utils import crypto
from app.utils.time import utcnow

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

_UNITS = {"crore": Decimal(10_000_000), "cr": Decimal(10_000_000), "lakh": Decimal(100_000),
          "lac": Decimal(100_000), "lakhs": Decimal(100_000), "l": Decimal(100_000), "k": Decimal(1000)}


def parse_inr(text: str | None) -> tuple[Decimal | None, Decimal | None]:
    """'75 lakh' -> (None, 7500000); '60-70 lakh' -> (6000000, 7000000); '1.2 Cr' -> 12000000."""
    if not text:
        return None, None
    t = text.lower().replace(",", "").replace("₹", "").replace("rs.", "").replace("rs", "").strip()
    m = re.match(r"^\s*([\d.]+)\s*(?:-|to)\s*([\d.]+)\s*([a-z]*)\s*$", t)
    if m:
        unit = _UNITS.get(m.group(3), Decimal(1))
        return Decimal(m.group(1)) * unit, Decimal(m.group(2)) * unit
    m = re.match(r"^\s*([\d.]+)\s*([a-z]*)\s*$", t)
    if m:
        try:
            return None, Decimal(m.group(1)) * _UNITS.get(m.group(2), Decimal(1))
        except Exception:  # noqa: BLE001
            return None, None
    return None, None


RETRY_STUCK_AFTER_SECONDS = 120


async def _mark_failed(ev_id: str, error: str) -> None:
    async with admin_session() as db:
        ev = (await db.execute(select(WebhookEvent).where(WebhookEvent.source == WebhookSource.lead_capture,
                                                          WebhookEvent.event_id == ev_id))).scalars().first()
        if ev:
            ev.status, ev.error, ev.processed_at = "failed", (error or "")[:500], utcnow()


@router.post("/leads/{tenant_key}", status_code=201, responses={201: {"content": {"application/json": {
    "example": {"lead_id": "5d1f...", "created": True, "duplicate_event": False}}}}},
    summary="Lead-capture API (per-tenant key in the URL)")
async def capture(tenant_key: str, body: CapturePayload) -> JSONResponse:
    if not tenant_key.startswith("dlc_") or len(tenant_key) > 80:
        raise ApiError(401, "invalid_key", "Unknown lead-capture key")
    h = crypto.hash_token(tenant_key)
    received = utcnow()
    async with admin_session() as db:
        k = (await db.execute(select(LeadCaptureKey).where(LeadCaptureKey.key_hash == h,
                                                           LeadCaptureKey.active.is_(True)))).scalars().first()
        if k is None:
            raise ApiError(401, "invalid_key", "Unknown lead-capture key")
        tenant_id = k.tenant_id
        payload = body.model_dump()
        event_id = body.event_id or hashlib.sha256(
            (str(tenant_id) + json.dumps(payload, sort_keys=True, default=str) + received.strftime("%Y%m%d"))
            .encode()).hexdigest()
        ev_id = f"{tenant_id}:{event_id}"
        ins = await db.execute(insert(WebhookEvent).values(
            id=uuid.uuid4(), source=WebhookSource.lead_capture, event_id=ev_id, tenant_id=tenant_id,
            received_at=received, status="received", payload=payload)
            .on_conflict_do_nothing(index_elements=["source", "event_id"]).returning(WebhookEvent.id))
        if ins.scalar() is None:
            prev = (await db.execute(select(WebhookEvent).where(WebhookEvent.source == WebhookSource.lead_capture,
                                                                WebhookEvent.event_id == ev_id)
                                     .with_for_update())).scalars().first()
            stale = prev is not None and prev.status == "received" and \
                prev.received_at < received - timedelta(seconds=RETRY_STUCK_AFTER_SECONDS)
            if prev is not None and (prev.status == "failed" or stale):
                # an earlier attempt failed (or crashed mid-way): process this retry instead of dropping the lead
                prev.status, prev.error, prev.received_at, prev.payload = "received", None, received, payload
            else:
                return JSONResponse(status_code=200, content={
                    "lead_id": (prev.payload or {}).get("_lead_id") if prev else None, "created": False,
                    "duplicate_event": True, "status": prev.status if prev else None})
        k.last_used_at = received
        rule, fixed, default_project, key_source = k.assignment_rule, k.assign_user_id, k.default_project_id, k.source
        tstatus = (await db.get(Tenant, tenant_id)).status  # type: ignore[union-attr]
    if tstatus.value in ("suspended", "closed"):
        await _mark_failed(ev_id, "tenant_inactive")
        raise ApiError(403, "tenant_inactive", "This account is not accepting leads")
    try:
        async with tenant_session(tenant_id) as db:
            tenant = await db.get(Tenant, tenant_id)
            project_id = default_project
            if body.project:
                pid = (await db.execute(select(Project.id).where(Project.tenant_id == tenant_id,
                                                                 Project.name.ilike(body.project)))).scalar()
                project_id = pid or project_id
            bmin, bmax = parse_inr(body.budget)
            data = {"name": body.name, "phone": body.phone, "email": body.email,
                    "source": body.source or key_source or "Website", "campaign": body.campaign,
                    "project_id": project_id, "budget_min": bmin, "budget_max": bmax, "bhk": body.bhk}
            lead, created = await upsert_lead(db, tenant, data, created_via=CreatedVia.portal,  # type: ignore[arg-type]
                                              actor_id=None, assign_rule=rule, assign_user=fixed, at=received)
            if body.message:
                db.add(Note(id=uuid.uuid4(), tenant_id=tenant_id, lead_id=lead.id, author_id=None,
                            body=f"[{data['source']}] {body.message}", mentions=[]))
            lead_id = str(lead.id)
    except ApiError as exc:
        await _mark_failed(ev_id, exc.message)
        raise
    except Exception as exc:
        # unexpected failure: mark it failed so the portal's retry is processed, not treated as a duplicate
        await _mark_failed(ev_id, type(exc).__name__)
        raise
    async with admin_session() as db:
        ev = (await db.execute(select(WebhookEvent).where(WebhookEvent.source == WebhookSource.lead_capture,
                                                          WebhookEvent.event_id == ev_id))).scalars().first()
        if ev:
            ev.status, ev.processed_at = "processed", utcnow()
            ev.payload = {**(ev.payload or {}), "_lead_id": lead_id}
    return JSONResponse(status_code=201, content={"lead_id": lead_id, "created": created, "duplicate_event": False})
