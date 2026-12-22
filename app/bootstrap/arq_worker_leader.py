"""One in-process arq consumer per container.

All gunicorn workers of a container compete for the host lease
``diala:lease:arq:{hostname}``; the holder runs an ``arq.Worker`` on its event
loop. If that worker process dies, its lease expires (30 s) and a standby
worker of the same container is promoted.
"""
from __future__ import annotations

import asyncio
import logging

from arq.worker import Worker

from app.bootstrap.leader_lock import LeaderLease
from app.workers.queue import QUEUE_NAME, redis_settings

log = logging.getLogger("diala.arq")


class ArqWorkerLeader:
    def __init__(self) -> None:
        self.lease = LeaderLease("arq", per_host=True)
        self.worker: Worker | None = None
        self.task: asyncio.Task | None = None

    async def _start(self) -> None:
        from app.workers.tasks import WorkerSettings
        self.worker = Worker(
            functions=WorkerSettings.functions, redis_settings=redis_settings(), queue_name=QUEUE_NAME,
            max_jobs=WorkerSettings.max_jobs, job_timeout=WorkerSettings.job_timeout,
            keep_result=WorkerSettings.keep_result, max_tries=WorkerSettings.max_tries,
            handle_signals=False, on_startup=None, on_shutdown=None, health_check_interval=30,
        )
        self.task = asyncio.create_task(self.worker.async_run(), name="arq-worker")
        log.info("arq consumer started in this process")

    async def _stop(self) -> None:
        if self.worker is not None:
            await self.worker.close()
        if self.task is not None:
            self.task.cancel()
        self.worker, self.task = None, None
        log.info("arq consumer stopped")

    def start(self) -> None:
        self.lease.start(self._start, self._stop)

    async def stop(self) -> None:
        await self.lease.stop()
        await self._stop()

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()
