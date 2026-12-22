"""Threshold rules -> (colour, colour_reason). Defaults in tenant_settings;
each tenant may override ``settings.alert_thresholds``."""
from __future__ import annotations

from typing import Any


def missed_return(minutes: float | None, day_over: bool, th: dict[str, Any]) -> tuple[str, str]:
    m = th["missed_return"]
    if minutes is None:
        if day_over:
            return "red", "Missed call never returned"
        return "yellow", "Missed call not returned yet"
    if minutes <= m["green_max_min"]:
        return "green", f"Returned in {int(minutes)} min (target {m['green_max_min']})"
    if minutes <= m["yellow_max_min"]:
        return "yellow", f"Returned in {int(minutes)} min, later than {m['green_max_min']}"
    return "red", f"Returned after {int(minutes)} min (over {m['yellow_max_min']})"


def callback_picked(picked: bool) -> tuple[str, str]:
    return ("green", "Customer callback picked up") if picked else ("red", "Customer callback not picked up")


def calls_vs_target(made: float, target: float | None, th: dict[str, Any]) -> tuple[str, str]:
    if not target:
        return "blue", "No target set"
    pct = made / target * 100
    t = th["daily_calls_vs_target"]
    if pct >= t["green_min_pct"]:
        return "green", f"{made:.0f} of {target:.0f} calls ({pct:.0f}%)"
    if pct >= t["yellow_min_pct"]:
        return "yellow", f"{made:.0f} of {target:.0f} calls ({pct:.0f}%), below target"
    return "red", f"{made:.0f} of {target:.0f} calls ({pct:.0f}%), under {t['yellow_min_pct']}%"


def idle(minutes: float, th: dict[str, Any]) -> tuple[str, str]:
    t = th["idle"]
    if minutes < t["green_max_min"]:
        return "green", f"Idle {int(minutes)} min"
    if minutes <= t["yellow_max_min"]:
        return "yellow", f"Idle {int(minutes)} min in working hours"
    return "red", f"Idle {int(minutes)} min in working hours (over {t['yellow_max_min']})"


def capture_rate(pct: float | None, th: dict[str, Any]) -> tuple[str, str]:
    if pct is None:
        return "grey", "No eligible calls yet"
    t = th["recording_capture"]
    if pct >= t["green_min_pct"]:
        return "green", f"{pct:.0f}% of calls recorded"
    if pct >= t["yellow_min_pct"]:
        return "yellow", f"{pct:.0f}% of calls recorded (target {t['green_min_pct']}%)"
    return "red", f"Only {pct:.0f}% of calls recorded"


def speed_to_lead(minutes: float | None, th: dict[str, Any]) -> tuple[str, str]:
    if minutes is None:
        return "grey", "No new leads"
    t = th["speed_to_lead"]
    if minutes <= t["green_max_min"]:
        return "green", f"First call in {minutes:.0f} min"
    if minutes <= t["yellow_max_min"]:
        return "yellow", f"First call in {minutes:.0f} min (target {t['green_max_min']})"
    return "red", f"First call after {minutes:.0f} min"


def followups_on_time(pct: float | None) -> tuple[str, str]:
    if pct is None:
        return "grey", "No follow-ups due"
    if pct >= 90:
        return "green", f"{pct:.0f}% of follow-ups on time"
    if pct >= 70:
        return "yellow", f"{pct:.0f}% of follow-ups on time"
    return "red", f"Only {pct:.0f}% of follow-ups on time"


def ratio_vs(value: float | None, prev: float | None, higher_is_better: bool = True) -> tuple[str, str]:
    """Generic tile colour vs yesterday."""
    if value is None or prev is None:
        return "blue", "No comparison"
    if value == prev:
        return "blue", "Same as yesterday"
    better = (value > prev) == higher_is_better
    return ("green", "Better than yesterday") if better else ("yellow", "Lower than yesterday")
