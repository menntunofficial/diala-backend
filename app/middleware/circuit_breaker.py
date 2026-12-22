"""Small async circuit breaker used for Redis, Gemini, SNS and S3 calls.

closed -> (failures >= threshold) -> open -> (after reset_timeout) -> half-open
half-open: one trial call; success closes, failure re-opens.
State is per process on purpose: each replica protects its own event loop.
"""
from __future__ import annotations

import time
from typing import Any, Awaitable, Callable, TypeVar

T = TypeVar("T")


class CircuitOpenError(RuntimeError):
    def __init__(self, name: str):
        super().__init__(f"circuit '{name}' is open")
        self.name = name


class CircuitBreaker:
    def __init__(self, name: str, failure_threshold: int = 5, reset_timeout: float = 30.0):
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        self.failures = 0
        self.opened_at: float | None = None

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        if time.monotonic() - self.opened_at >= self.reset_timeout:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        return self.state != "open"

    def record_success(self) -> None:
        self.failures = 0
        self.opened_at = None

    def record_failure(self) -> None:
        self.failures += 1
        if self.failures >= self.failure_threshold or self.state == "half_open":
            self.opened_at = time.monotonic()

    async def call(self, fn: Callable[..., Awaitable[T]], *a: Any, **kw: Any) -> T:
        if not self.allow():
            raise CircuitOpenError(self.name)
        try:
            result = await fn(*a, **kw)
        except Exception:
            self.record_failure()
            raise
        self.record_success()
        return result


_breakers: dict[str, CircuitBreaker] = {}


def breaker(name: str, **kw: Any) -> CircuitBreaker:
    if name not in _breakers:
        _breakers[name] = CircuitBreaker(name, **kw)
    return _breakers[name]


def all_breakers() -> dict[str, str]:
    return {k: v.state for k, v in _breakers.items()}
