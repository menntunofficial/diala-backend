"""Bulk lead import (CSV / XLSX) as an async job.

validate -> normalise phones -> de-duplicate within the file and against the
database (merge, never a second record) -> assign (round robin / user /
unassigned, or an ``owner_email`` column) -> report with row errors (also as
an errors CSV in the exports bucket).

Processed in chunks of 500 rows, each in its own transaction; the job stores
``processed_rows`` so a retry resumes instead of starting over.
"""
from __future__ import annotations

import csv
import io
import logging
import uuid
from typing import Any, Iterator

from sqlalchemy import func, select

from app.bootstrap import s3_storage
from app.database import tenant_session
from app.enums import AssignmentRule, CreatedVia, JobStatus, Role, UserStatus
from app.errors import ApiError
from app.models_leads import CustomField, ImportJob, Project
from app.models_tenancy import Tenant, User
from app.services.leads import upsert_lead
from app.utils.phone import InvalidPhone, normalize
from app.utils.time import utcnow

log = logging.getLogger("diala.import")
MAX_BYTES = 10 * 1024 * 1024
MAX_ROWS = 50_000
CHUNK = 500

SYNONYMS = {
    "name": {"name", "customer name", "full name", "lead name", "customer", "client name"},
    "phone": {"phone", "mobile", "mobile number", "phone number", "number", "contact", "contact number", "mobile no"},
    "alt_phone": {"alt phone", "alternate phone", "alternate number", "phone 2", "alt_phone", "other number"},
    "email": {"email", "email id", "e-mail", "mail"},
    "source": {"source", "lead source"},
    "campaign": {"campaign", "campaign name", "ad name"},
    "project": {"project", "project name", "property"},
    "budget_min": {"budget min", "min budget", "budget_min", "budget from"},
    "budget_max": {"budget max", "max budget", "budget_max", "budget", "budget to"},
    "bhk": {"bhk", "configuration", "unit type"},
    "purpose": {"purpose", "investment/self use"},
    "location_pref": {"location", "location pref", "preferred location", "location_pref", "area"},
    "owner_email": {"owner", "owner email", "owner_email", "assign to", "telecaller email"},
    "temperature": {"temperature", "temp"},
}


def _canon(h: str) -> str:
    return " ".join(str(h or "").strip().lower().replace("_", " ").split())


def map_headers(headers: list[str], custom_names: set[str]) -> dict[int, str]:
    out: dict[int, str] = {}
    for i, h in enumerate(headers):
        c = _canon(h)
        for field, syns in SYNONYMS.items():
            if c in {_canon(s) for s in syns}:
                out.setdefault(i, field)
                break
        else:
            key = c.replace(" ", "_")
            if key in custom_names:
                out[i] = f"custom:{key}"
    return out


def sniff_and_validate(filename: str, data: bytes) -> str:
    if len(data) > MAX_BYTES:
        raise ApiError(413, "file_too_large", "Import files must be 10 MB or smaller")
    name = filename.lower()
    if name.endswith(".xlsx"):
        if not data.startswith(b"PK"):
            raise ApiError(415, "invalid_file", "This is not a valid .xlsx file")
        return "xlsx"
    if name.endswith(".csv"):
        try:
            data[:4096].decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                data[:4096].decode("cp1252")
            except UnicodeDecodeError as exc:
                raise ApiError(415, "invalid_file", "CSV must be UTF-8 text") from exc
        return "csv"
    raise ApiError(415, "unsupported_file", "Upload a .csv or .xlsx file")


def read_rows(kind: str, data: bytes) -> Iterator[list[Any]]:
    if kind == "xlsx":
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.worksheets[0]
        for row in ws.iter_rows(values_only=True):
            yield ["" if v is None else v for v in row]
        wb.close()
        return
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252")
    yield from csv.reader(io.StringIO(text))


