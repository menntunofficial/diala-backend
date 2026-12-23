# Diala Android app: API handoff

For the agent building the telecaller app. Read `FRONTEND_AUTH_FLOWS.md` first (login, tokens, device
binding, consent, idempotency, error envelope). Base: `{API_BASE_URL}/api/v1`.

## Headers on every request
`Authorization: Bearer <access>`, `X-Device-Id`, `X-App-Version` (versionCode), `Idempotency-Key` on POSTs
that create things, `Content-Type: application/json`.

## Startup sequence
1. `GET /auth/app/version-check` (no auth): if `update_required`/`force_update` → block with update screen
   (`apk_url`, pre-signed for 15 min; ask again when expired).
2. Login (telecaller) → tokens. Handle `device_change_pending`.
3. `GET /app/consent` → if not accepted, show text, `POST /app/consent`.
4. `GET /app/config` → working hours, timezone, work SIM (number + subscription id), thresholds, language,
   recording folders/filename patterns for this phone model, `whatsapp_enabled` (**false: hide every WhatsApp
   screen**), heartbeat interval (900 s), sync batch max (500), AI poll settings, Diala intro text
   (show once on first launch), and the client's lists for forms: `projects` ({id, name, location}),
   `lead_statuses` ({name, colour, is_closed}), `result_tags`, `lost_reasons`.
5. Setup check: verify permissions (call log, phone state, storage/media, contacts optional), dialer
   auto-recording on, battery optimisation off, autostart, work SIM detected (send its
   `subscription_id` / slot), a test recording found → `POST /app/setup-check`. Tracking starts only when
   `passed: true`; show `failed_checks` with fix instructions.
6. Start the background service: heartbeat every 15 min, call-log observer, recording watcher.

## Call-log sync (only the work SIM)
- Read `CallLog.Calls` rows of the **work SIM** only (`PHONE_ACCOUNT_ID` = work subscription). The server also
  rejects other SIMs (`rejected[].reason = not_work_sim`) — never send personal-SIM calls.
- Map types: INCOMING → `incoming`, OUTGOING → `outgoing`, MISSED → `missed`, REJECTED → `rejected`,
  BLOCKED → `blocked`. `started_at` = call date (ISO-8601 with offset), `duration` seconds,
  `device_call_id` = stable id (`CallLog._ID` + date hash).
- `POST /app/calls/sync {calls: [...]}` with ≤ 500 entries, oldest first. **Idempotent**: re-sending a
  batch is safe and returns the same `call_id`s (`duplicate: true`). Keep a local cursor (last synced
  `_ID`/date) and advance it only after a 200.
- Response `calls[]` maps `device_call_id → call_id` and `recording_expected` (connected ≥ 3 s). Save
  `call_id`s: you need them for recordings and the after-call sheet. `lead_id` may be null in the response
  (leads are linked a moment later); fetch it via `GET /app/leads/{id}` timeline or the next My Day.
- `rejected[]` reasons: `not_work_sim`, `outside_working_hours` (tenant tracks working hours only),
  `invalid_number`, `future_timestamp`, `invalid_direction` → drop those locally.
- **Re-send changed rows.** Some dialers finish writing a call-log row after the call (duration, type). Re-send
  rows changed in the last 24 h with the same `device_call_id`; the server applies the new duration / direction
  / ring time (response `updated` = how many changed). A result tag the telecaller already chose is kept.
- Trigger: after every call ends (PhoneStateListener IDLE + 3 s delay) and on each heartbeat as a catch-up.

## Recordings
1. Watch the dialer recording folders from `/app/config` (`recording.paths`, `filename_patterns` regexes
   with optional named groups `number` and `ts`).
2. For each new file after a call: `POST /app/recordings/upload-url {call_id, file_name, content_type,
   size_bytes}` → `{url, method: PUT, headers, s3_key, expires_in: 900}`.
3. `PUT` the file bytes to `url` with exactly `headers` (no auth header). On 403/expired → request a new URL.
4. `POST /app/recordings/complete {call_id, s3_key, size_bytes, duration_seconds, file_name,
   file_timestamp}`. The **server decides the match**: same number (if the file name has one) and file time
   within ±90 s of the call's **start or end** (send the file's own timestamp: from the file name if it has one,
   else its last-modified time); if several calls fit, the closest duration wins. Response `call_id` may
   differ from what you claimed (`matched_by: timestamp_match`) — that's fine.
   `409 recording_unmatched` → `POST /app/recordings/unmatched` with what you know, keep the file for a day.
5. Upload over Wi-Fi or mobile data; retry with exponential backoff (1 min, 5, 15, 60). Report how many are
   waiting in the heartbeat (`recordings_pending`). Connected calls ≥ 10 s without a recording after 2 h raise a
   red alert for the manager.

## Heartbeat (every 15 min)
`POST /app/heartbeat` with permissions map, `recorder_enabled`, `battery_optimisation_off`, `autostart_ok`,
`storage_free_mb`, `recordings_pending`, `app_version`, `network`, `work_sim_present`, `device_time`, and
`deleted_call_log_ids` (work-SIM call-log `device_call_id`s the app had seen that are no longer in the phone's
call log; send each once). Deleted entries raise a red "calls deleted from call log" alert for the manager.
Response `tamper_flags` lists problems the server saw. Any heartbeat closes today's "phone offline" alert. Missing heartbeats in working hours for 30 min raise
"phone offline / app stopped". Use WorkManager + a foreground service; never stop heartbeating in working hours.
`GET /app/health-checklist` feeds the "Phone health" screen in Me.

