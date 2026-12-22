"""Exports (XLSX / CSV / PDF for every table view) and the tenant-exit
archive (zip of leads, calls, summaries, transcripts, notes, follow-ups,
bookings and all recordings). Built in a background job, stored in the
exports bucket (lifecycle: 7 days) and offered as a pre-signed link."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import tempfile
import uuid
import zipfile
from datetime import date, datetime
from typing import Any, Iterable

from sqlalchemy import select

from app.bootstrap import s3_storage
from app.database import tenant_session
from app.enums import JobStatus
from app.models_calls import Call, CallAIResult
from app.models_leads import ExportJob, Lead, Note, SharedCustomerEvent
from app.models_ops import Alert, AuditLog
from app.models_tenancy import Tenant, User
from app.models_work import AttendanceDay, Booking, Followup, SiteVisit
from app.services import inbox
from app.services.listing import RawFilters, resolve_filters
from app.utils.time import utcnow

log = logging.getLogger("diala.exports")
PDF_MAX_ROWS = 3000


def _v(x: Any) -> Any:
    if isinstance(x, (datetime, date)):
        return x.isoformat()
    if isinstance(x, uuid.UUID):
        return str(x)
    if hasattr(x, "value"):
        return x.value
    if isinstance(x, (dict, list)):
        return json.dumps(x, ensure_ascii=False, default=str)
    return x


async def _rows(db: Any, tenant: Tenant, typ: str, params: dict[str, Any]) -> tuple[list[str], list[list[Any]]]:
    raw = RawFilters(params.get("range"), date.fromisoformat(params["date_from"]) if params.get("date_from") else None,
                     date.fromisoformat(params["date_to"]) if params.get("date_to") else None,
                     uuid.UUID(params["team_id"]) if params.get("team_id") else None,
                     uuid.UUID(params["user_id"]) if params.get("user_id") else None,
                     uuid.UUID(params["project_id"]) if params.get("project_id") else None, params.get("source"))
    f = resolve_filters(raw, tenant.timezone, default_range="last_30_days", max_days=None)
    vis = [uuid.UUID(u) for u in params.get("visible_user_ids") or []] or None
    users = None
    if vis is not None or f.user_id or f.team_id:
        q = select(User.id).where(User.tenant_id == tenant.id)
        if vis is not None:
            q = q.where(User.id.in_(vis))
        if f.user_id:
            q = q.where(User.id == f.user_id)
        if f.team_id:
            q = q.where(User.team_id == f.team_id)
        users = list((await db.execute(q)).scalars())
    names = dict((await db.execute(select(User.id, User.name).where(User.tenant_id == tenant.id))).all())

    def uf(col: Any) -> list[Any]:
        return [] if users is None else [col.in_(users)]
    if typ == "leads":
        q = select(Lead).where(Lead.tenant_id == tenant.id, Lead.created_at >= f.start, Lead.created_at < f.end,
                               *uf(Lead.owner_id))
        if f.source:
            q = q.where(Lead.source == f.source)
        if f.project_id:
            q = q.where(Lead.project_id == f.project_id)
        cols = ["name", "phone", "alt_phone", "email", "source", "campaign", "status", "temperature", "lost_reason",
                "owner", "budget_min", "budget_max", "bhk", "location_pref", "created_via", "created_at",
                "last_contact_at", "next_followup_at", "archived"]
        rows = [[l.name, l.phone, l.alt_phone, l.email, l.source, l.campaign, l.status, l.temperature, l.lost_reason,
                 names.get(l.owner_id), l.budget_min, l.budget_max, l.bhk, l.location_pref, l.created_via,
                 l.created_at, l.last_contact_at, l.next_followup_at, l.archived]
                for l in (await db.execute(q.order_by(Lead.created_at))).scalars()]
    elif typ == "calls":
        q = select(Call).where(Call.tenant_id == tenant.id, Call.started_at >= f.start, Call.started_at < f.end,
                               *uf(Call.user_id)).order_by(Call.started_at)
        cols = ["started_at", "telecaller", "customer_phone", "direction", "duration_seconds", "result_tag",
                "is_callback", "returned_in_minutes", "recording_status", "summary", "sentiment", "script_score"]
        rows = [[c.started_at, names.get(c.user_id), c.customer_phone, c.direction, c.duration_seconds, c.result_tag,
                 c.is_callback, c.returned_in_minutes, c.recording_status,
                 (c.summary or {}).get("summary") if c.summary else None, c.sentiment, c.script_score]
                for c in (await db.execute(q)).scalars()]
    elif typ == "followups":
        q = select(Followup, Lead).join(Lead, Lead.id == Followup.lead_id).where(
            Followup.tenant_id == tenant.id, Followup.due_at >= f.start, Followup.due_at < f.end, *uf(Followup.user_id))
        cols = ["due_at", "telecaller", "customer", "phone", "type", "status", "done_at", "delay_minutes", "note"]
        rows = [[fu.due_at, names.get(fu.user_id), l.name, l.phone, fu.type, fu.status, fu.done_at, fu.delay_minutes,
                 fu.note] for fu, l in (await db.execute(q.order_by(Followup.due_at))).all()]
    elif typ == "telecallers":
        from app.services.metrics import range_metrics
        from app.utils.time import local_today
        per = await range_metrics(db, tenant, f.d_from, f.d_to, users, local_today(tenant.timezone))
        cols = ["telecaller", "calls_made", "connected", "connect_rate", "talk_seconds", "short_calls", "missed",
                "missed_returned_15m", "avg_return_minutes", "followups_due", "followups_done_on_time",
                "followups_overdue", "site_visits_done", "bookings", "booking_value", "idle_minutes",
                "recording_capture_rate", "script_score_avg", "speed_to_lead_avg_min"]
        rows = [[names.get(uuid.UUID(u))] + [x.get(c) for c in cols[1:]] for u, x in per.items()]
    elif typ == "attendance":
        q = select(AttendanceDay).where(AttendanceDay.tenant_id == tenant.id, AttendanceDay.date >= f.d_from,
                                        AttendanceDay.date <= f.d_to, *uf(AttendanceDay.user_id))
        cols = ["date", "telecaller", "checkin_at", "first_call_at", "last_call_at", "checkout_at", "active_minutes",
                "idle_minutes", "leave_type"]
        rows = [[a.date, names.get(a.user_id), a.checkin_at, a.first_call_at, a.last_call_at, a.checkout_at,
                 a.active_minutes, a.idle_minutes, a.leave_type]
                for a in (await db.execute(q.order_by(AttendanceDay.date))).scalars()]
    elif typ == "alerts":
        q = select(Alert).where(Alert.tenant_id == tenant.id, Alert.created_at >= f.start, Alert.created_at < f.end,
                                *uf(Alert.user_id))
        cols = ["created_at", "severity", "type", "telecaller", "message", "status", "resolved_at"]
        rows = [[a.created_at, a.severity, a.type, names.get(a.user_id), a.message, a.status, a.resolved_at]
                for a in (await db.execute(q.order_by(Alert.created_at))).scalars()]
    elif typ == "bookings":
        q = select(Booking, Lead).join(Lead, Lead.id == Booking.lead_id).where(
            Booking.tenant_id == tenant.id, Booking.booked_on >= f.d_from, Booking.booked_on <= f.d_to,
            *uf(Booking.user_id))
        cols = ["booked_on", "telecaller", "customer", "unit", "booking_value", "commission_amount", "cancelled"]
        rows = [[b.booked_on, names.get(b.user_id), l.name or l.phone, b.unit, b.booking_value, b.commission_amount,
                 b.cancelled] for b, l in (await db.execute(q)).all()]
    elif typ == "site_visits":
        q = select(SiteVisit, Lead).join(Lead, Lead.id == SiteVisit.lead_id).where(
            SiteVisit.tenant_id == tenant.id, SiteVisit.scheduled_at >= f.start, SiteVisit.scheduled_at < f.end,
            *uf(SiteVisit.user_id))
        cols = ["scheduled_at", "telecaller", "customer", "checkin_at", "outcome"]
        rows = [[v.scheduled_at, names.get(v.user_id), l.name or l.phone, v.checkin_at, v.outcome]
                for v, l in (await db.execute(q)).all()]
    elif typ == "shared_customers":
        q = select(SharedCustomerEvent, Lead).join(Lead, Lead.id == SharedCustomerEvent.lead_id).where(
            SharedCustomerEvent.tenant_id == tenant.id, SharedCustomerEvent.occurred_at >= f.start,
            SharedCustomerEvent.occurred_at < f.end)
        cols = ["customer", "phone", "original_owner", "other_telecaller", "channel", "first_touch", "latest_touch",
                "touches", "decision"]
        rows = [[l.name, l.phone, names.get(e.original_owner_id), names.get(e.other_user_id), e.channel,
                 e.first_touch_at, e.occurred_at, e.touches, e.decision] for e, l in (await db.execute(q)).all()]
    elif typ == "audit":
        q = select(AuditLog).where(AuditLog.tenant_id == tenant.id, AuditLog.occurred_at >= f.start,
                                   AuditLog.occurred_at < f.end).order_by(AuditLog.occurred_at)
        cols = ["occurred_at", "actor", "actor_role", "action", "target_type", "target_id", "ip", "meta"]
        rows = [[a.occurred_at, names.get(a.actor_id), a.actor_role, a.action, a.target_type, a.target_id, a.ip,
                 a.meta] for a in (await db.execute(q)).scalars()]
    else:
        raise ValueError(f"unknown export type {typ}")
    return cols, [[_v(x) for x in r] for r in rows]


def to_csv(cols: list[str], rows: Iterable[list[Any]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    w.writerows(rows)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")  # BOM so Excel reads Hindi correctly


def to_xlsx(cols: list[str], rows: Iterable[list[Any]], title: str) -> bytes:
    from openpyxl import Workbook
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title[:31])
    ws.append(cols)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def to_pdf(cols: list[str], rows: list[list[Any]], title: str, tenant_name: str) -> bytes:
    from jinja2 import Template
    from weasyprint import HTML
    tpl = Template("""<html><head><meta charset="utf-8"><style>@page{size:A4 landscape;margin:10mm}
