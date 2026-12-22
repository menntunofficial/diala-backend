"""Super-admin daily digest (08:00 IST, SNS daily-digest topic + dashboard),
subscription reminders (10:00 IST, SNS billing; never auto-suspends) and the
hourly ops digest (SNS errors, only when something happened)."""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select

from app.database import admin_session
from app.enums import TenantStatus
from app.models_tenancy import Tenant
from app.services import ops_alerts, platform
from app.services.subscriptions import renewals
from app.utils.time import local_today, utcnow


async def build_digest(db: Any, today: date) -> dict[str, Any]:
    since = utcnow() - timedelta(days=1)
    new = (await db.execute(select(Tenant).where(Tenant.created_at >= since))).scalars().all()
    risk = (await db.execute(select(Tenant).where(Tenant.health_tag.in_(["Low usage", "Payment due",
                                                                         "Device issues"]),
                                                  Tenant.status != TenantStatus.closed))).scalars().all()
    health = await platform.system_health(db)
    k = await platform.kpis(db, today)
    ren = await renewals(db, today, 7)
    lines = [f"Diala daily digest for {today.isoformat()}",
             f"Active tenants {k['active_tenants']}, trials {k['trials']}, paid seats {k['paid_seats']}, "
             f"MRR INR {k['mrr_inr']:,.0f}",
             f"Revenue this month INR {k['revenue_month_inr']:,.0f}; AI cost INR {k['cost_month_inr']:,.0f}; "
             f"margin {k['margin_pct'] if k['margin_pct'] is not None else '-'}%",
             f"New tenants (24h): {', '.join(t.name for t in new) or 'none'}",
             f"At-risk tenants: {', '.join(f'{t.name} ({t.health_tag})' for t in risk) or 'none'}",
             f"Failed uploads {health['failed_uploads']}, failed AI jobs {health['failed_ai_jobs']}, "
             f"webhook errors {health['webhook_errors']}, capture rate {health['capture_rate'] or '-'}%",
             f"Payments due in 7 days: {len(ren['due'])}; overdue: {len(ren['overdue'])}"]
    return {"date": today.isoformat(), "kpis": k, "new_tenants": [{"id": str(t.id), "name": t.name} for t in new],
            "at_risk": [{"id": str(t.id), "name": t.name, "health_tag": t.health_tag} for t in risk],
            "system_health": health, "payments": ren, "text": "\n".join(lines)}


async def send_digest() -> dict[str, Any]:
    today = local_today("Asia/Kolkata")
    async with admin_session() as db:
        d = await build_digest(db, today)
    await ops_alerts.send("daily_digest", f"Daily digest {today}", d["text"], dedupe_key=f"digest:{today}",
                          window_seconds=20 * 3600)
    return d


async def subscription_reminders() -> dict[str, int]:
    today = local_today("Asia/Kolkata")
    async with admin_session() as db:
        ren = await renewals(db, today, 7)
    if ren["due"] or ren["overdue"]:
        body = ["Subscriptions needing attention (Diala never suspends automatically):"]
        body += [f"DUE  {r['tenant']}: ends {r['period_end']} ({r['days_left']} days), {r['seats']} seats"
                 for r in ren["due"]]
        body += [f"OVERDUE  {r['tenant']}: ended {r['period_end']}, status {r['status']}" for r in ren["overdue"]]
        await ops_alerts.send("billing", f"{len(ren['due'])} renewals due, {len(ren['overdue'])} overdue",
                              "\n".join(body), dedupe_key=f"renewals:{today}", window_seconds=20 * 3600)
    return {"due": len(ren["due"]), "overdue": len(ren["overdue"])}


async def ops_alert_digest() -> dict[str, Any]:
    failures, errors = await ops_alerts.pop_hourly_counters()
    if not failures and not errors:
        return {"sent": False}
    lines = ["Last hour:"] + [f"job {k}: {v} failures" for k, v in failures.items()] + \
            [f"error {k}: {v}" for k, v in errors.items()]
    await ops_alerts.send("errors", "Hourly ops summary", "\n".join(lines))
    from app.logging_config import emit_metric
    emit_metric("JobFailuresHourly", sum(int(v) for v in failures.values()))
    return {"sent": True, "failures": failures, "errors": errors}


_ = func