## After-call sheet
Open when a work-SIM call ends. Pre-fill from Diala AI when available:
- `GET /app/calls/{call_id}/ai-suggestion`: **poll every 5 s for up to 2 min** while the sheet is open.
  `202` = still processing; `200 {available: true, suggestion}` = show summary, suggested result tag, status,
  temperature, next follow-up time, and `field_suggestions` (budget/BHK/location) as **tappable suggestions**
  (never auto-saved); `200 {available: false, reason}` = no AI for this call (show nothing).
  `402 plan_required` = tenant on Basic: don't poll.
- Optional live channel: `WS {base}/api/v1/app/ws?token=<access>&device_id=<id>` receives
  `{"type":"ai_suggestion","call_id":...,"suggestion":{...}}` (and pings). Use it when connected, keep polling
  as fallback.
- Submit: `POST /app/calls/{call_id}/outcome {result_tag, status, temperature, lost_reason, next_followup_at,
  followup_type, note, fields}`. Result tags for unanswered calls: `Not answered`, `Busy`, `Switched off`,
  `Wrong number`, `Callback requested`. `Lost` needs `lost_reason` (`Budget`, `Location`, `Already bought`,
  `Not interested`, `Not reachable`, `Fake lead`). Setting `next_followup_at` closes the lead's due follow-ups
  and creates the new one.

## Screens → endpoints
| Screen | Endpoints | Notes |
|---|---|---|
| My Day | `GET /app/my-day` | `progress` (calls vs target with colour + `nudge` text), ordered `todo` (overdue follow-ups, today's follow-ups, missed calls, callbacks to return, new leads), `banners` (alerts, returning customers, shared-customer notices, reassign warnings), `morning_plan` (Diala's 09:00 plan). Refresh on open and pull-to-refresh. |
| Leads | `GET /app/leads` (+ filters `status`, `temperature`, `project_id`, `source`, `last_contact_from/to`, `untouched_days`, `q`), `POST /app/leads`, `GET/PATCH /app/leads/{id}`, `POST /app/notes {lead_id or call_id, body, mentions}` | Detail = timeline (calls with summaries, follow-ups, visits, notes, owner changes). `best_time_to_call` when known. Each call item has `recording_url_endpoint`: for the telecaller's **own** calls it is `GET /app/calls/{id}/recording-url` (15-min pre-signed URL, audited; stream it, don't cache); for other telecallers' calls it is null. |
| Follow-ups / calendar | `GET /app/followups?view=day|week|month&on=`, `GET /app/calendar`, `POST /app/followups`, `POST /app/followups/{id}/reschedule`, `POST /app/followups/{id}/complete` | colour by status. |
| Site visits | `POST /app/site-visits`, `POST /app/site-visits/{id}/photo-upload-url` → PUT photo, `POST /app/site-visits/{id}/checkin {lat,lng,photo_s3_key}`, `POST /app/site-visits/{id}/outcome` | GPS only at check-in. |
| Bookings / My Closes | `POST /app/bookings`, `GET /app/me/closes?period=week|month` | commission computed by the tenant's slab. |
| Me | `GET /app/me/performance`, `GET /app/me/leaderboard` (`403 leaderboard_hidden` if disabled), `GET /app/me/today` (evening summary), `GET /app/tracking-info`, `GET /app/health-checklist` | |
| Attendance | `POST /app/attendance/check-in {lat,lng}`, `POST /app/attendance/check-out` | |
| Inbox | `GET /app/inbox`, `POST /app/inbox/read` | notes/@mentions, reassignments, shared customers, nudges, coaching cards, badges. **No push notifications**: show a badge count when the app is open. |

## Colours
Every item with a status carries `colour` (`green`, `yellow`, `red`, `blue`, `purple`, `grey`) and
`colour_reason` (show it as helper text). Purple = Diala AI hot lead.

## Retry rules
| Response | Action |
|---|---|
| network error, 502/503/504 | retry with backoff (2 s, 5 s, 15 s, 60 s, then on next heartbeat); same `Idempotency-Key` |
| 401 `token_expired` | refresh once, retry once |
| 409 `idempotency_in_progress` | retry after 2 s |
| 429 | wait `Retry-After` seconds |
| 426 | stop syncing, show update screen |
| 403 `consent_required` / `setup_required` / `device_revoked` | route to that screen; stop background sync |
| 4xx other | do not retry; log `X-Request-Id` |

## Error codes you will see here
`consent_required`, `setup_required`, `work_sim_not_configured` (409: rerun setup / ask admin),
`batch_too_large` (413), `recording_unmatched` (409), `not_uploaded`, `invalid_key`, `unsupported_audio`,
`invalid_result_tag`, `lost_reason_required`, `invalid_lost_reason`, `plan_required` (402), `app_only`,
`device_mismatch`, `device_revoked`, `app_update_required` (426), `rate_limited` (429), `validation_error` (422).

<!-- ENDPOINTS:/api/v1/app -->

#### `GET /api/v1/app/config`
Config.