body{font-family:"Noto Sans","Noto Sans Devanagari",sans-serif;font-size:8pt}table{border-collapse:collapse;width:100%}
td,th{border:1px solid #ddd;padding:2pt 3pt;text-align:left}th{background:#f3f0ff}</style></head><body>
<h2>{{ title }} - {{ tenant }}</h2><p>{{ rows|length }} rows{% if cut %} (first {{ cut }} shown){% endif %}</p>
<table><tr>{% for c in cols %}<th>{{ c }}</th>{% endfor %}</tr>{% for r in rows %}<tr>{% for c in r %}
<td>{{ '' if c is none else c }}</td>{% endfor %}</tr>{% endfor %}</table></body></html>""", autoescape=True)
    cut = PDF_MAX_ROWS if len(rows) > PDF_MAX_ROWS else None
    return HTML(string=tpl.render(title=title, tenant=tenant_name, cols=cols, rows=rows[:PDF_MAX_ROWS],
                                  cut=cut)).write_pdf()


async def _exit_archive(tenant_id: uuid.UUID, job_id: uuid.UUID) -> tuple[str, dict[str, int]]:
    tmp = tempfile.mkdtemp(prefix="diala-exit-")
    path = os.path.join(tmp, "diala-export.zip")
    counts: dict[str, int] = {}
    async with tenant_session(tenant_id) as db:
        tenant = await db.get(Tenant, tenant_id)
        params = {"date_from": "2000-01-01", "date_to": utcnow().date().isoformat()}
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
            for typ in ("leads", "calls", "followups", "bookings", "site_visits", "alerts", "attendance", "audit"):
                cols, rows = await _rows(db, tenant, typ, params)  # type: ignore[arg-type]
                z.writestr(f"{typ}.csv", to_csv(cols, rows))
                counts[typ] = len(rows)
            notes = (await db.execute(select(Note).where(Note.tenant_id == tenant_id))).scalars().all()
            z.writestr("notes.csv", to_csv(["created_at", "lead_id", "call_id", "author_id", "body"],
                                           [[_v(n.created_at), _v(n.lead_id), _v(n.call_id), _v(n.author_id), n.body]
                                            for n in notes]))
            ai = (await db.execute(select(CallAIResult).where(CallAIResult.tenant_id == tenant_id))).scalars().all()
            z.writestr("summaries_and_transcripts.jsonl", "\n".join(json.dumps(
                {"call_id": str(r.call_id), "summary": r.summary, "transcript": r.transcript, "language": r.language,
                 "created_at": _v(r.created_at)}, ensure_ascii=False) for r in ai))
            counts["summaries"] = len(ai)
            recs = (await db.execute(select(Call.id, Call.recording_s3_key).where(
                Call.tenant_id == tenant_id, Call.recording_s3_key.is_not(None)))).all()
            n = 0
            for cid, key in recs:
                try:
                    data = await s3_storage.get_bytes("recordings", key)
                except Exception:  # noqa: BLE001
                    continue
                z.writestr(f"recordings/{cid}{os.path.splitext(key)[1]}", data)
                n += 1
            counts["recordings"] = n
    key = f"t/{tenant_id}/exports/{job_id}/diala-full-export.zip"
    await s3_storage.upload_file("exports", key, path, "application/zip")
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    return key, counts


async def run_export(tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_session(tenant_id) as db:
        job = await db.get(ExportJob, job_id)
        if job is None or job.status in (JobStatus.done, JobStatus.failed):
            return {"skipped": True}
        job.status = JobStatus.running
        typ, fmt, params, requested_by = job.type, job.format, dict(job.params or {}), job.requested_by
    try:
        if typ == "tenant_exit":
            key, counts = await _exit_archive(tenant_id, job_id)
        else:
            async with tenant_session(tenant_id) as db:
                tenant = await db.get(Tenant, tenant_id)
                cols, rows = await _rows(db, tenant, typ, params)  # type: ignore[arg-type]
                tname = tenant.name  # type: ignore[union-attr]
            if fmt == "csv":
                data, ctype = to_csv(cols, rows), "text/csv"
            elif fmt == "pdf":
                data, ctype = await asyncio.to_thread(to_pdf, cols, rows, typ.replace("_", " ").title(), tname), \
                    "application/pdf"
            else:
                data, ctype = to_xlsx(cols, rows, typ), \
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            key = f"t/{tenant_id}/exports/{job_id}/diala-{typ}-{utcnow():%Y%m%d}.{fmt}"
            await s3_storage.put_bytes("exports", key, data, ctype)
            counts = {"rows": len(rows)}
    except Exception as exc:  # noqa: BLE001
        log.exception("export %s failed", job_id)
        async with tenant_session(tenant_id) as db:
            job = await db.get(ExportJob, job_id)
            job.status = JobStatus.failed  # type: ignore[union-attr]
            job.errors = [f"{type(exc).__name__}"]  # type: ignore[union-attr]
            job.finished_at = utcnow()  # type: ignore[union-attr]
        raise
    async with tenant_session(tenant_id) as db:
        job = await db.get(ExportJob, job_id)
        job.status, job.result_s3_key, job.row_counts, job.finished_at = JobStatus.done, key, counts, utcnow()  # type: ignore
        if requested_by:
            await inbox.push(db, tenant_id, requested_by, "export_ready",
                             f"Your {typ.replace('_', ' ')} export is ready", {"export_id": str(job_id)})
    return counts
