"""One APScheduler per container (host lease); the job bodies themselves are
protected cluster-wide by ``cron_lock.run_once``."""
from __future__ import annotations

import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.bootstrap.leader_lock import LeaderLease
from app.bootstrap.schedulers import build_scheduler

log = logging.getLogger("diala.scheduler")


class SchedulerLeader:
    def __init__(self) -> None:
        self.lease = LeaderLease("scheduler", per_host=True)
        self.scheduler: AsyncIOScheduler | None = None

    async def _start(self) -> None:
        self.scheduler = build_scheduler()
        self.scheduler.start()
        log.info("scheduler started with %d jobs", len(self.scheduler.get_jobs()))

    async def _stop(self) -> None:
        if self.scheduler is not None and self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        self.scheduler = None

    def start(self) -> None:
        self.lease.start(self._start, self._stop)

    async def stop(self) -> None:
        await self.lease.stop()
        await self._stop()