Response 200 example:
```json
{
  "working_hours": {
    "mon": {
      "start": "09:30",
      "end": "18:30",
      "off": false
    }
  },
  "timezone": "Asia/Kolkata",
  "work_sim": {
    "number": "+919812300001"
  },
  "whatsapp_enabled": false,
  "recording": {
    "paths": [
      "MIUI/sound_recorder/call_rec"
    ]
  }
}
```

#### `GET /api/v1/app/consent`
Consent Text.

Response 200 example:
```json
{
  "version": "v1",
  "text": "Diala, your team's AI, tracks calls ...",
  "accepted": false
}
```

#### `POST /api/v1/app/consent`
Accept the employee-monitoring consent (required before tracking).

Body:

| field | type | required | notes |
|---|---|---|---|
| `text_version` | string | yes |  |

Request example:
```json
{
  "text_version": "v1"
}
```

Response 200 example:
```json
{
  "accepted": true,
  "version": "v1"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/tracking-info`
What is tracked (shown in Me).

Response 200 example:
```json
{
  "tracked": [
    "Calls on your work SIM only: number, time, duration, direction",
    "The dialer's recording of those calls"
  ],
  "not_tracked": [
    "Your personal SIM",
    "Messages, photos, other apps"
  ],
  "working_hours_only": false,
  "work_sim": "+919800000001",
  "consent_text": "Diala, your team's AI, tracks calls made and received on your registered work SIM only: number, time, duration and the dialer's call recording. Your personal...",
  "consent_version": "v1"
}
```

#### `POST /api/v1/app/setup-check`
Device setup checklist; tracking starts only when it passes.

Body:

| field | type | required | notes |
|---|---|---|---|
| `permissions` | object | yes |  |
| `recorder_enabled` | boolean | yes |  |
| `battery_optimisation_off` | boolean | yes |  |
| `autostart_ok` | boolean | null |  |  |
| `work_sim_detected` | boolean | yes |  |
| `work_sim_subscription_id` | string | null |  |  |
| `work_sim_slot` | integer | null |  |  |
| `test_recording_found` | boolean | null |  |  |
| `recording_path` | string | null |  |  |

Request example:
```json
{
  "permissions": {
    "call_log": true,
    "phone_state": true,
    "storage": true,
    "contacts": true
  },
  "recorder_enabled": true,
  "battery_optimisation_off": true,
  "autostart_ok": true,
  "work_sim_detected": true,
  "test_recording_found": true
}
```

Response 200 example:
```json
{
  "passed": false,
  "failed_checks": [
    "recorder_enabled"
  ]
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/heartbeat`
Every 15 minutes: permissions, recorder, battery, storage, pending uploads, version.

Body:

| field | type | required | notes |
|---|---|---|---|
| `permissions` | object | null |  |  |
| `recorder_enabled` | boolean | null |  |  |
| `battery_optimisation_off` | boolean | null |  |  |
| `autostart_ok` | boolean | null |  |  |
| `storage_free_mb` | integer | null |  |  |
| `recordings_pending` | integer | null |  |  |
| `app_version` | integer | null |  |  |
| `network` | wifi / mobile / none / unknown | null |  |  |
| `work_sim_present` | boolean | null |  |  |
| `device_time` | string (date-time) | null |  |  |
| `battery_pct` | integer | null |  |  |
| `deleted_call_log_ids` | array[string] | null |  |  |

Request example:
```json
{
  "app_version": 120
}
```

Response 200 example:
```json
{
  "server_time": "2026-12-17T05:30:01Z",
  "next_heartbeat_seconds": 900,
  "tamper_flags": [],
  "setup_passed": true
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/health-checklist`
Phone health checklist for the Me screen.

Response 200 example:
```json
{
  "colour": "red",
  "colour_reason": "no heartbeat in the last 30 minutes",
  "items": [
    {
      "item": "Call log permission",
      "ok": true
    },
    {
      "item": "Phone permission",
      "ok": true
    }
  ],
  "tamper_flags": [],
  "capture_rate_7d": null
}
```

#### `POST /api/v1/app/calls/sync`
Idempotent batch upsert of call-log entries (work SIM only).

Body:

| field | type | required | notes |
|---|---|---|---|
| `calls` | array[CallLogEntry] | yes |  |

Request example:
```json
{
  "calls": [
    {
      "device_call_id": "cl-1",
      "number": "9876500111",
      "direction": "outgoing",
      "subscription_id": "2",
      "sim_slot": 1,
      "started_at": "2026-12-17T03:15:46.896830+00:00",
      "duration": 90,
      "ring_seconds": 5
    }
  ]
}
```

Response 200 example:
```json
{
  "accepted": 2,
  "duplicates": 0,
  "rejected": [
    {
      "device_call_id": "cl-9",
      "reason": "not_work_sim"
    }
  ],
  "calls": [
    {
      "device_call_id": "cl-88231",
      "call_id": "c0a8...",
      "lead_id": "5d1f...",
      "recording_expected": true,
      "duplicate": false
    }
  ],
  "server_time": "2026-12-17T05:30:01Z"
}
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/recordings/upload-url`
Pre-signed S3 PUT URL for a call's recording.

Body:

