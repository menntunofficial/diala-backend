"""Response models for the dashboard endpoints (published in OpenAPI and
validated on every response)."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class _M(BaseModel):
    model_config = ConfigDict(extra="allow")


class FiltersOut(_M):
    date_from: str
    date_to: str
    team_id: str | None = None
    user_id: str | None = None
    project_id: str | None = None
    source: str | None = None
    timezone: str


class Tile(_M):
    key: str
    label: str
    value: Any = None
    unit: str | None = None
    previous: Any = None
    change: float | None = None
    change_pct: float | None = None
    colour: str | None = None
    colour_reason: str | None = None


class AlertOut(_M):
    id: str
    type: str
    severity: str
    colour: str
    colour_reason: str | None = None
    message: str
    status: str
    created_at: str | None = None


class HourPoint(_M):
    hour: int
    today: int
    avg_4w_same_weekday: float


class StatusRow(_M):
    user_id: str
    name: str
    status: str
    colour: str
    colour_reason: str | None = None
    last_call_at: str | None = None
    calls_made: int
    target: float | None = None
    target_colour: str
    target_colour_reason: str


class LeaderRow(_M):
    name: str | None = None
    value: float | int
    rank: int


class Leaderboard(_M):
    metric: str
    top: list[LeaderRow]
    bottom: list[LeaderRow]


class HomeOut(_M):
    filters: FiltersOut
    tiles: list[Tile]
    red_alerts: list[AlertOut]
    calls_by_hour: list[HourPoint]
    telecaller_status: list[StatusRow]
    leaderboard: Leaderboard


class CellColour(_M):
    colour: str
    colour_reason: str


class TelecallerRow(_M):
    user_id: str
    name: str | None = None
    calls_made: int
    connected: int
    talk_seconds: int
    colours: dict[str, CellColour]


class TrendPoint(_M):
    date: str
    calls_made: int
    connected: int
    talk_seconds: int


class TrendSeries(_M):
    user_id: str
    name: str | None = None
    series: list[TrendPoint]


class TelecallersOut(_M):
    filters: FiltersOut
    tiles: list[Tile]
    comparison: list[dict[str, Any]]
    daily_trend: list[TrendSeries]
    table: list[TelecallerRow]


class OutcomeDay(_M):
    date: str
    counts: dict[str, int]


class CallsOut(_M):
    filters: FiltersOut
    tiles: list[Tile]
    outcome_split: list[OutcomeDay]


class FunnelStage(_M):
    stage: str
    count: int
    drop_off: int
    drop_off_pct: float | None = None


class LeadsOut(_M):
    filters: FiltersOut
    tiles: list[Tile]
    funnel: list[FunnelStage]
    sources: list[dict[str, Any]]
    lost_reasons: list[dict[str, Any]]
    ageing: list[dict[str, Any]]


class FollowupsOut(_M):
    filters: FiltersOut
    tiles: list[Tile]
    calendar: list[dict[str, Any]]
    discipline: list[dict[str, Any]]


class AIInsightsOut(_M):
    filters: FiltersOut
    listen_list: list[dict[str, Any]]
    hot_leads: list[dict[str, Any]]
    top_objections: list[dict[str, Any]]
    coaching_cards: list[dict[str, Any]]
    script_score_trend: list[dict[str, Any]]


class WinsOut(_M):
    filters: FiltersOut
    bookings_by_month: list[dict[str, Any]]
    leaderboard: dict[str, Any]
    badges: list[dict[str, Any]]
    commission: list[dict[str, Any]]


class AttendanceRow(_M):
    date: str
    user_id: str
    name: str | None = None
    checkin_at: str | None = None
    first_call_at: str | None = None
    last_call_at: str | None = None
    checkout_at: str | None = None
    active_hours: float
    idle_minutes: int
    leave_or_holiday: str | None = None
    colour: str
    colour_reason: str | None = None


class AttendanceOut(_M):
    filters: FiltersOut
    rows: list[AttendanceRow]


class SharedOut(_M):
    filters: FiltersOut
    items: list[dict[str, Any]]
    pending: int
