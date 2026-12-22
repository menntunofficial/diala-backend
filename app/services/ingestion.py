"""Android ingestion: call-log sync from the work SIM, recording matching,
heartbeat / tamper detection, setup check.

Call sync is an idempotent upsert keyed by (tenant, device, device_call_id):
re-sending a batch inserts nothing new and returns the same mapping.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import and_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import AIStatus, Channel, CreatedVia, Direction, RecordingStatus, Severity
from app.errors import ApiError
from app.models_calls import Call
from app.models_leads import Lead
from app.models_tenancy import Device, Tenant, User
from app.redis_client import get_redis, key, safe
from app.services import alerts, shared
from app.services.assignment import add_event
from app.services.leads import upsert_lead
from app.services.tenant_settings import effective, thresholds, working_hours
from app.utils.phone import InvalidPhone, mask, normalize
from app.utils.time import in_working_hours, local_today, tz, utcnow

RECORDING_MIN_SECONDS = 3
CALLBACK_WINDOW_DAYS = 7
MATCH_WINDOW_SECONDS = 90
MAX_CALL_SECONDS = 4 * 3600  # longest call considered when matching a recording by its end time
MAX_BATCH = 500


@dataclass
class SyncEntry:
    device_call_id: str
    number: str
    direction: str
    started_at: datetime
    duration: int
    ring_seconds: int = 0
    sim_slot: int | None = None
    subscription_id: str | None = None


def default_result_tag(direction: Direction, duration: int) -> str:
    if direction in (Direction.missed, Direction.rejected):
        return "Missed"
    if direction == Direction.blocked:
        return "Missed"
    if duration > 0:
        return "Connected"
    return "Not answered"


def normalise_direction(raw: str, duration: int) -> Direction:
    d = Direction(raw)
    if d == Direction.incoming and duration <= 0:
        return Direction.missed
    return d


def work_sim_filter(user: User, device: Device) -> tuple[str | None, int | None]:
    sub = user.work_sim_subscription_id or (device.setup_result or {}).get("work_sim_subscription_id")
    slot = (device.setup_result or {}).get("work_sim_slot")
    if sub is None and slot is None:
        raise ApiError(409, "work_sim_not_configured",
                       "The work SIM is not set for this phone. Run the setup check again or ask your admin.")
    return (str(sub) if sub is not None else None), (int(slot) if slot is not None else None)


def is_work_sim(e: SyncEntry, sub: str | None, slot: int | None) -> bool:
    if sub is not None:
        return e.subscription_id is not None and str(e.subscription_id) == sub
    return e.sim_slot is not None and int(e.sim_slot) == slot


def _bump_ops(pipe: Any, tenant: Tenant, user_id: uuid.UUID, c: Any) -> None:
    """Live 'today' counters (Redis). Roll-ups remain the source of truth."""
    if c.direction == Direction.blocked:
        return
    d = local_today(tenant.timezone, c.started_at)
    h = c.started_at.astimezone(tz(tenant.timezone)).hour
    k = key("live", tenant.id, d, user_id)
    hk = key("live_hour", tenant.id, d)
    connected = c.duration_seconds > 0 and c.direction in (Direction.incoming, Direction.outgoing)
    if c.direction == Direction.outgoing:
        pipe.hincrby(k, "calls_made", 1)
        pipe.hincrby(hk, f"{h}:calls_made", 1)
        if connected:
            pipe.hincrby(k, "connected_outgoing", 1)
    if c.direction == Direction.incoming:
        pipe.hincrby(k, "incoming", 1)
    if connected:
        pipe.hincrby(k, "connected", 1)
        pipe.hincrby(k, "talk_seconds", c.duration_seconds)
        pipe.hincrby(hk, f"{h}:connected", 1)
        if c.duration_seconds < 10:
            pipe.hincrby(k, "short_calls", 1)
    if c.direction in (Direction.missed, Direction.rejected):
        pipe.hincrby(k, "missed", 1)
    pipe.hset(k, "last_call_at", c.started_at.isoformat())
    pipe.expire(k, 3 * 86400)
    pipe.expire(hk, 3 * 86400)


async def _bump(tenant: Tenant, user_id: uuid.UUID, c: Any) -> None:
    await _bump_many(tenant, user_id, [c])


async def sync_calls(db: AsyncSession, ctx: Any, entries: list[SyncEntry]) -> dict[str, Any]:
    if len(entries) > MAX_BATCH:
        raise ApiError(413, "batch_too_large", f"Send at most {MAX_BATCH} calls per request")
    tenant: Tenant = ctx.tenant
    user: User = ctx.user
    device: Device = ctx.device
    sub, slot = work_sim_filter(user, device)
    settings = effective(tenant.settings)
    wh = working_hours(tenant)
    now = utcnow()
    rejected: list[dict[str, Any]] = []
    rows: list[tuple[SyncEntry, str, Direction]] = []
    for e in entries:
        if not is_work_sim(e, sub, slot):
            rejected.append({"device_call_id": e.device_call_id, "reason": "not_work_sim"})
            continue
        if e.started_at > now + timedelta(minutes=10):
            rejected.append({"device_call_id": e.device_call_id, "reason": "future_timestamp"})
            continue
        if settings["track_working_hours_only"] and not in_working_hours(e.started_at, tenant.timezone, wh):
            rejected.append({"device_call_id": e.device_call_id, "reason": "outside_working_hours"})
            continue
        try:
            phone = normalize(e.number)
        except InvalidPhone:
            rejected.append({"device_call_id": e.device_call_id, "reason": "invalid_number"})
            continue
        try:
            direction = normalise_direction(e.direction, e.duration)
        except ValueError:
            rejected.append({"device_call_id": e.device_call_id, "reason": "invalid_direction"})
            continue
        rows.append((e, phone, direction))

    mapping: list[dict[str, Any]] = []
    inserted: dict[str, Any] = {}
    if rows:
        values = []
        for e, phone, direction in sorted(rows, key=lambda r: r[0].started_at):
            connected = e.duration > 0 and direction in (Direction.incoming, Direction.outgoing)
            values.append({
                "id": uuid.uuid4(), "tenant_id": tenant.id, "channel": Channel.sim, "user_id": user.id,
                "device_id": device.id, "device_call_id": e.device_call_id, "customer_phone": phone,
                "direction": direction, "sim_slot": e.sim_slot, "subscription_id": e.subscription_id,
                "started_at": e.started_at, "ring_seconds": max(e.ring_seconds, 0),
                "duration_seconds": max(e.duration, 0),
                "in_working_hours": in_working_hours(e.started_at, tenant.timezone, wh),
                "result_tag": default_result_tag(direction, e.duration),
                "recording_status": (RecordingStatus.pending if connected and e.duration >= RECORDING_MIN_SECONDS
                                     else RecordingStatus.not_expected),
                "ai_status": AIStatus.not_eligible})
        # one idempotent bulk upsert keyed by (tenant, device, device_call_id)
        res = await db.execute(insert(Call).values(values).on_conflict_do_nothing(
            index_elements=["tenant_id", "device_id", "device_call_id"]).returning(
            Call.id, Call.device_call_id, Call.direction, Call.duration_seconds, Call.started_at,
            Call.recording_status))
        inserted = {r.device_call_id: r for r in res}
    dup_ids = [e.device_call_id for e, _, _ in rows if e.device_call_id not in inserted]
    existing: dict[str, Any] = {}
    updated = 0
    if dup_ids:
        existing = {c.device_call_id: c for c in (await db.execute(select(Call).where(
            Call.tenant_id == tenant.id, Call.device_id == device.id, Call.device_call_id.in_(dup_ids)))).scalars()}
        fresh = {e.device_call_id: (e, d) for e, _, d in rows if e.device_call_id in existing}
        for dcid, (e, direction) in fresh.items():
            if await _apply_call_log_update(db, tenant, existing[dcid], e, direction):
                updated += 1
    for e, _, _ in rows:
        if e.device_call_id in inserted:
            r = inserted[e.device_call_id]
            mapping.append({"device_call_id": e.device_call_id, "call_id": str(r.id), "lead_id": None,
                            "recording_expected": r.recording_status == RecordingStatus.pending,
                            "duplicate": False})
        elif e.device_call_id in existing:
            c = existing[e.device_call_id]
            mapping.append({"device_call_id": e.device_call_id, "call_id": str(c.id),
                            "lead_id": str(c.lead_id) if c.lead_id else None,
                            "recording_expected": c.recording_status == RecordingStatus.pending, "duplicate": True})
    device.last_sync_at = now
    await _bump_many(tenant, user.id, list(inserted.values()))
    if inserted and hasattr(ctx, "extras"):
        from app.workers.queue import enqueue
        tid, uid = str(tenant.id), str(user.id)
        bucket = int(now.timestamp() // 2)
        ctx.extras.setdefault("after_commit", []).append(
            lambda: enqueue("process_calls", tid, uid, job_id=f"process_calls:{uid}:{bucket}"))
    if updated:
        from app.services.metrics import invalidate_live
        tid_ = tenant.id
        day_ = local_today(tenant.timezone)
        if hasattr(ctx, "extras"):
            ctx.extras.setdefault("after_commit", []).append(lambda: invalidate_live(tid_, day_))
    return {"accepted": len(inserted), "duplicates": len(dup_ids), "updated": updated, "rejected": rejected,
            "calls": mapping, "server_time": now.isoformat()}


async def _apply_call_log_update(db: AsyncSession, tenant: Tenant, call: Call, e: SyncEntry,
                                 direction: Direction) -> bool:
    """A re-sent call-log row whose duration / direction / ring time changed on the
    phone (some dialers finalise the row after the call ends). The phone's call
    log is the source of truth, so the stored call follows it. A result tag the
    telecaller already chose is kept; only the automatic default follows."""
    new_dur, new_ring = max(e.duration, 0), max(e.ring_seconds, 0)
    if (call.duration_seconds == new_dur and call.direction == direction
            and (call.ring_seconds or 0) == new_ring):
        return False
    old_default = default_result_tag(call.direction, call.duration_seconds)
    was_missed = call.direction in (Direction.missed, Direction.rejected)
    call.duration_seconds, call.direction, call.ring_seconds = new_dur, direction, new_ring
    if call.result_tag == old_default:
        call.result_tag = default_result_tag(direction, new_dur)
    connected = new_dur > 0 and direction in (Direction.incoming, Direction.outgoing)
    if connected and new_dur >= RECORDING_MIN_SECONDS and call.recording_status == RecordingStatus.not_expected:
        call.recording_status = RecordingStatus.pending
    elif not (connected and new_dur >= RECORDING_MIN_SECONDS) and call.recording_status == RecordingStatus.pending:
        call.recording_status = RecordingStatus.not_expected
    if was_missed and direction not in (Direction.missed, Direction.rejected):
        # it turned out to be an answered call: drop the missed-call alerts
        for lvl in ("yellow", "red", "notreturned"):
            await alerts.resolve_by_key(db, tenant.id, f"missed:{call.id}:{lvl}")
    return True


async def _bump_many(tenant: Tenant, user_id: uuid.UUID, rows: list[Any]) -> None:
    if not rows:
        return
    pipe = get_redis().pipeline(transaction=False)
    for r in rows:
        _bump_ops(pipe, tenant, user_id, r)
    await safe(pipe.execute())


async def process_user_calls(tenant_id: uuid.UUID, user_id: uuid.UUID, batch: int = 500) -> int:
    """Lead link, shared customers, missed/returned and callback logic and
    alerts for a telecaller's newly synced calls, strictly in call order.
    Serialised per telecaller with a transaction-level advisory lock; safe to
    run repeatedly (only ``processed_at IS NULL`` rows are touched)."""
    from sqlalchemy import text as sql_text

    from app.database import tenant_session
    total = 0
    while True:
        async with tenant_session(tenant_id) as db:
            await db.execute(sql_text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"calls:{user_id}"})
            tenant = await db.get(Tenant, tenant_id)
            user = await db.get(User, user_id)
            calls = (await db.execute(select(Call).where(
                Call.tenant_id == tenant_id, Call.user_id == user_id, Call.processed_at.is_(None))
                .order_by(Call.started_at, Call.id).limit(batch))).scalars().all()
            for c in calls:
                await _process_new_call(db, tenant, user, c)  # type: ignore[arg-type]
                c.processed_at = utcnow()
            total += len(calls)
        if len(calls) < batch:
            break
    if total:
        from app.services.metrics import invalidate_live
        async with tenant_session(tenant_id) as db:
            t = await db.get(Tenant, tenant_id)
            await invalidate_live(tenant_id, local_today(t.timezone))  # type: ignore[union-attr]
    return total


async def _process_new_call(db: AsyncSession, tenant: Tenant, user: User, call: Call) -> None:
    at = call.started_at
    via = CreatedVia.outgoing_call if call.direction == Direction.outgoing else CreatedVia.incoming_call
    lead, created = await upsert_lead(db, tenant, {"phone": call.customer_phone,
                                                   "source": "Outgoing call" if via == CreatedVia.outgoing_call
                                                   else "Incoming call"},
                                      created_via=via, actor_id=user.id, owner_id=user.id, at=at, notify=False)
    call.lead_id = lead.id
    if not created:
        if call.direction != Direction.blocked:
            await shared.touch(db, lead, user.id, Channel.sim, at)
        if call.direction in (Direction.incoming, Direction.missed, Direction.rejected):
            await shared.returning_customer(db, lead, at)
    if call.direction != Direction.blocked:
        if lead.first_contact_at is None or at < lead.first_contact_at:
            lead.first_contact_at = at
        if lead.last_contact_at is None or at > lead.last_contact_at:
            lead.last_contact_at = at
        if call.direction == Direction.outgoing and (lead.first_outgoing_call_at is None
                                                     or at < lead.first_outgoing_call_at):
            lead.first_outgoing_call_at = at
            if lead.status == "New" and call.duration_seconds > 0:
                lead.status = "Contacted"
        if lead.status == "New" and call.duration_seconds > 0:
            lead.status = "Contacted"
    await add_event(db, tenant.id, lead.id, "call", user.id,
                    {"direction": call.direction.value, "duration": call.duration_seconds, "call_id": str(call.id)},
                    ref_id=call.id, at=at)

    th = thresholds(tenant.settings)["missed_return"]
    if call.direction == Direction.outgoing:
        # this call returns earlier missed calls of the same telecaller to the same number
        pending = (await db.execute(select(Call).where(
            Call.tenant_id == tenant.id, Call.user_id == user.id, Call.customer_phone == call.customer_phone,
            Call.direction.in_([Direction.missed, Direction.rejected]), Call.returned_at.is_(None),
            Call.started_at < at, Call.started_at >= at - timedelta(days=CALLBACK_WINDOW_DAYS)))).scalars().all()
        for m in pending:
            m.returned_at = at
            m.return_call_id = call.id
            m.returned_in_minutes = int((at - m.started_at).total_seconds() // 60)
            if m.returned_in_minutes > th["green_max_min"]:
                m.result_tag = "Callback returned late"
            for lvl in ("yellow", "red", "notreturned"):
                await alerts.resolve_by_key(db, tenant.id, f"missed:{m.id}:{lvl}")
    else:
        # customer called back: incoming from a number this tenant called unanswered in the last 7 days
        prev = (await db.execute(select(Call).where(
            Call.tenant_id == tenant.id, Call.customer_phone == call.customer_phone,
            Call.direction == Direction.outgoing, Call.duration_seconds == 0, Call.started_at < at,
            Call.started_at >= at - timedelta(days=CALLBACK_WINDOW_DAYS)).order_by(Call.started_at.desc())
        )).scalars().first()
        if prev is not None and call.direction != Direction.blocked:
            call.is_callback = True
            call.callback_of_call_id = prev.id
            if call.direction in (Direction.missed, Direction.rejected):
                await alerts.raise_alert(
                    db, tenant.id, "callback_not_picked", Severity.red,
                    f"Diala noticed {lead.name or mask(call.customer_phone)} called back and nobody picked up.",
                    "Customer callback not picked up", f"callback:{call.id}", user_id=user.id, lead_id=lead.id,
                    call_id=call.id)


# --------------------------------------------------------------- recordings
def match_recording(candidates: Iterable[Call], file_ts: datetime, phone: str | None,
                    rec_duration: int | None) -> Call | None:
    """Same number (when the file name has one) and file time within +-90 s of
    the call's start **or end** (dialers stamp files at either moment); if several
    fit, the closest duration wins (then closest time)."""
    fits = []
    for c in candidates:
        if phone and c.customer_phone != phone:
            continue
        ended = c.started_at + timedelta(seconds=max(c.duration_seconds or 0, 0))
        delta = min(abs((file_ts - c.started_at).total_seconds()), abs((file_ts - ended).total_seconds()))
        if delta > MATCH_WINDOW_SECONDS:
            continue
        dur_gap = abs((rec_duration if rec_duration is not None else c.duration_seconds) - c.duration_seconds)
        fits.append((dur_gap, delta, c))
    if not fits:
        return None
    fits.sort(key=lambda x: (x[0], x[1]))
    return fits[0][2]


def phone_from_filename(name: str) -> str | None:
    import re
    digits = re.findall(r"(\+?\d{10,13})", name)
    for d in digits:
        try:
            return normalize(d)
        except InvalidPhone:
            continue
    return None


async def candidate_calls(db: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID, file_ts: datetime
                          ) -> list[Call]:
    """Calls whose start or end lies within +-90 s of the file time. Calls are
    fetched from up to MAX_CALL_SECONDS before the file time, then filtered so
    only those whose start or end fits are returned."""
    win = timedelta(seconds=MATCH_WINDOW_SECONDS)
    rows = (await db.execute(select(Call).where(
        Call.tenant_id == tenant_id, Call.user_id == user_id,
        Call.started_at >= file_ts - win - timedelta(seconds=MAX_CALL_SECONDS),
        Call.started_at <= file_ts + win, Call.recording_status.in_([RecordingStatus.pending,
                                                                     RecordingStatus.missing])))).scalars()
    out = []
    for c in rows:
        ended = c.started_at + timedelta(seconds=max(c.duration_seconds or 0, 0))
        if abs((file_ts - c.started_at).total_seconds()) <= win.total_seconds() or \
                abs((file_ts - ended).total_seconds()) <= win.total_seconds():
            out.append(c)
    return out


async def recompute_capture(db: AsyncSession, device: Device) -> None:
    since = utcnow() - timedelta(days=7)
    elig = and_(Call.device_id == device.id, Call.duration_seconds >= 10, Call.started_at >= since,
                Call.direction.in_([Direction.incoming, Direction.outgoing]))
    from sqlalchemy import func
    tot, cap = (await db.execute(select(func.count(), func.count().filter(
        Call.recording_status == RecordingStatus.uploaded)).where(elig))).one()
    device.capture_rate_7d = round(cap / tot * 100, 2) if tot else None


# ---------------------------------------------------------------- heartbeat
TAMPER_CHECKS = {
    "call_log_permission_revoked": lambda h: h.get("permissions", {}).get("call_log") is False,
    "phone_state_permission_revoked": lambda h: h.get("permissions", {}).get("phone_state") is False,
    "storage_permission_revoked": lambda h: h.get("permissions", {}).get("storage") is False,
    "recorder_disabled": lambda h: h.get("recorder_enabled") is False,
    "battery_optimisation_on": lambda h: h.get("battery_optimisation_off") is False,
    "autostart_blocked": lambda h: h.get("autostart_ok") is False,
    "work_sim_missing": lambda h: h.get("work_sim_present") is False,
    "call_log_entries_deleted": lambda h: bool(h.get("deleted_call_log_ids")),
}


async def heartbeat(db: AsyncSession, ctx: Any, hb: dict[str, Any]) -> dict[str, Any]:
    dev: Device = ctx.device
    now = utcnow()
    prev_version = dev.app_version
    for f in ("recorder_enabled", "battery_optimisation_off", "autostart_ok", "storage_free_mb", "network"):
        if hb.get(f) is not None:
            setattr(dev, f, hb[f])
    if hb.get("permissions") is not None:
        dev.permissions = hb["permissions"]
    if hb.get("recordings_pending") is not None:
        dev.recordings_pending = hb["recordings_pending"]
    if hb.get("app_version"):
        dev.app_version = hb["app_version"]
    dev.last_heartbeat_at = now
    flags = [name for name, check in TAMPER_CHECKS.items() if check(hb)]
    if hb.get("device_time"):
        skew = abs((hb["device_time"] - now).total_seconds())
        if skew > 300:
            flags.append("clock_skew")
    if prev_version and hb.get("app_version") and hb["app_version"] < prev_version:
        flags.append("app_downgraded")
    dev.tamper_flags = flags
    deleted = [str(x) for x in (hb.get("deleted_call_log_ids") or [])]
    if deleted:
        await _record_deleted_calls(db, ctx, deleted)
    if flags:
        severe = [f for f in flags if f not in ("battery_optimisation_on", "autostart_blocked")]
        sev = Severity.red if severe else Severity.yellow
        text = ", ".join(f.replace("_", " ") for f in flags)
        await alerts.raise_alert(db, ctx.tenant_id, "device_issue", sev,
                                 f"Diala noticed a problem on {ctx.user.name}'s phone: {text}.",
                                 f"Device health: {text}", f"device:{dev.id}:{local_today(ctx.tz)}:{','.join(flags)}",
                                 user_id=ctx.user_id)
        if severe:
            from app.services import ops_alerts
            ops_alerts.notify("devices", f"Device issue: {ctx.tenant.name}",
                              f"{ctx.user.name}: {text}", dedupe_key=f"dev:{dev.id}:{','.join(severe)}",
                              window_seconds=6 * 3600)
    # a heartbeat arrived, so the phone is online again: close today's "phone offline" alert
    await alerts.resolve_by_key(db, ctx.tenant_id, f"heartbeat:{dev.id}:{local_today(ctx.tz)}")
    return {"server_time": now.isoformat(), "next_heartbeat_seconds": 900, "tamper_flags": flags,
            "setup_passed": dev.setup_passed_at is not None}


async def _record_deleted_calls(db: AsyncSession, ctx: Any, device_call_ids: list[str]) -> None:
    """The phone reports work-SIM call-log rows that disappeared. Raise one red
    alert per day naming how many (and which synced calls they were)."""
    known = (await db.execute(select(Call.id, Call.customer_phone, Call.started_at).where(
        Call.tenant_id == ctx.tenant_id, Call.device_id == ctx.device.id,
        Call.device_call_id.in_(device_call_ids)))).all()
    n = len(device_call_ids)
    detail = f"{n} call{'s' if n != 1 else ''} deleted from the work SIM call log"
    if known:
        detail += f" ({len(known)} already synced to Diala and kept)"
    await alerts.raise_alert(db, ctx.tenant_id, "call_log_deleted", Severity.red,
                             f"Diala noticed {detail} on {ctx.user.name}'s phone.", "Calls deleted from call log",
                             f"call_log_deleted:{ctx.device.id}:{local_today(ctx.tz)}", user_id=ctx.user_id)
    from app.services import audit as A
    await A.audit(db, "call_log_deleted", tenant_id=ctx.tenant_id, actor_id=ctx.user_id,
                  device_id=ctx.device_id, meta={"count": n, "synced": len(known),
                                                 "device_call_ids": device_call_ids[:100]})


REQUIRED_SETUP = ("call_log", "phone_state", "storage")


def evaluate_setup(body: dict[str, Any]) -> list[str]:
    failed = [f"permission:{p}" for p in REQUIRED_SETUP if not body.get("permissions", {}).get(p)]
    for f in ("recorder_enabled", "battery_optimisation_off", "work_sim_detected"):
        if not body.get(f):
            failed.append(f)
    return failed


_ = update