| field | type | required | notes |
|---|---|---|---|
| `call_id` | string (uuid) | yes |  |
| `file_name` | string | yes |  |
| `content_type` | string |  |  |
| `size_bytes` | integer | yes |  |

Request example:
```json
{
  "call_id": "ef3db3be-3695-498f-9563-23c2dae5c955",
  "file_name": "a.m4a",
  "content_type": "audio/mp4",
  "size_bytes": 3
}
```

Response 200 example:
```json
{
  "url": "https://diala-recordings.s3...",
  "method": "PUT",
  "headers": {
    "Content-Type": "audio/mp4"
  },
  "s3_key": "t/.../rec/2026/12/17/.../c0a8.m4a",
  "expires_in": 900
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/recordings/complete`
Confirm an upload; the server checks the match (number, +-90 s, closest duration).

Body:

| field | type | required | notes |
|---|---|---|---|
| `call_id` | string (uuid) | null |  |  |
| `s3_key` | string | yes |  |
| `size_bytes` | integer | yes |  |
| `duration_seconds` | integer | null |  |  |
| `file_name` | string | yes |  |
| `file_timestamp` | string (date-time) | yes |  |

Request example:
```json
{
  "call_id": "ef3db3be-3695-498f-9563-23c2dae5c955",
  "s3_key": "t/2a7226c6-a1d1-4f6a-ba14-7ba513c53adb/rec/2026/12/17/c3f8e80a-b131-42eb-af56-2b6813e395b4/ef3db3be-3695-498f-9563-23c2dae5c955-7e1fcb94.m4a",
  "size_bytes": 3,
  "duration_seconds": 30,
  "file_name": "a.m4a",
  "file_timestamp": "2026-12-17T03:55:50.774213+00:00"
}
```

Response 200 example:
```json
{
  "call_id": "c0a8...",
  "matched": true,
  "matched_by": "call_id",
  "ai_status": "queued"
}
```

