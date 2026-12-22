"""Tenant settings with defaults (``tenants.settings`` JSON)."""
from __future__ import annotations

import copy
from typing import Any

from app.utils.time import DEFAULT_WORKING_HOURS

MONITORING_CONSENT_VERSION = "v1"
MONITORING_CONSENT_TEXT = (
    "Diala, your team's AI, tracks calls made and received on your registered work SIM only: number, time, "
    "duration and the dialer's call recording. Your personal SIM, other apps, messages, photos and location "
    "(except at site-visit check-in) are never tracked. Your company uses this to measure work, review calls "
    "and coach the team. By accepting, you agree to this monitoring of your work SIM."
)

DEFAULT_ALERT_THRESHOLDS: dict[str, Any] = {
    "missed_return": {"green_max_min": 15, "yellow_max_min": 60},
    "daily_calls_vs_target": {"green_min_pct": 100, "yellow_min_pct": 70},
    "idle": {"gap_min": 15, "green_max_min": 30, "yellow_max_min": 60},
    "recording_capture": {"green_min_pct": 95, "yellow_min_pct": 85},
    "speed_to_lead": {"green_max_min": 5, "yellow_max_min": 30},
    "heartbeat_silence_min": 30,
    "short_call_seconds": 10,
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "leaderboard_visible_to_telecallers": True,
    "track_working_hours_only": False,
    "report_times": {"morning_plan": "09:00", "morning_brief_manager": "09:00", "morning_brief_owner": "09:30",
                     "evening_report_manager": "19:00", "evening_report_owner": "19:30",
                     "weekly_summary": "09:30", "listen_list": "08:30"},
    "report_channels": {"default": ["dashboard_inbox"], "telecaller": ["app"]},
    "alert_thresholds": DEFAULT_ALERT_THRESHOLDS,
    "auto_reassign": {"enabled": False, "days": 7, "rule": "round_robin"},
    "recording_consent_line": "This call may be recorded for quality and training purposes.",
    "default_targets": {"calls_made": 100},
    "leaderboard_metric": "connected",
}


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def effective(settings: dict[str, Any] | None) -> dict[str, Any]:
    return _merge(DEFAULT_SETTINGS, settings or {})


def thresholds(settings: dict[str, Any] | None) -> dict[str, Any]:
    return effective(settings)["alert_thresholds"]


def working_hours(tenant: Any) -> dict[str, Any]:
    return tenant.working_hours or DEFAULT_WORKING_HOURS
