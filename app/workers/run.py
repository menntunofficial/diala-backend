"""Standalone background process (local docker-compose ``worker`` service).

In ECS the same arq consumer + scheduler run inside the API containers
(host leader lease). Locally the API runs with ENABLE_BACKGROUND=false and this
process takes the leases instead. Safe to run alongside API containers: the
leases and the cron once-only lock still guarantee single execution.
"""
from __future__ import annotations

import asyncio
import logging
import signal

from app.bootstrap.arq_worker_leader import ArqWorkerLeader
from app.bootstrap.scheduler_leader import SchedulerLeader
from app.config import get_settings, warn_disabled_features
from app.logging_config import configure_logging


async def main() -> None:
    configure_logging()
    warn_disabled_features(get_settings())
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    leaders = [ArqWorkerLeader(), SchedulerLeader()]
    for l in leaders:
        l.start()
    logging.getLogger("diala.worker").info("background worker running")
    await stop.wait()
    for l in leaders:
        await l.stop()


if __name__ == "__main__":
    asyncio.run(main())