Documented error statuses: `422`, `409` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/recordings/unmatched`
Report a recording file the app could not match.

Body:

| field | type | required | notes |
|---|---|---|---|
| `file_name` | string | yes |  |
| `file_timestamp` | string (date-time) | null |  |  |
| `size_bytes` | integer | null |  |  |
| `duration_seconds` | integer | null |  |  |
| `path` | string | null |  |  |
| `reason` | string | null |  |  |
| `candidates` | array[object] |  |  |

Request example:
```json
{
  "file_name": "rec_unknown.m4a",
  "file_timestamp": "2026-12-17T04:15:46.890616+00:00",
  "reason": "no call"
}
```

Response 201 example:
```json
{
  "id": "637ce9d7-3a8f-48e3-b8a9-5058940e583e",
  "recorded": true
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/my-day`
Progress vs targets, ordered to-do and banners.

Response 200 example:
```json
{
  "progress": {
    "calls_made": 38,
    "calls_target": 100,
    "colour": "red",
    "nudge": "You're 62 calls behind target, 4 hours left"
  },
  "todo": [
    {
      "kind": "overdue_followup",
      "lead": {
        "name": "Rahul"
      }
    },
    {
      "kind": "missed_call",
      "waiting_minutes": 22
    }
  ],
  "banners": [
    {
      "type": "alert",
      "message": "Diala noticed ..."
    }
  ]
}
```

#### `GET /api/v1/app/me/performance`
My performance this week / month with daily series.

| param | in | type | required | notes |
|---|---|---|---|---|
| `period` | query | string |  |  |

Response 200 example:
```json
{
  "period": "week",
  "from": "2026-12-14",
  "to": "2026-12-17",
  "metrics": {
    "calls_made": 1,
    "connected": 1,
    "connected_outgoing": 1,
    "talk_seconds": 90,
    "short_calls": 0,
    "incoming": 0,
    "missed": 0,
    "rejected": 0,
    "missed_returned_15m": 0,
    "missed_not_returned": 0,
    "callbacks": 0,
    "callbacks_missed": 0,
    "followups_due": 1,
    "followups_done_on_time": 0,
    "followups_done_late": 0,
    "followups_overdue": 0,
    "site_visits_booked": 1,
    "site_visits_done": 0,
    "bookings": 1,
    "leads_created": 1,
    "idle_minutes": 16,
    "active_minutes": 0,
    "recording_eligible": 0,
    "recording_captured": 0,
    "wa_sent": 0,
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/me/leaderboard`
Leaderboard (if the tenant shows it to telecallers).

| param | in | type | required | notes |
|---|---|---|---|---|
| `metric` | query | string |  |  |
| `period` | query | string |  |  |

Response 200 example:
```json
{
  "metric": "calls_made",
  "period": "today",
  "rows": [
    {
      "user_id": "2c6d514d-7a8a-44d5-85c6-c09e4ac5477e",
      "name": "Ravi",
      "value": 1,
      "rank": 1
    },
    {
      "user_id": "3366cee0-ff55-4f4c-929b-aea208bde469",
      "name": "Sita",
      "value": 0,
      "rank": 2
    }
  ],
  "me": {
    "user_id": "2c6d514d-7a8a-44d5-85c6-c09e4ac5477e",
    "name": "Ravi",
    "value": 1,
    "rank": 1
  }
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/me/today`
Evening summary (Me -> Today).

Response 200 example:
```json
{
  "type": "evening_summary",
  "title": "Your day",
  "date": "2026-12-17",
  "recipient": "Ravi",
  "voice": "Well done today, Ravi. You made 1 calls and talked for 2m, rank #1 in the team.",
  "intro": null,
  "sections": [
    {
      "title": "Today",
      "kind": "stats",
      "items": {
        "Calls": 1,
        "Connected": 1,
        "Talk time": "2m",
        "Follow-ups done / due": "0 / 0",
        "Site visits": 0,
        "Closes": 0,
        "Rank": 1
      }
    },
    {
      "title": "Pending for tomorrow",
      "kind": "stats",
      "items": {
        "Follow-ups": 0
      }
    }
  ],
  "link": "app://me/today",
  ...
```

#### `GET /api/v1/app/inbox`
In-app inbox: notes, mentions, reassignments, shared customers, nudges.

| param | in | type | required | notes |
|---|---|---|---|---|
| `unread` | query | boolean |  |  |
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |

Response 200 example:
```json
{
  "items": [
    {
      "id": "c0f7f1f6-d514-4640-bbdc-60769e5aa8fb",
      "type": "note_mention",
      "title": "Asha Owner wrote a note on +919876500002",
      "payload": {
        "body": "@Ravi please call back",
        "call_id": "703c689d-c055-4113-bf90-2350eb237ce1",
        "lead_id": "5eef261c-bc77-4613-9bfd-e5d2c4134005",
        "note_id": "7cea97df-5360-4aaa-ba38-b8dd8e3aeb3b"
      },
      "created_at": "2026-12-17T04:16:04.585538+00:00",
      "read_at": null
    }
  ],
  "page": 1,
  "size": 50,
  "total": 1,
  "has_more": false,
  "sort": "-created_at",
  "unread": 1
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/inbox/read`
App Inbox Read.

Response 200 example:
```json
{
  "marked": 0
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/leads`
My leads with filters.

| param | in | type | required | notes |
|---|---|---|---|---|
| `status` | query | string | null |  |  |
| `temperature` | query | string | null |  |  |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |
| `last_contact_from` | query | string (date) | null |  |  |
| `last_contact_to` | query | string (date) | null |  |  |
| `untouched_days` | query | integer | null |  |  |
| `q` | query | string | null |  |  |
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |

Response 200 example:
```json
{
  "items": [],
  "page": 1,
  "size": 50,
  "total": 0,
  "has_more": false,
  "sort": "next_followup_at"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/leads`
Create a lead (owned by me; existing numbers merge).

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | null |  |  |
| `phone` | string | yes |  |
| `alt_phone` | string | null |  |  |
| `email` | string | null |  |  |
| `source` | string | null |  |  |
| `campaign` | string | null |  |  |
| `project_id` | string (uuid) | null |  |  |
| `budget_min` | number | string | null |  |  |
| `budget_max` | number | string | null |  |  |
| `bhk` | string | null |  |  |
| `purpose` | string | null |  |  |
| `location_pref` | string | null |  |  |
| `temperature` | hot / warm / cold | null |  |  |
| `custom` | object | null |  |  |
| `owner_id` | string (uuid) | null |  | Assign to this user; default by round robin |
| `assignment_rule` | AssignmentRule | null |  |  |

Request example:
```json
{
  "name": "Cust",
  "phone": "9876500001"
}
```

Response 201 example:
```json
{
  "id": "910125e9-b4bc-4af5-805f-8a1383fdc642",
  "name": "Cust",
  "phone": "+919876500001",
  "alt_phone": null,
  "email": null,
  "source": null,
  "campaign": null,
  "project_id": null,
  "owner_id": "b270cc3c-f535-4059-83d4-b9e7d680b51a",
  "owner": null,
  "status": "New",
  "temperature": null,
  "lost_reason": null,
  "is_shared": false,
  "archived": false,
  "hot_flag": false,
  "created_via": "manual",
  "first_contact_at": null,
  "last_contact_at": null,
  "next_followup_at": null,
  "created_at": "2026-12-17T04:30:00+00:00",
  "colour": "blue",
  "colour_reason": "New lead, not contacted yet",
  "budget_min": null,
  "budget_max": null,
  "bhk": null,
  "purpose": null,
  "location_pref": null,
  "custom": {},
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/leads/{lead_id}`
Lead detail with timeline.

| param | in | type | required | notes |
|---|---|---|---|---|
| `lead_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "lead": {
    "id": "f255e15c-2158-4a6b-98ee-a2c37620c2f9",
    "name": "Cust",
    "phone": "+919876500001",
    "alt_phone": null,
    "email": null,
    "source": null,
    "campaign": null,
    "project_id": null,
    "owner_id": "5ce7e3d6-daf2-42c1-ad7c-686d4984aefe",
    "owner": "Ravi",
    "status": "Site visit done",
    "temperature": null,
    "lost_reason": null,
    "is_shared": false,
    "archived": false,
    "hot_flag": false,
    "created_via": "manual",
    "first_contact_at": null,
    "last_contact_at": null,
    "next_followup_at": null,
    "created_at": "2026-12-17T04:16:50.483609+00:00",
    "colour": "blue",
    "colour_reason": "Status: Site visit done",
    "budget_min": null,
    "budget_max": null,
    "bhk": null,
    "purpose": null,
    "location_pref": null,
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `PATCH /api/v1/app/leads/{lead_id}`
Update status / temperature / fields (lost reason validated).

| param | in | type | required | notes |
|---|---|---|---|---|
| `lead_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | null |  |  |
| `alt_phone` | string | null |  |  |
| `email` | string | null |  |  |
| `source` | string | null |  |  |
| `campaign` | string | null |  |  |
| `project_id` | string (uuid) | null |  |  |
| `budget_min` | number | string | null |  |  |
| `budget_max` | number | string | null |  |  |
| `bhk` | string | null |  |  |
| `purpose` | string | null |  |  |
| `location_pref` | string | null |  |  |
| `status` | string | null |  |  |
| `temperature` | hot / warm / cold | null |  |  |
| `lost_reason` | string | null |  |  |
| `custom` | object | null |  |  |
| `opted_out` | boolean | null |  |  |

Request example:
```json
{
  "temperature": "warm",
  "bhk": "3"
}
```

Response 200 example:
```json
{
  "id": "011862ad-62f1-44a5-a75e-7d570cbc5340",
  "name": null,
  "phone": "+919876500111",
  "alt_phone": null,
  "email": null,
  "source": "Outgoing call",
  "campaign": null,
  "project_id": null,
  "owner_id": "2c6d514d-7a8a-44d5-85c6-c09e4ac5477e",
  "owner": null,
  "status": "Contacted",
  "temperature": "warm",
  "lost_reason": null,
  "is_shared": false,
  "archived": false,
  "hot_flag": false,
  "created_via": "outgoing_call",
  "first_contact_at": "2026-12-17T03:15:46.896830+00:00",
  "last_contact_at": "2026-12-17T03:15:46.896830+00:00",
  "next_followup_at": null,
  "created_at": "2026-12-17T03:15:46.896830+00:00",
  "colour": "blue",
  "colour_reason": "Status: Contacted",
  "budget_min": null,
  "budget_max": null,
  "bhk": "3",
  "purpose": null,
  "location_pref": null,
  "custom": {},
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/notes`
Add a note to one of my leads or calls (optional @mentions).

Body:

| field | type | required | notes |
|---|---|---|---|
| `lead_id` | string (uuid) | null |  |  |
| `call_id` | string (uuid) | null |  |  |
| `body` | string | yes |  |
| `mentions` | array[string (uuid)] |  | User ids @mentioned |

Request example:
```json
{
  "body": "@Ravi customer wants a weekend site visit",
  "lead_id": "5d1f...",
  "mentions": [
    "6f1c..."
  ]
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/calls/{call_id}/recording-url`
Pre-signed GET URL for one of my own call recordings (15 min, read-only, audited).

| param | in | type | required | notes |
|---|---|---|---|---|
| `call_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "url": "https://...presigned...",
  "expires_in": 900
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/calls/{call_id}/outcome`
After-call sheet: result tag, status, temperature, next follow-up, note.

| param | in | type | required | notes |
|---|---|---|---|---|
| `call_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `result_tag` | string | null |  |  |
| `status` | string | null |  |  |
| `temperature` | hot / warm / cold | null |  |  |
| `lost_reason` | string | null |  |  |
| `next_followup_at` | string (date-time) | null |  |  |
| `followup_type` | call / whatsapp / site_visit |  |  |
| `note` | string | null |  |  |
| `fields` | object | null |  | Accepted AI suggestions, e.g. budget/bhk/location |

Request example:
```json
{
  "status": "Interested",
  "fields": {
    "bhk": "2"
  }
}
```

Response 200 example:
```json
{
  "call_id": "c0a8...",
  "result_tag": "Connected",
  "lead": {
    "status": "Interested",
    "temperature": "hot"
  },
  "followup": {
    "due_at": "2026-12-18T06:30:00Z"
  },
  "ai_status": "processing"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/calls/{call_id}/ai-suggestion`
Diala AI pre-fill for the after-call sheet (poll every 5 s, up to 2 min).

| param | in | type | required | notes |
|---|---|---|---|---|
| `call_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "available": true,
  "suggestion": {
    "summary": "Customer wants 2BHK in Wakad under 75L; site visit Saturday.",
    "suggested_result_tag": "Connected",
    "status": "Site visit scheduled",
    "temperature": "hot",
    "next_followup_at": "2026-12-20T05:30:00Z",
    "field_suggestions": {
      "budget_max": 7500000,
      "bhk": "2",
      "location_pref": "Wakad"
    }
  }
}
```

Response 202 example:
```json
{
  "available": false,
  "status": "processing",
  "retry_after_seconds": 5
}
```

Documented error statuses: `422`, `402` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/followups`
My follow-ups (day / week / month).

| param | in | type | required | notes |
|---|---|---|---|---|
| `view` | query | string |  |  |
| `on` | query | string (date) | null |  |  |
| `status` | query | FollowupStatus | null |  |  |

Response 200 example:
```json
{
  "view": "day",
  "from": "2026-12-17",
  "to": "2026-12-17",
  "items": [
    {
      "id": "6a805995-72f1-47dd-a3e8-73c2b490907e",
      "lead_id": "910125e9-b4bc-4af5-805f-8a1383fdc642",
      "lead_name": "Cust",
      "lead_phone": "+919876500001",
      "user_id": "b270cc3c-f535-4059-83d4-b9e7d680b51a",
      "user": null,
      "type": "call",
      "due_at": "2026-12-17T09:30:00+00:00",
      "status": "due",
      "done_at": null,
      "delay_minutes": null,
      "note": null,
      "colour": "yellow",
      "colour_reason": "Due today"
    }
  ]
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/followups`
Create Followup.

Body:

| field | type | required | notes |
|---|---|---|---|
| `lead_id` | string (uuid) | yes |  |
| `type` | call / whatsapp / site_visit |  |  |
| `due_at` | string (date-time) | yes |  |
| `note` | string | null |  |  |

Request example:
```json
{
  "lead_id": "910125e9-b4bc-4af5-805f-8a1383fdc642",
  "due_at": "2026-12-17T15:00:00+05:30"
}
```

Response 201 example:
```json
{
  "id": "6a805995-72f1-47dd-a3e8-73c2b490907e",
  "lead_id": "910125e9-b4bc-4af5-805f-8a1383fdc642",
  "lead_name": "Cust",
  "lead_phone": "+919876500001",
  "user_id": "b270cc3c-f535-4059-83d4-b9e7d680b51a",
  "user": null,
  "type": "call",
  "due_at": "2026-12-17T15:00:00+05:30",
  "status": "due",
  "done_at": null,
  "delay_minutes": null,
  "note": null,
  "colour": "yellow",
  "colour_reason": "Due today"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/calendar`
Calendar: follow-ups and site visits, coloured by status.

| param | in | type | required | notes |
|---|---|---|---|---|
| `view` | query | string |  |  |
| `on` | query | string (date) | null |  |  |

Response 200 example:
```json
{
  "view": "week",
  "from": "2026-12-14",
  "to": "2026-12-20",
  "events": [
    {
      "kind": "followup",
      "id": "2bc86c8e-1467-41de-839b-cad0efc1f3b1",
      "lead_id": "628ffc55-e590-4dc4-a242-c1cde2024e25",
      "lead_name": "Cust",
      "lead_phone": "+919876500001",
      "user_id": "b4ae8059-4963-411f-9c88-46dcd30a3bb3",
      "user": null,
      "type": "call",
      "due_at": "2026-12-18T04:16:50.167572+00:00",
      "status": "due",
      "done_at": null,
      "delay_minutes": null,
      "note": null,
      "colour": "blue",
      "colour_reason": "Scheduled"
    }
  ]
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/followups/{followup_id}/reschedule`
Reschedule.

| param | in | type | required | notes |
|---|---|---|---|---|
| `followup_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `due_at` | string (date-time) | yes |  |
| `note` | string | null |  |  |

Request example:
```json
{
  "due_at": "2026-12-18T04:16:50.167572+00:00"
}
```

Response 200 example:
```json
{
  "id": "2bc86c8e-1467-41de-839b-cad0efc1f3b1",
  "lead_id": "628ffc55-e590-4dc4-a242-c1cde2024e25",
  "lead_name": null,
  "lead_phone": null,
  "user_id": "b4ae8059-4963-411f-9c88-46dcd30a3bb3",
  "user": null,
  "type": "call",
  "due_at": "2026-12-18T04:16:50.167572+00:00",
  "status": "due",
  "done_at": null,
  "delay_minutes": null,
  "note": null,
  "colour": "blue",
  "colour_reason": "Scheduled"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/followups/{followup_id}/complete`
Complete.

| param | in | type | required | notes |
|---|---|---|---|---|
| `followup_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "6a805995-72f1-47dd-a3e8-73c2b490907e",
  "lead_id": "910125e9-b4bc-4af5-805f-8a1383fdc642",
  "lead_name": null,
  "lead_phone": null,
  "user_id": "b270cc3c-f535-4059-83d4-b9e7d680b51a",
  "user": null,
  "type": "call",
  "due_at": "2026-12-17T09:30:00+00:00",
  "status": "done_late",
  "done_at": "2026-12-17T10:30:00+00:00",
  "delay_minutes": 60,
  "note": null,
  "colour": "yellow",
  "colour_reason": "Done 60 min late"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/site-visits`
Create Visit.

Body:

| field | type | required | notes |
|---|---|---|---|
| `lead_id` | string (uuid) | yes |  |
| `project_id` | string (uuid) | null |  |  |
| `scheduled_at` | string (date-time) | yes |  |

Request example:
```json
{
  "lead_id": "011862ad-62f1-44a5-a75e-7d570cbc5340",
  "scheduled_at": "2026-12-17T06:15:46.960660+00:00"
}
```

Response 201 example:
```json
{
  "id": "a4ea9842-cf2b-47fd-84ce-a7be8dcaaac1",
  "lead_id": "011862ad-62f1-44a5-a75e-7d570cbc5340",
  "lead_name": null,
  "user_id": "2c6d514d-7a8a-44d5-85c6-c09e4ac5477e",
  "project_id": null,
  "scheduled_at": "2026-12-17T06:15:46.960660+00:00",
  "checkin_at": null,
  "checkin_lat": null,
  "checkin_lng": null,
  "has_photo": false,
  "outcome": null,
  "outcome_note": null,
  "colour": "blue",
  "colour_reason": "Scheduled"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/site-visits/{visit_id}/photo-upload-url`
Pre-signed PUT URL for the check-in photo.

| param | in | type | required | notes |
|---|---|---|---|---|
| `visit_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "url": "http://loc...",
  "method": "PUT",
  "headers": {
    "Content-Type": "image/jpeg"
  },
  "s3_key": "t/07c0f534-e25e-4345-909e-8f454278c190/visits/b11fcf8f-8e50-4336-ae71-3955c6e3fb6b/028fde0f.jpg",
  "expires_in": 900
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/site-visits/{visit_id}/checkin`
Check in at the site (GPS + optional photo).

| param | in | type | required | notes |
|---|---|---|---|---|
| `visit_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `lat` | number | string | yes |  |
| `lng` | number | string | yes |  |
| `photo_s3_key` | string | null |  |  |

Request example:
```json
{
  "lat": 18.5913,
  "lng": 73.7389,
  "photo_s3_key": "t/07c0f534-e25e-4345-909e-8f454278c190/visits/b11fcf8f-8e50-4336-ae71-3955c6e3fb6b/028fde0f.jpg"
}
```

Response 200 example:
```json
{
  "id": "b11fcf8f-8e50-4336-ae71-3955c6e3fb6b",
  "lead_id": "f255e15c-2158-4a6b-98ee-a2c37620c2f9",
  "lead_name": null,
  "user_id": "5ce7e3d6-daf2-42c1-ad7c-686d4984aefe",
  "project_id": null,
  "scheduled_at": "2026-12-17T05:16:50.493844+00:00",
  "checkin_at": "2026-12-17T04:16:50.526242+00:00",
  "checkin_lat": 18.5913,
  "checkin_lng": 73.7389,
  "has_photo": true,
  "outcome": null,
  "outcome_note": null,
  "colour": "green",
  "colour_reason": "Visit done"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/site-visits/{visit_id}/outcome`
Visit Outcome.

| param | in | type | required | notes |
|---|---|---|---|---|
| `visit_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `outcome` | interested / not_interested / negotiation / booked / no_show / reschedule | yes |  |
| `note` | string | null |  |  |
| `next_followup_at` | string (date-time) | null |  |  |

Request example:
```json
{
  "outcome": "negotiation",
  "note": "Wants 2% discount",
  "next_followup_at": "2026-12-18T04:15:46.976589+00:00"
}
```

Response 200 example:
```json
{
  "id": "a4ea9842-cf2b-47fd-84ce-a7be8dcaaac1",
  "lead_id": "011862ad-62f1-44a5-a75e-7d570cbc5340",
  "lead_name": null,
  "user_id": "2c6d514d-7a8a-44d5-85c6-c09e4ac5477e",
  "project_id": null,
  "scheduled_at": "2026-12-17T06:15:46.960660+00:00",
  "checkin_at": null,
  "checkin_lat": null,
  "checkin_lng": null,
  "has_photo": false,
  "outcome": "negotiation",
  "outcome_note": "Wants 2% discount",
  "colour": "blue",
  "colour_reason": "Scheduled"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/bookings`
Record a booking (commission computed by the tenant's slab).

Body:

| field | type | required | notes |
|---|---|---|---|
| `lead_id` | string (uuid) | yes |  |
| `project_id` | string (uuid) | null |  |  |
| `unit` | string | null |  |  |
| `booking_value` | number | string | yes |  |
| `booked_on` | string | null |  | YYYY-MM-DD, default today |

Request example:
```json
{
  "lead_id": "011862ad-62f1-44a5-a75e-7d570cbc5340",
  "booking_value": 6500000
}
```

Response 201 example:
```json
{
  "id": "c22a941c-69a9-4226-930d-ec49a638cb27",
  "lead_id": "011862ad-62f1-44a5-a75e-7d570cbc5340",
  "user_id": "2c6d514d-7a8a-44d5-85c6-c09e4ac5477e",
  "user": null,
  "project_id": null,
  "unit": null,
  "booking_value": 6500000.0,
  "booked_on": "2026-12-17",
  "commission_amount": 0.0,
  "cancelled": false,
  "colour": "green",
  "colour_reason": "Booked"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/app/me/closes`
My Closes: bookings, value, commission, target vs achieved.

| param | in | type | required | notes |
|---|---|---|---|---|
| `period` | query | string |  |  |

Response 200 example:
```json
{
  "period": "month",
  "bookings": 3,
  "booking_value": 21500000.0,
  "commission": 24000.0,
  "target": {
    "bookings": 4,
    "achieved_pct": 75.0
  }
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/attendance/check-in`
Check In.

Body:

| field | type | required | notes |
|---|---|---|---|
| `lat` | number | string | null |  |  |
| `lng` | number | string | null |  |  |

Request example:
```json
{
  "lat": 1,
  "lng": 2
}
```

Response 200 example:
```json
{
  "date": "2026-12-17",
  "checkin_at": "2026-12-18T05:00:00+00:00",
  "checkout_at": null
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/app/attendance/check-out`
Check Out.

Response 200 example:
```json
{
  "date": "2026-12-17",
  "checkin_at": "2026-12-18T05:00:00+00:00",
  "checkout_at": "2026-12-18T05:00:00+00:00"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

<!-- /ENDPOINTS -->