async def run_import(tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_session(tenant_id) as db:
        job = await db.get(ImportJob, job_id)
        if job is None or job.status in (JobStatus.done, JobStatus.failed):
            return {"skipped": True}
        job.status = JobStatus.running
        key = job.file_s3_key
        options = dict(job.options or {})
        counts = dict(job.row_counts or {})
        errors = list(job.errors or [])
        actor = job.requested_by
    try:
        data = await s3_storage.get_bytes("exports", key)  # type: ignore[arg-type]
        kind = sniff_and_validate(key or "x.csv", data)
        rows = list(read_rows(kind, data))
    except Exception as exc:  # noqa: BLE001
        async with tenant_session(tenant_id) as db:
            job = await db.get(ImportJob, job_id)
            job.status = JobStatus.failed  # type: ignore[union-attr]
            job.errors = [{"row": None, "error": f"Could not read file: {exc}"}]  # type: ignore[union-attr]
            job.finished_at = utcnow()  # type: ignore[union-attr]
        return {"failed": True}
    if not rows:
        rows = [[]]
    headers = [str(h) for h in rows[0]]
    body = rows[1:MAX_ROWS + 1]
    async with tenant_session(tenant_id) as db:
        tenant = await db.get(Tenant, tenant_id)
        custom = set((await db.execute(select(CustomField.name).where(CustomField.tenant_id == tenant_id))).scalars())
        projects = {p.name.lower(): p.id for p in (await db.execute(select(Project).where(
            Project.tenant_id == tenant_id))).scalars()}
        owners = {u.email.lower(): u.id for u in (await db.execute(select(User).where(
            User.tenant_id == tenant_id, User.role == Role.telecaller, User.status == UserStatus.active))).scalars()}
    colmap = map_headers(headers, custom)
    if "phone" not in colmap.values():
        async with tenant_session(tenant_id) as db:
            job = await db.get(ImportJob, job_id)
            job.status = JobStatus.failed  # type: ignore[union-attr]
            job.errors = [{"row": 1, "error": "No phone column found (expected a header like 'Phone' or "
                                              "'Mobile')"}]  # type: ignore[union-attr]
            job.finished_at = utcnow()  # type: ignore[union-attr]
        return {"failed": True}
    rule = AssignmentRule(options.get("assignment_rule", "round_robin"))
    fixed = uuid.UUID(options["assign_user_id"]) if options.get("assign_user_id") else None
    pool = [uuid.UUID(x) for x in options.get("pool", [])] or None
    counts = {"total": len(body), "created": counts.get("created", 0), "merged_existing": counts.get(
        "merged_existing", 0), "duplicates_in_file": counts.get("duplicates_in_file", 0),
        "invalid": counts.get("invalid", 0), "processed_rows": counts.get("processed_rows", 0),
        "truncated": max(0, len(rows) - 1 - MAX_ROWS)}
    seen: dict[str, int] = {}
    # pre-scan for in-file duplicates (stable across resumes)
    phone_col = next(i for i, f in colmap.items() if f == "phone")
    parsed: list[tuple[int, dict[str, Any] | None, str | None]] = []
    for idx, row in enumerate(body):
        rownum = idx + 2
        rec: dict[str, Any] = {"custom": {}}
        for i, field in colmap.items():
            v = row[i] if i < len(row) else ""
            if isinstance(v, float) and v.is_integer():
                v = int(v)
            v = str(v).strip() if v not in (None, "") else None
            if v is None:
                continue
            if field.startswith("custom:"):
                rec["custom"][field[7:]] = v
            else:
                rec[field] = v
        if not any(str(x).strip() for x in row if x is not None):
            parsed.append((rownum, None, "empty row"))
            continue
        raw_phone = row[phone_col] if phone_col < len(row) else None
        if isinstance(raw_phone, float) and raw_phone.is_integer():
            raw_phone = int(raw_phone)
        try:
            phone = normalize(str(raw_phone) if raw_phone is not None else None)
        except InvalidPhone:
            parsed.append((rownum, None, f"invalid phone: {raw_phone!r}"))
            continue
        rec["phone"] = phone
        if phone in seen:
            parsed.append((rownum, None, f"duplicate of row {seen[phone]} in this file"))
            continue
        seen[phone] = rownum
        parsed.append((rownum, rec, None))
    start = counts["processed_rows"]
    for chunk_start in range(start, len(parsed), CHUNK):
        chunk = parsed[chunk_start:chunk_start + CHUNK]
        async with tenant_session(tenant_id) as db:
            tenant = await db.get(Tenant, tenant_id)
            for rownum, rec, err in chunk:
                if err:
                    if err.startswith("duplicate"):
                        counts["duplicates_in_file"] += 1
                    elif err != "empty row":
                        counts["invalid"] += 1
                    if err != "empty row":
                        errors.append({"row": rownum, "error": err})
                    continue
                assert rec is not None
                if rec.get("project"):
                    rec["project_id"] = projects.get(rec.pop("project").lower())
                owner_email = (rec.pop("owner_email", None) or "").lower()
                owner = owners.get(owner_email) if owner_email else None
                if owner_email and owner is None:
                    errors.append({"row": rownum, "error": f"owner {owner_email} not found; assigned by rule",
                                   "level": "warning"})
                if rec.get("email") and "@" not in rec["email"]:
                    errors.append({"row": rownum, "error": "invalid email ignored", "level": "warning"})
                    rec.pop("email")
                try:
                    async with db.begin_nested():
                        _, created = await upsert_lead(
                            db, tenant, {**rec, "source": rec.get("source") or options.get("default_source")},  # type: ignore[arg-type]
                            created_via=CreatedVia.import_, actor_id=actor, assign_rule=rule, assign_user=fixed,
                            owner_id=owner if owner else None, notify=True, pool=pool)
                except ApiError as exc:
                    counts["invalid"] += 1
                    errors.append({"row": rownum, "error": exc.message})
                    continue
                counts["created" if created else "merged_existing"] += 1
            counts["processed_rows"] = chunk_start + len(chunk)
            job = await db.get(ImportJob, job_id)
            job.row_counts = dict(counts)  # type: ignore[union-attr]
            job.errors = errors[:2000]  # type: ignore[union-attr]
    result_key = None
    if errors:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["row", "level", "error"])
        for e in errors:
            w.writerow([e.get("row"), e.get("level", "error"), e["error"]])
        result_key = f"t/{tenant_id}/imports/{job_id}/errors.csv"
        await s3_storage.put_bytes("exports", result_key, buf.getvalue().encode(), "text/csv")
    async with tenant_session(tenant_id) as db:
        job = await db.get(ImportJob, job_id)
        job.status = JobStatus.done  # type: ignore[union-attr]
        job.result_s3_key = result_key  # type: ignore[union-attr]
        job.row_counts = counts  # type: ignore[union-attr]
        job.errors = errors[:2000]  # type: ignore[union-attr]
        job.finished_at = utcnow()  # type: ignore[union-attr]
        if actor:
            from app.services import inbox
            await inbox.push(db, tenant_id, actor, "import_finished",
                             f"Lead import finished: {counts['created']} new, {counts['merged_existing']} merged, "
                             f"{counts['invalid'] + counts['duplicates_in_file']} skipped", {"job_id": str(job_id)})
    log.info("import %s done: %s", job_id, counts)
    return counts


_ = func
