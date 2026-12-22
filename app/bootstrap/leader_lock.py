"""Redis lease used to elect one leader among the gunicorn workers of a
container (host lease) or of the whole cluster.

The holder renews the lease every ``renew_every`` seconds; if the holder dies
the key expires after ``ttl`` seconds and a standby worker is promoted on its
next attempt.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from typing import Awaitable, Callable

from app.redis_client import get_redis, lkey

log = logging.getLogger("diala.leader")

_RENEW_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""
_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


def host_id() -> str:
    # ECS Fargate sets a unique hostname per task; fall back to the IP-ish name
    return os.environ.get("HOSTNAME") or socket.gethostname()


class LeaderLease:
    def __init__(self, name: str, *, per_host: bool = True, ttl: int = 30, renew_every: int = 10):
        self.key = lkey("lease", name, host_id()) if per_host else lkey("lease", name)
        self.token = f"{host_id()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.ttl = ttl
        self.renew_every = renew_every
        self.is_leader = False
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    async def try_acquire(self) -> bool:
        r = get_redis()
        try:
            if self.is_leader:
                ok = await r.eval(_RENEW_LUA, 1, self.key, self.token, self.ttl)
                self.is_leader = bool(ok)
            else:
                self.is_leader = bool(await r.set(self.key, self.token, nx=True, ex=self.ttl))
        except Exception as exc:  # noqa: BLE001 - redis down: nobody leads
            log.warning("lease %s check failed: %s", self.key, type(exc).__name__)
            self.is_leader = False
        return self.is_leader

    async def release(self) -> None:
        try:
            await get_redis().eval(_RELEASE_LUA, 1, self.key, self.token)
        except Exception:  # noqa: BLE001
            pass
        self.is_leader = False

    def start(self, on_acquire: Callable[[], Awaitable[None]], on_lose: Callable[[], Awaitable[None]]) -> None:
        async def loop() -> None:
            while not self._stop.is_set():
                was = self.is_leader
                now = await self.try_acquire()
                try:
                    if now and not was:
                        log.info("became leader for %s", self.key)
                        await on_acquire()
                    elif was and not now:
                        log.warning("lost leadership for %s", self.key)
                        await on_lose()
                except Exception:  # noqa: BLE001
                    log.exception("leader callback failed for %s", self.key)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.renew_every)
                except asyncio.TimeoutError:
                    pass
            if self.is_leader:
                await on_lose()
                await self.release()

        self._task = asyncio.create_task(loop(), name=f"lease:{self.key}")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=15)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
