"""Async SQLAlchemy engine, tenant-scoped sessions and RLS context.

Isolation layers
----------------
1. Every service query filters by ``tenant_id`` (see ``app.services.repo``).
2. PostgreSQL Row-Level Security. Each transaction runs ``SET LOCAL ROLE``:
   * ``diala_app``   – RLS enforced, ``app.tenant_id`` decides the visible rows
   * ``diala_admin`` – super-admin / system jobs, policy ``USING (true)``
   The role + tenant are stored in ``session.info`` and re-applied by an
   ``after_begin`` listener, so even a new transaction after a commit inside
   the same session never runs without the context.

The pool is deliberately small: replicas(10) x workers(2) x (pool 3 + overflow 2)
= 100 connections at full scale-out, below the pilot RDS ``max_connections``.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Awaitable, Callable, TypeVar

from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.config import get_settings

log = logging.getLogger("diala.db")

ROLE_APP = "diala_app"
ROLE_ADMIN = "diala_admin"
ROLE_READONLY = "diala_readonly"
_ALLOWED_ROLES = {ROLE_APP, ROLE_ADMIN, ROLE_READONLY}

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def _connect_args() -> dict[str, Any]:
    s = get_settings()
    args: dict[str, Any] = {"server_settings": {"application_name": f"diala-api-{s.APP_VERSION}",
                                                "timezone": "UTC"},
                            "command_timeout": 60}
    if s.DB_SSLMODE in {"require", "verify-ca", "verify-full"}:
        args["ssl"] = "require"
    return args


def get_engine() -> AsyncEngine:
    global _engine, _sessionmaker
    if _engine is None:
        s = get_settings()
        _engine = create_async_engine(
            s.database_url,
            pool_size=s.DB_POOL_SIZE,
            max_overflow=s.DB_MAX_OVERFLOW,
            pool_timeout=s.DB_POOL_TIMEOUT,
            pool_recycle=s.DB_POOL_RECYCLE,
            pool_pre_ping=True,
            connect_args=_connect_args(),
        )
        _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False, autoflush=True)
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    get_engine()
    assert _sessionmaker is not None
    return _sessionmaker


async def dispose_engine() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine, _sessionmaker = None, None


@event.listens_for(Session, "after_begin")
def _apply_rls_context(session: Session, transaction: Any, connection: Any) -> None:
    role = session.info.get("db_role")
    if role is None:
        return
    if role not in _ALLOWED_ROLES:  # never interpolate anything else
        raise RuntimeError(f"invalid db role {role}")
    tid = session.info.get("tenant_id")
    # one round trip: set_config('role', ..., true) is SET LOCAL ROLE
    connection.execute(
        text("SELECT set_config('role', :r, true), set_config('app.tenant_id', :t, true), "
             "set_config('app.user_id', :u, true)"),
        {"r": role, "t": str(tid) if tid else "", "u": str(session.info.get("user_id") or "")},
    )


def _new_session(role: str, tenant_id: uuid.UUID | str | None, user_id: Any = None) -> AsyncSession:
    sess = get_sessionmaker()()
    sess.info["db_role"] = role
    sess.info["tenant_id"] = str(tenant_id) if tenant_id else None
    sess.info["user_id"] = str(user_id) if user_id else None
    return sess


@asynccontextmanager
async def _unit_of_work(sess: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Commit on success, roll back on error. Inner commits are allowed: the
    ``after_begin`` hook re-applies role + tenant to every new transaction."""
    try:
        yield sess
        await sess.commit()
    except BaseException:
        await sess.rollback()
        raise
    finally:
        await sess.close()


@asynccontextmanager
async def tenant_session(tenant_id: uuid.UUID | str, user_id: Any = None) -> AsyncIterator[AsyncSession]:
    """Session bound to one tenant; RLS hides every other tenant's rows."""
    if not tenant_id:
        raise ValueError("tenant_session requires a tenant id")
    sess = _new_session(ROLE_APP, tenant_id, user_id)
    async with _unit_of_work(sess) as s:
        yield s


@asynccontextmanager
async def admin_session(user_id: Any = None) -> AsyncIterator[AsyncSession]:
    """Cross-tenant session (super admin endpoints, auth lookups, system jobs)."""
    sess = _new_session(ROLE_ADMIN, None, user_id)
    async with _unit_of_work(sess) as s:
        yield s


@asynccontextmanager
async def raw_session() -> AsyncIterator[AsyncSession]:
    """Owner-level session without role switch (migrations/CLI/tests only)."""
    async with _unit_of_work(get_sessionmaker()()) as s:
        yield s


T = TypeVar("T")
_TRANSIENT = ("connection was closed", "connection is closed", "terminating connection",
              "server closed the connection", "connectiondoesnotexist", "cannot connect", "timeout")


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (InterfaceError, ConnectionError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, (OperationalError, DBAPIError)):
        if getattr(exc, "connection_invalidated", False):
            return True
        msg = str(exc).lower()
        return any(t in msg for t in _TRANSIENT)
    return False


def _is_auth_failure(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "password authentication failed" in msg or "invalidpassworderror" in msg


def db_retry(attempts: int = 3, base_delay: float = 0.2) -> Callable[[Callable[..., Awaitable[T]]], Callable[..., Awaitable[T]]]:
    """Retry an async unit of work on transient disconnects.

    On an authentication failure (rotated RDS master secret) the engine is
    disposed and settings re-read, so the next attempt reconnects with the
    credentials currently injected into the task.
    """
    def deco(fn: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
        @functools.wraps(fn)
        async def wrapper(*a: Any, **kw: Any) -> T:
            for i in range(attempts):
                try:
                    return await fn(*a, **kw)
                except Exception as exc:  # noqa: BLE001
                    if _is_auth_failure(exc):
                        from app.config import reset_settings_cache
                        reset_settings_cache()
                        await dispose_engine()
                    elif not _is_transient(exc) or i == attempts - 1:
                        raise
                    if i == attempts - 1:
                        raise
                    log.warning("transient db error, retrying (%s/%s): %s", i + 1, attempts, type(exc).__name__)
                    await asyncio.sleep(base_delay * (2 ** i))
            raise RuntimeError("unreachable")
        return wrapper
    return deco


async def ping_db() -> bool:
    async with get_engine().connect() as conn:
        await conn.execute(text("SELECT 1"))
    return True
