"""Pagination, sorting and the global filters (section 10.1) for every list."""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable

from fastapi import Query
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.utils.time import range_bounds_utc, resolve_range

MAX_SIZE = 200


@dataclass
class PageParams:
    page: int
    size: int
    sort: str | None


def page_params(page: int = Query(1, ge=1, description="1-based page number"),
                size: int = Query(50, ge=1, le=MAX_SIZE, description="Items per page (max 200)"),
                sort: str | None = Query(None, description="Field to sort by; prefix with '-' for descending, "
                                                           "e.g. -created_at")) -> PageParams:
    return PageParams(page, size, sort)


@dataclass
class RawFilters:
    range: str | None
    date_from: date | None
    date_to: date | None
    team_id: uuid.UUID | None
    user_id: uuid.UUID | None
    project_id: uuid.UUID | None
    source: str | None


def global_filters(
    range: str | None = Query(None, pattern="^(today|yesterday|this_week|this_month|last_7_days|last_30_days)$",
                              description="Shortcut date range (tenant timezone)"),
    date_from: date | None = Query(None, description="Start date, tenant timezone (YYYY-MM-DD)"),
    date_to: date | None = Query(None, description="End date inclusive, tenant timezone"),
    team_id: uuid.UUID | None = Query(None),
    user_id: uuid.UUID | None = Query(None, description="Telecaller filter"),
    project_id: uuid.UUID | None = Query(None),
    source: str | None = Query(None, max_length=60),
) -> RawFilters:
    return RawFilters(range, date_from, date_to, team_id, user_id, project_id, source)


@dataclass
class Filters:
    d_from: date
    d_to: date
    start: datetime
    end: datetime
    team_id: uuid.UUID | None
    user_id: uuid.UUID | None
    project_id: uuid.UUID | None
    source: str | None
    tz: str

    @property
    def days(self) -> int:
        return (self.d_to - self.d_from).days + 1

    def as_dict(self) -> dict[str, Any]:
        return {"date_from": self.d_from.isoformat(), "date_to": self.d_to.isoformat(),
                "team_id": str(self.team_id) if self.team_id else None,
                "user_id": str(self.user_id) if self.user_id else None,
                "project_id": str(self.project_id) if self.project_id else None, "source": self.source,
                "timezone": self.tz}


def resolve_filters(raw: RawFilters, tz: str, default_range: str = "today", max_days: int | None = 366) -> Filters:
    d_from, d_to = resolve_range(raw.range or (None if (raw.date_from or raw.date_to) else default_range),
                                 raw.date_from, raw.date_to, tz)
    if max_days is not None and (d_to - d_from).days > max_days:
        raise ApiError(400, "range_too_large", "Date range cannot exceed one year")
    start, end = range_bounds_utc(d_from, d_to, tz)
    return Filters(d_from, d_to, start, end, raw.team_id, raw.user_id, raw.project_id, raw.source, tz)


async def paginate(db: AsyncSession, stmt: Select[Any], p: PageParams, sortable: dict[str, Any],
                   default_sort: str, serialize: Callable[[Any], Any], scalars: bool = True) -> dict[str, Any]:
    sort = p.sort or default_sort
    desc = sort.startswith("-")
    field = sort.lstrip("-")
    if field not in sortable:
        raise ApiError(400, "invalid_sort", f"Cannot sort by {field}", {"allowed": sorted(sortable)})
    col = sortable[field]
    total = (await db.execute(select(func.count()).select_from(stmt.order_by(None).subquery()))).scalar() or 0
    ordered = stmt.order_by(col.desc().nulls_last() if desc else col.asc().nulls_last())
    # stable tiebreaker
    pk = list(sortable.values())[0] if "id" not in sortable else sortable["id"]
    ordered = ordered.order_by(pk)
    rows = await db.execute(ordered.limit(p.size).offset((p.page - 1) * p.size))
    items = rows.scalars().all() if scalars else rows.all()
    return {"items": [serialize(r) for r in items], "page": p.page, "size": p.size, "total": total,
            "has_more": p.page * p.size < total, "sort": sort}


def iso(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, uuid.UUID):
        return str(v)
    if hasattr(v, "value"):
        return v.value
    return v
