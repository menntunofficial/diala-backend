"""Retention (03:30 IST).

S3 lifecycle rules (already on the buckets) move recordings to Standard-IA
after 90 days, delete recordings after 365 days and exports after 7 days.
This job keeps the database in step and handles tenant exits:

* recordings older than 365 days -> ``recording_status = expired`` (key cleared)
* client admins are warned 30 days before recordings expire (in-app inbox)
* export links older than 7 days are marked expired
* tenants whose exit was requested 30+ days ago are hard-deleted (S3 prefixes
  and all tenant rows; the append-only audit log keeps its entries)
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, func, select, update

from app.bootstrap import s3_storage
from app.database import admin_session
from app.enums import JobStatus, RecordingStatus, TenantStatus
from app.models_calls import Call
from app.models_leads import ExportJob, ImportJob
from app.models_tenancy import Tenant
from app.services import audit as A
from app.services import inbox, ops_alerts
from app.utils.time import local_today, utcnow

log = logging.getLogger("diala.retention")
RECORDING_DAYS = 365
WARN_DAYS = 30
EXPORT_DAYS = 7


async def run_retention(now: Any = None) -> dict[str, int]:
    now = now or utcnow()
    out = {"recordings_expired": 0, "tenants_warned": 0, "exports_expired": 0, "tenants_deleted": 0}
    async with admin_session() as db:
        res = await db.execute(update(Call).where(
            Call.recording_status == RecordingStatus.uploaded,
            func.coalesce(Call.recording_uploaded_at, Call.started_at) < now - timedelta(days=RECORDING_DAYS))
            .values(recording_status=RecordingStatus.expired, recording_s3_key=None))
        out["recordings_expired"] = res.rowcount or 0
        lo, hi = now - timedelta(days=RECORDING_DAYS - WARN_DAYS + 1), now - timedelta(days=RECORDING_DAYS - WARN_DAYS)
        rows = (await db.execute(select(Call.tenant_id, func.count()).where(
            Call.recording_status == RecordingStatus.uploaded,
            func.coalesce(Call.recording_uploaded_at, Call.started_at) >= lo,
            func.coalesce(Call.recording_uploaded_at, Call.started_at) < hi).group_by(Call.tenant_id))).all()
        for tid, n in rows:
            t = await db.get(Tenant, tid)
            if t is None or t.status == TenantStatus.closed:
                continue
            day = local_today(t.timezone, now)
            ids = await inbox.client_admin_ids(db, tid)
            await inbox.push_many(db, tid, ids, "recording_expiry",
                                  f"Diala will remove {n} call recordings in 30 days (365-day retention). "
                                  f"Export them first if you need to keep them.",
                                  {"count": n, "expires_on": (day + timedelta(days=WARN_DAYS)).isoformat()},
                                  dedupe_prefix=f"recexp:{tid}:{day}")
            out["tenants_warned"] += 1
        for model in (ExportJob, ImportJob):
            res = await db.execute(update(model).where(
                model.status == JobStatus.done, model.result_s3_key.is_not(None),
                model.finished_at < now - timedelta(days=EXPORT_DAYS)).values(result_s3_key=None))
            out["exports_expired"] += res.rowcount or 0
        doomed = (await db.execute(select(Tenant).where(Tenant.exit_delete_after.is_not(None),
                                                        Tenant.exit_delete_after < now))).scalars().all()
    for t in doomed:
        prefix = f"t/{t.id}/"
        removed = 0
        for b in ("recordings", "media", "exports"):
            try:
                removed += await s3_storage.delete_prefix(b, prefix)  # type: ignore[arg-type]
            except Exception:  # noqa: BLE001
                log.exception("could not delete %s objects for tenant %s", b, t.id)
                raise
        async with admin_session() as db:
            await A.audit(db, "tenant_deleted", tenant_id=t.id, actor_role="system", target_type="tenant",
                          target_id=t.id, meta={"objects_removed": removed, "name": t.name})
            await db.execute(delete(Tenant).where(Tenant.id == t.id))
        ops_alerts.notify("tenants", f"Tenant data deleted: {t.name}",
                          f"Exit completed: database rows and {removed} stored files removed.")
        out["tenants_deleted"] += 1
    log.info("retention: %s", out)
    return out
