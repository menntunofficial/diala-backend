"""Cron table (section 12).

Each container runs one APScheduler (host lease, see scheduler_leader.py).
Every job body is wrapped in the cluster-wide once-only lock
``cron:once:{job_key}:{time_bucket}``, so with N replicas each slot runs once.

* interval jobs: watches and roll-ups (every 5 / 15 minutes)
* platform jobs: fixed IST times (usage, health, retention, digests)
* ``tenant_daily_dispatch`` (every 5 min): for each tenant, in the tenant's
  own timezone, starts the daily jobs whose local time has passed and that have
  not completed for that local date (morning brief 09:00, evening report
  19:00, auto-reassign 02:00, ...). A missed slot catches up on the next tick.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.bootstrap.cron_lock import run_once

IST = "Asia/Kolkata"


@dataclass(frozen=True)
class CronJob:
    key: str
    target: str               # "module:function"
    interval_seconds: int | None = None
    cron: dict[str, Any] | None = None  # CronTrigger kwargs (IST)
    period_seconds: int = 60  # bucket size for the once-only lock


INTERVAL_JOBS = [
    CronJob("process_pending_calls", "app.workers.crons:process_pending_calls", 300, period_seconds=300),
    CronJob("recording_missing_check", "app.workers.crons:recording_missing_check", 900, period_seconds=900),
    CronJob("heartbeat_watch", "app.workers.crons:heartbeat_watch", 900, period_seconds=900),
    CronJob("missed_call_watch", "app.workers.crons:missed_call_watch", 300, period_seconds=300),
    CronJob("followup_status", "app.workers.crons:followup_status", 900, period_seconds=900),
    CronJob("idle_watch", "app.workers.crons:idle_watch", 900, period_seconds=900),
    CronJob("speed_to_lead_watch", "app.workers.crons:speed_to_lead_watch", 300, period_seconds=300),
    CronJob("rollup_metrics_today", "app.workers.crons:rollup_metrics_today", 900, period_seconds=900),
    CronJob("tenant_daily_dispatch", "app.workers.crons:tenant_daily_dispatch", 300, period_seconds=300),
]

PLATFORM_JOBS = [
    CronJob("usage_rollup", "app.workers.crons:usage_rollup", cron={"hour": 1, "minute": 0}, period_seconds=3600),
    CronJob("tenant_health", "app.workers.crons:tenant_health", cron={"hour": 1, "minute": 30}, period_seconds=3600),
    CronJob("retention", "app.workers.crons:retention", cron={"hour": 3, "minute": 30}, period_seconds=3600),
    CronJob("subscription_reminders", "app.workers.crons:subscription_reminders", cron={"hour": 10, "minute": 0},
            period_seconds=3600),
    CronJob("super_admin_digest", "app.workers.crons:super_admin_digest", cron={"hour": 8, "minute": 0},
            period_seconds=3600),
    CronJob("ops_alert_digest", "app.workers.crons:ops_alert_digest", cron={"minute": 5}, period_seconds=3600),
]

# per-tenant daily jobs: (job key, local HH:MM, weekday or None, function)
TENANT_DAILY = [
    ("rollup_finalise", "00:30", None, "app.workers.crons:t_rollup_finalise"),
    ("badges", "00:45", None, "app.workers.crons:t_badges"),
    ("auto_reassign", "02:00", None, "app.workers.crons:t_auto_reassign"),
    ("best_time_refresh", "03:00", None, "app.workers.crons:t_best_time_refresh"),
    ("weekly_coaching", "07:00", 0, "app.workers.crons:t_weekly_coaching"),
    ("listen_list", "08:30", None, "app.workers.crons:t_listen_list"),
    ("morning_plan", "09:00", None, "app.workers.crons:t_morning_plan"),
    ("morning_brief_manager", "09:00", None, "app.workers.crons:t_morning_brief_manager"),
    ("morning_brief_owner", "09:30", None, "app.workers.crons:t_morning_brief_owner"),
    ("weekly_summary", "09:30", 0, "app.workers.crons:t_weekly_summary"),
    ("evening_summary", "@end", None, "app.workers.crons:t_evening_summary"),
    ("evening_report_manager", "19:00", None, "app.workers.crons:t_evening_report_manager"),
    ("evening_report_owner", "19:30", None, "app.workers.crons:t_evening_report_owner"),
]


def resolve(target: str) -> Callable[[], Awaitable[Any]]:
    mod, fn = target.split(":")
    return getattr(importlib.import_module(mod), fn)


def _wrap(job: CronJob) -> Callable[[], Awaitable[Any]]:
    async def runner() -> None:
        await run_once(job.key, job.period_seconds, resolve(job.target))
    runner.__name__ = f"cron_{job.key}"
    return runner


def build_scheduler() -> AsyncIOScheduler:
    sched = AsyncIOScheduler(timezone=IST, job_defaults={"coalesce": True, "max_instances": 1,
                                                         "misfire_grace_time": 120})
    for job in INTERVAL_JOBS:
        sched.add_job(_wrap(job), IntervalTrigger(seconds=job.interval_seconds, timezone=IST), id=job.key,
                      replace_existing=True)
    for job in PLATFORM_JOBS:
        sched.add_job(_wrap(job), CronTrigger(timezone=IST, **(job.cron or {})), id=job.key, replace_existing=True)
    return sched
