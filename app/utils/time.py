"""Timezone helpers. Everything is stored in UTC; "today", reports and
schedules are computed in the tenant's timezone (default Asia/Kolkata)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Asia/Kolkata"
UTC = timezone.utc
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

DEFAULT_WORKING_HOURS = {d: {"start": "09:30", "end": "18:30", "off": d == "sun"} for d in WEEKDAYS}


def utcnow() -> datetime:
    return datetime.now(UTC)


def tz(name: str | None) -> ZoneInfo:
    return ZoneInfo(name or DEFAULT_TZ)


def local_now(tzname: str | None, now: datetime | None = None) -> datetime:
    return (now or utcnow()).astimezone(tz(tzname))


def local_today(tzname: str | None, now: datetime | None = None) -> date:
    return local_now(tzname, now).date()


def day_bounds_utc(d: date, tzname: str | None) -> tuple[datetime, datetime]:
    z = tz(tzname)
    start = datetime.combine(d, time.min, tzinfo=z)
    return start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC)


def range_bounds_utc(d_from: date, d_to: date, tzname: str | None) -> tuple[datetime, datetime]:
    return day_bounds_utc(d_from, tzname)[0], day_bounds_utc(d_to, tzname)[1]


def to_local(dt: datetime | None, tzname: str | None) -> datetime | None:
    return dt.astimezone(tz(tzname)) if dt else None


def parse_hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def working_window(d: date, tzname: str | None, working_hours: dict | None) -> tuple[datetime, datetime] | None:
    """UTC start/end of working hours on local date ``d`` or None if off."""
    wh = (working_hours or DEFAULT_WORKING_HOURS).get(WEEKDAYS[d.weekday()])
    if not wh or wh.get("off"):
        return None
    z = tz(tzname)
    start = datetime.combine(d, parse_hhmm(wh["start"]), tzinfo=z)
    end = datetime.combine(d, parse_hhmm(wh["end"]), tzinfo=z)
    return start.astimezone(UTC), end.astimezone(UTC)


def in_working_hours(dt: datetime, tzname: str | None, working_hours: dict | None) -> bool:
    d = dt.astimezone(tz(tzname)).date()
    win = working_window(d, tzname, working_hours)
    return bool(win and win[0] <= dt < win[1])


def resolve_range(range_name: str | None, date_from: date | None, date_to: date | None,
                  tzname: str | None, now: datetime | None = None) -> tuple[date, date]:
    today = local_today(tzname, now)
    if date_from or date_to:
        df = date_from or date_to or today
        dt = date_to or date_from or today
        if dt < df:
            df, dt = dt, df
        return df, dt
    r = (range_name or "today").lower()
    if r == "yesterday":
        y = today - timedelta(days=1)
        return y, y
    if r == "this_week":
        return today - timedelta(days=today.weekday()), today
    if r == "this_month":
        return today.replace(day=1), today
    if r == "last_7_days":
        return today - timedelta(days=6), today
    if r == "last_30_days":
        return today - timedelta(days=29), today
    return today, today
