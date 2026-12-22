"""Operational commands (run locally or as one-off ECS tasks; see RUNBOOK).

    python -m app.cli.ops queue-status
    python -m app.cli.ops requeue-stuck [--minutes 30]
    python -m app.cli.ops replay-webhooks [--status failed] [--since 2026-12-01] [--event-id ID]
    python -m app.cli.ops rerun-report --tenant <uuid> --type evening_report_owner --date 2026-12-17 [--force]
    python -m app.cli.ops rollup --tenant <uuid> --date 2026-12-16 [--finalise]
    python -m app.cli.ops listen-list --tenant <uuid> --date 2026-12-17
    python -m app.cli.ops coaching --tenant <uuid> --date 2026-12-21
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select

from app.database import admin_session, dispose_engine
from app.enums import AIStatus, JobStatus, RecordingStatus, WebhookSource
from app.logging_config import configure_logging
from app.utils.time import utcnow


async def queue_status() -> dict[str, Any]:
    from app.models_calls import Call
    from app.models_leads import ExportJob, ImportJob
    from app.redis_client import get_redis
    from app.workers.queue import QUEUE_NAME, inline
    r = get_redis()
    depth = 0 if inline() else await r.zcard(QUEUE_NAME)
    in_progress = [k async for k in r.scan_iter(match="arq:in-progress:*", count=500)]
    async with admin_session() as db:
        unprocessed = (await db.execute(select(func.count()).select_from(Call).where(
            Call.processed_at.is_(None)))).scalar()
        ai = dict((await db.execute(select(Call.ai_status, func.count()).where(
            Call.ai_status.in_([AIStatus.queued, AIStatus.processing])).group_by(Call.ai_status))).all())
        imports = (await db.execute(select(func.count()).select_from(ImportJob).where(
            ImportJob.status.in_([JobStatus.queued, JobStatus.running])))).scalar()
        exports = (await db.execute(select(func.count()).select_from(ExportJob).where(
            ExportJob.status.in_([JobStatus.queued, JobStatus.running])))).scalar()
    return {"queue_depth": depth, "jobs_in_progress": len(in_progress), "calls_unprocessed": unprocessed,
            "ai": {k.value: v for k, v in ai.items()}, "imports_open": imports, "exports_open": exports}


async def requeue_stuck(minutes: int) -> dict[str, int]:
    """Re-enqueue work that is older than ``minutes`` and still not finished.
    Every job is idempotent, so a duplicate run is harmless."""
    from app.models_calls import Call
    from app.models_leads import ExportJob, ImportJob
    from app.workers.queue import enqueue
    cutoff = utcnow() - timedelta(minutes=minutes)
    out = {"ai": 0, "imports": 0, "exports": 0, "call_users": 0}
    async with admin_session() as db:
        stuck_ai = (await db.execute(select(Call.tenant_id, Call.id, Call.deep_requested).where(
            Call.ai_status.in_([AIStatus.queued, AIStatus.processing]), Call.updated_at < cutoff,
            Call.recording_status == RecordingStatus.uploaded))).all()
        imports = (await db.execute(select(ImportJob.tenant_id, ImportJob.id).where(
            ImportJob.status.in_([JobStatus.queued, JobStatus.running]), ImportJob.updated_at < cutoff))).all()
        exports = (await db.execute(select(ExportJob.tenant_id, ExportJob.id).where(
            ExportJob.status.in_([JobStatus.queued, JobStatus.running]), ExportJob.updated_at < cutoff))).all()
        users = (await db.execute(select(Call.tenant_id, Call.user_id).where(
            Call.processed_at.is_(None), Call.created_at < cutoff).distinct())).all()
        for tid, iid in imports:
            await db.execute(ImportJob.__table__.update().where(ImportJob.id == iid).values(status="queued"))
        for tid, eid in exports:
            await db.execute(ExportJob.__table__.update().where(ExportJob.id == eid).values(status="queued"))
    nonce = uuid.uuid4().hex[:6]
    for tid, cid, deep in stuck_ai:
        await enqueue("analyse_call", str(tid), str(cid), bool(deep), job_id=f"ai:{cid}:requeue:{nonce}")
        out["ai"] += 1
    for tid, iid in imports:
        await enqueue("lead_import", str(tid), str(iid), job_id=f"import:{iid}:requeue:{nonce}")
        out["imports"] += 1
    for tid, eid in exports:
        await enqueue("export_job", str(tid), str(eid), job_id=f"export:{eid}:requeue:{nonce}")
        out["exports"] += 1
    for tid, uid in users:
        await enqueue("process_calls", str(tid), str(uid), job_id=f"process_calls:{uid}:requeue:{nonce}")
        out["call_users"] += 1
    return out


async def replay_webhooks(status: str, since: date | None, event_id: str | None) -> dict[str, int]:
    """Re-process stored lead-capture deliveries (merge-safe: an existing
    number is merged, never duplicated)."""
    from app.database import tenant_session
    from app.enums import CreatedVia
    from app.models_leads import LeadCaptureKey
    from app.models_ops import WebhookEvent
    from app.models_tenancy import Tenant
    from app.routes.webhooks import parse_inr
    from app.services.leads import upsert_lead
    async with admin_session() as db:
        q = select(WebhookEvent).where(WebhookEvent.source == WebhookSource.lead_capture)
        if event_id:
            q = q.where(WebhookEvent.event_id.like(f"%{event_id}"))
        else:
            q = q.where(WebhookEvent.status == status)
        if since:
            q = q.where(WebhookEvent.received_at >= datetime.combine(since, datetime.min.time()).astimezone())
        events = (await db.execute(q.order_by(WebhookEvent.received_at))).scalars().all()
    ok = failed = 0
    for ev in events:
        p = ev.payload or {}
        try:
            async with tenant_session(ev.tenant_id) as db:  # type: ignore[arg-type]
                tenant = await db.get(Tenant, ev.tenant_id)
                key = (await db.execute(select(LeadCaptureKey).where(LeadCaptureKey.tenant_id == ev.tenant_id,
                                                                     LeadCaptureKey.active.is_(True)))).scalars().first()
                bmin, bmax = parse_inr(p.get("budget"))
                lead, _ = await upsert_lead(db, tenant, {"name": p.get("name"), "phone": p.get("phone"),  # type: ignore
                                                         "email": p.get("email"), "source": p.get("source") or "Website",
                                                         "campaign": p.get("campaign"), "budget_min": bmin,
                                                         "budget_max": bmax, "bhk": p.get("bhk")},
                                            created_via=CreatedVia.portal, actor_id=None,
                                            assign_rule=key.assignment_rule if key else "round_robin",
                                            assign_user=key.assign_user_id if key else None, at=ev.received_at)
                lead_id = str(lead.id)
            async with admin_session() as db:
                e = await db.get(WebhookEvent, ev.id)
                e.status, e.error, e.processed_at = "processed", None, utcnow()  # type: ignore[union-attr]
                e.payload = {**(e.payload or {}), "_lead_id": lead_id, "_replayed": True}  # type: ignore[union-attr]
            ok += 1
        except Exception as exc:  # noqa: BLE001
            async with admin_session() as db:
                e = await db.get(WebhookEvent, ev.id)
                e.status, e.error = "failed", f"replay: {type(exc).__name__}: {exc}"[:500]  # type: ignore[union-attr]
            failed += 1
    return {"replayed": ok, "failed": failed}


async def rerun_report(tenant_id: uuid.UUID, rtype: str, d: date, force: bool) -> int:
    from app.models_ops import ReportRun
    from app.services.reports import generate_for_tenant
    if force:
        async with admin_session() as db:
            await db.execute(delete(ReportRun).where(ReportRun.tenant_id == tenant_id, ReportRun.report_type == rtype,
                                                     ReportRun.period_date == d))
        from app.redis_client import get_redis, lkey
        await get_redis().delete(lkey("tjob:done", rtype, tenant_id, d))
    return await generate_for_tenant(tenant_id, rtype, d)


async def main(argv: list[str]) -> int:
    configure_logging("WARNING")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("queue-status")
    s = sub.add_parser("requeue-stuck")
    s.add_argument("--minutes", type=int, default=30)
    s = sub.add_parser("replay-webhooks")
    s.add_argument("--status", default="failed")
    s.add_argument("--since", type=date.fromisoformat)
    s.add_argument("--event-id")
    s = sub.add_parser("rerun-report")
    s.add_argument("--tenant", type=uuid.UUID, required=True)
    s.add_argument("--type", required=True)
    s.add_argument("--date", type=date.fromisoformat, required=True)
    s.add_argument("--force", action="store_true", help="delete today's runs first (they are re-created)")
    for name in ("listen-list", "coaching"):
        s = sub.add_parser(name)
        s.add_argument("--tenant", type=uuid.UUID, required=True)
        s.add_argument("--date", type=date.fromisoformat, required=True)
    s = sub.add_parser("rollup")
    s.add_argument("--tenant", type=uuid.UUID, required=True)
    s.add_argument("--date", type=date.fromisoformat, required=True)
    s.add_argument("--finalise", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "queue-status":
            out: Any = await queue_status()
        elif a.cmd == "requeue-stuck":
            out = await requeue_stuck(a.minutes)
        elif a.cmd == "replay-webhooks":
            out = await replay_webhooks(a.status, a.since, a.event_id)
        elif a.cmd == "rerun-report":
            out = {"generated": await rerun_report(a.tenant, a.type, a.date, a.force)}
        elif a.cmd == "listen-list":
            from app.services.coaching import build_listen_lists
            out = {"generated": await build_listen_lists(a.tenant, a.date)}
        elif a.cmd == "coaching":
            from app.services.coaching import weekly_coaching
            out = {"generated": await weekly_coaching(a.tenant, a.date)}
        else:
            from app.services.metrics import rollup_tenant_day
            out = {"users": await rollup_tenant_day(a.tenant, a.date, a.finalise)}
        print(json.dumps(out, indent=2, default=str))
        return 0
    finally:
        await dispose_engine()


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
