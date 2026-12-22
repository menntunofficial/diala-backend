# Diala metrics, thresholds and colours

All "day" boundaries are the tenant's local day in its timezone (default `Asia/Kolkata`); timestamps are
stored in UTC. Implementation: `app/services/metrics.py` (formulas), `app/services/colours.py` (thresholds),
`app/services/watchers.py` (alerts). The fixture-day test `tests/test_cp9_metrics.py` pins every number.

## Call metrics (per telecaller per day; ranges are sums of days)

| Metric | Formula |
|---|---|
| Calls made | Outgoing calls from the work SIM. Blocked calls never count. |
| Connected | Calls in either direction with `duration_seconds > 0`. |
| Connected outgoing | Outgoing calls with `duration_seconds > 0`. |
| Connect rate | connected outgoing ÷ calls made (0 when no calls). |
| Talk time | Sum of `duration_seconds` of connected calls. |
| Avg call seconds | talk time ÷ connected. |
| Short call | Connected call shorter than 10 s (counted separately, tagged `Short call` in reports). |
| Incoming (answered) | Incoming calls with duration > 0. |
| Missed | Incoming with duration 0 (Android `missed` or `rejected`; an `incoming` entry with 0 s is stored as `missed`). |
| Returned in | Minutes from a missed call to the next **outgoing** call by the **same telecaller** to the **same number** (set when that outgoing call is synced). |
| Missed returned ≤ 15 min | Missed calls with returned-in ≤ the green threshold (default 15). |
| Missed not returned | Missed calls with no return yet. At the end of the working day (calls after hours roll to the end of the next working day) they are tagged `Callback not returned` and raise a red alert. |
| Avg return minutes | Mean returned-in over returned missed calls. |
| Callback | Incoming call from a number this tenant called **outgoing and unanswered** within the last 7 days. A callback that is itself missed raises a red alert `callback not picked up` immediately. |
| Idle minutes | Inside working hours (until "now" for today): activity spans are `[call start, call start + max(duration, ring)]`; every gap longer than 15 min (`alert_thresholds.idle.gap_min`) counts **in full**; gaps ≤ 15 min don't count. 0 on leave, tenant holiday or weekly off. |
| Active minutes | Elapsed working minutes − idle minutes. |
| Speed to lead | First outgoing call time − lead `created_at`, averaged over leads **created during working hours**; attributed to the day the lead was created. Call-created leads (incoming/outgoing) are excluded from the watcher. |
| Recording capture rate | Connected calls ≥ 10 s whose recording was uploaded within 2 h of the call end ÷ connected calls ≥ 10 s. Calls ending less than 2 h ago are not yet counted. |
| Script score avg | Mean Diala AI `script_score` of the day's scored calls (exact across ranges: stored with `script_scored` count). |
| Follow-up on-time % | done_on_time ÷ follow-ups due in the period (cancelled excluded). |
| Conversion % | bookings ÷ leads created in the period. |
| Site visits booked / done | Visits created that day / visits checked in that day. |
| Bookings, booking value | Non-cancelled bookings with `booked_on` that day. |
| WhatsApp sent / replied | Always 0 in this build (WhatsApp not enabled). |

### Follow-up status
`due` until `due_at + grace` (default 30 min, `settings.followup_grace_min`), then `overdue` (cron, red alert).
Completed at or before `due_at + grace` → `done_on_time`, later → `done_late` with
`delay_minutes = minutes after due_at`.

## Threshold rules (defaults; per tenant in `settings.alert_thresholds`)

| Rule | green | yellow | red | Settings key |
|---|---|---|---|---|
| Missed call returned | ≤ 15 min | 15–60 min | > 60 min or never | `missed_return.green_max_min` / `yellow_max_min` |
| Customer callback | picked up | n/a | not picked up | – |
| Daily calls vs target | ≥ 100 % | 70–99 % | < 70 % | `daily_calls_vs_target.green_min_pct` / `yellow_min_pct` |
| Idle in working hours | < 30 min | 30–60 min | > 60 min | `idle.green_max_min` / `yellow_max_min` (+ `gap_min` 15) |
| Follow-up | done on time | due today | overdue | – |
| Recording capture | ≥ 95 % | 85–95 % | < 85 % | `recording_capture.green_min_pct` / `yellow_min_pct` |
| Speed to lead | ≤ 5 min | 5–30 min | > 30 min | `speed_to_lead.green_max_min` / `yellow_max_min` |
| Heartbeat silence | – | – | > 30 min in working hours | `heartbeat_silence_min` |

## Colour system (every status-bearing item has `colour` + `colour_reason`)

`green` done right · `yellow` needs attention · `red` missed/broken · `blue` new/scheduled ·
`purple` Diala AI hot-lead flag · `grey` closed/inactive.

Lead colour order: archived/Lost/Junk → grey; Booked → green; AI hot flag → purple; overdue follow-up → red;
New & never contacted → blue; follow-up due today → yellow; otherwise the status colour.

## Alerts raised (Diala's voice, de-duplicated by `dedupe_key`)

| Type | Severity | When |
|---|---|---|
| `missed_call_not_returned` | yellow → red | not returned after 15 / 60 min; red "never returned" at end of working day |
| `callback_not_picked` | red | customer called back and nobody picked up |
| `speed_to_lead` | yellow → red | new lead (working hours) not called in 5 / 30 min |
| `idle` | yellow / red | idle minutes today ≥ 30 / > 60 |
| `phone_offline` | red | no heartbeat for 30 min in working hours |
| `device_issue` | red / yellow | tamper or health flag in a heartbeat |
| `recording_missing` | red | connected call ≥ 10 s without recording 2 h after the call |
| `followup_overdue` | red | follow-up passed due + grace |
| `shared_customer` | yellow | another telecaller touched someone's lead |
| `ai_cap_reached` | yellow (one-time per user/month) | Diala AI fair-use minutes used up |

## Live vs rolled-up numbers
Ingest increments Redis "today" counters; `rollup_metrics_today` (every 15 min) and `rollup_finalise`
(00:30 local, yesterday) write `metrics_daily_user` / `metrics_hourly_tenant` / `attendance_days`.
Dashboards read roll-ups for past days and today's values computed live (cached 60 s, single-flight).
