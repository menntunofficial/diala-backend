# Diala web dashboard (owners & managers): API handoff

For the agent building the client-admin / manager dashboard. Read `FRONTEND_AUTH_FLOWS.md` first.
Base `{API_BASE_URL}/api/v1`. Roles: `client_admin` sees the whole tenant; `manager` sees only their team
(the server filters; the UI should simply show what it gets). Telecallers get `403` on every `/org` route.

## Conventions
- **Global filters** (every dashboard and list): `range=today|yesterday|this_week|this_month|last_7_days|last_30_days`
  or `date_from`/`date_to` (YYYY-MM-DD, tenant timezone), `team_id`, `user_id` (telecaller), `project_id`,
  `source`. Echoed back in `filters` with the tenant `timezone`. Ranges are limited to one year.
- **Lists**: `page` (1-based), `size` (≤ 200), `sort` (`-field` for descending); response
  `{items, page, size, total, has_more, sort}`. Unknown sort → `400 invalid_sort` with `details.allowed`.
- **Colours**: tiles, cells, rows and alerts carry `colour` + `colour_reason`; show the reason on hover.
  `green` done right · `yellow` attention · `red` missed/broken · `blue` new/scheduled · `purple` Diala AI hot
  lead · `grey` closed. Thresholds: `docs/METRICS.md`.
- Dashboard home is cached for 20 s per tenant/scope/filters; poll it every 60 s at most.
- **No push**: the red-alert list, dashboard inbox and report inbox are read when the page loads.
- All recordings/exports/PDFs are **pre-signed URLs valid 15 minutes**; fetch the URL right before use.
- Brand: "Diala AI"; never show the model vendor.

## Screens
### 1. Home `GET /org/dashboard/home`
| Block | Fields | Chart |
|---|---|---|
| KPI tiles (10) | `tiles[]`: `key` (`calls_made`, `connected`, `connect_rate` %, `talk_time` seconds, `missed`, `returned_15m_pct`, `followups` {done,due}, `site_visits_booked`, `bookings`, `active_now`), `value`, `previous` (previous equal period), `change`, `change_pct`, `colour`, `colour_reason` | stat tiles with delta arrow |
| Red alerts | `red_alerts[]` newest first: `message` (Diala voice), `user`, `lead_id`, `call_id`, `created_at` | list; link to alerts page |
| Calls by hour | `calls_by_hour[24]`: `hour`, `today`, `avg_4w_same_weekday` | line (today) + dashed line (4-week avg) |
| Telecaller status now | `telecaller_status[]`: `name`, `status` (Active/On break/Idle/Offline/Device issue/On leave), `colour`, `last_call_at`, `calls_made`, `target`, `target_colour` | table with status dot + progress bar |
| Leaderboard today | `leaderboard.top[5]`, `bottom[5]`, `metric` (`?leaderboard_metric=`) | two ranked lists |

### 2. Telecallers `GET /org/dashboard/telecallers`
`tiles` (avg calls/day, avg talk time, avg connect rate, follow-up on-time %, speed to lead); `comparison[]`
(grouped bar: calls_made, connected, talk); `daily_trend[]` (`series[]` per telecaller: date, calls_made,
connected, talk_seconds → multi-line); `table[]` with every metric (`calls_made`, `connected`,
`connect_rate` (0–1), `talk_seconds`, `avg_call_seconds`, `short_calls`, `missed`, `missed_returned_15m`,
`avg_return_minutes`, follow-up counts, `followup_on_time_pct`, visits, `bookings`, `booking_value`,
`idle_minutes`, `recording_capture_rate` (0–1), `script_score_avg`, `speed_to_lead_avg_min`, `wa_*`=0) and
`colours{column: {colour, colour_reason}}` → colour each cell.

### 3. Calls `GET /org/dashboard/calls` + call log `GET /org/calls`
Tiles (total, outgoing, incoming answered, missed, rejected, short); `outcome_split[]` per day
(`counts` by result tag → stacked bar). Call log filters: `direction`, `result_tag`, `min_duration`,
`has_recording`, `hot_lead`, `lead_id` + global filters; sortable `started_at`, `duration_seconds`,
`script_score`. Row: time, telecaller, customer, direction, duration, result tag, lead status, summary,
sentiment, script score, `colour`. Play: call `recording_url_endpoint` (= `GET /org/calls/{id}/recording-url`)
**only when the user presses play** (every play is audited) and stream the returned URL in an `<audio>` tag.
Transcript: `GET /org/calls/{id}/transcript` on demand (audited; `404 no_transcript` until available);
"Re-check with Diala AI": `POST /org/calls/{id}/transcript` (202; Pro only). Client admin: delete recording
`DELETE /org/calls/{id}/recording` (confirm dialog; audited).

### 4. Leads `GET /org/dashboard/leads` + `GET /org/leads`
Tiles (new, contacted %, interested, site visits, bookings, conversion %, untouched 3+ days); `funnel[]`
(stage, count, drop_off, drop_off_pct → funnel chart); `sources[]` (leads + bookings → grouped bar);
`lost_reasons[]` (donut); `ageing[]` buckets 0-2/3-7/8-15/15+ days (bar). Table filters: `status`,
`temperature`, `owner_id`, `unassigned`, `archived`, `untouched_days`, `shared`, `q` + global filters.
Actions: create (`POST /org/leads`, an existing number is merged and `merged_into_existing: true` is
returned), edit (`PATCH`), bulk assign (`POST /org/leads/bulk-assign` user or round robin), archive
(`POST /org/leads/archive`), import (`POST /org/leads/import` multipart CSV/XLSX ≤ 10 MB → poll
`GET /org/leads/imports/{id}` every 2 s until `done`/`failed`; show `row_counts` and `errors`, offer
`errors_file.url`). Columns recognised: Name, Phone/Mobile, Alt phone, Email, Source, Campaign, Project,
Budget/Budget min/max, BHK, Purpose, Location, Owner email, Temperature, plus custom-field names.

### 5. Customer 360 `GET /org/customers/{lead_id}/timeline`
`lead` (all fields, `best_time_to_call`, `source_history`) + `items[]` newest first (`type`: call, followup,
site_visit, note, booking, owner_change, shared, shared_decision, status_change, merge, created, …). Unknown
types: render generically from `payload`. Global search `GET /org/search?q=` (name or phone, ≥ 2 chars)
returns leads with `recent_calls`.

### 6. Follow-ups `GET /org/dashboard/followups`
Tiles (due, on time, late, overdue, on-time %); `calendar[]` (follow-ups and site visits with `colour`) →
calendar view; `discipline[]` per telecaller (on_time, late, missed, pending → stacked bar).

### 7. Diala AI insights `GET /org/dashboard/ai-insights` (Pro; `402 plan_required` on Basic)
`listen_list[]` (5 calls with `why`: Hot lead lost / Negative sentiment / Longest call / Lowest script score /
Hot lead not followed up); `hot_leads[]` (purple); `top_objections[]` (bar); `coaching_cards[]` (what worked,
where customers dropped, objections with suggested handling, one thing to try); `script_score_trend[]` (line).

### 8. Wins `GET /org/dashboard/wins?metric=&period=today|week|month&team_vs_team=`
`bookings_by_month[]` (stacked bar by telecaller), `leaderboard.rows[]` (metrics: bookings, booking_value,
site_visits, connected, talk_time, followups_on_time, fastest_return, calls_made), `badges[]`,
`commission[]` (table). Bookings list/create/edit: `GET/POST /org/bookings`, `PATCH /org/bookings/{id}`
(cancel recomputes commission).

### 9. Attendance `GET /org/dashboard/attendance` (≤ 62 days)
`rows[]` per day per telecaller: check-in, first call, last call, check-out, `active_hours`, `idle_minutes`,
`leave_or_holiday`, colour → grid (days × people).

### 10. Shared customers `GET /org/dashboard/shared-customers?decision=pending`
Rows: customer, original owner, other telecaller(s), channel, first/latest touch, touches, decision.
Decide: `POST /org/shared-customers/{id}/decide {decision: keep|handover|co_own}`.

### 11. Alerts `GET /org/alerts` (`status`, `severity`, `type` + filters; `counts` red/yellow)
Acknowledge / resolve: `POST /org/alerts/{id}/acknowledge|resolve`.

### 12. Inbox & reports
Dashboard inbox `GET /org/inbox` (`unread` count; types: report, device_change_request, first_login,
settings_suggestion, support_access_request, note_mention, ai_cap_reached, recording_expiry, import_finished,
export_ready, listen_list, badge). Mark read `POST /org/inbox/read {ids?}`.
Reports `GET /org/reports` → open `GET /org/reports/{id}` (JSON sections: `stats` key/value, `table`
columns+rows, `list`) or embed `GET /org/reports/{id}/html`; PDF `GET /org/reports/{id}/pdf` (pre-signed).
`GET /org/reports/preview?report_type=&on=` for previews; preferences `GET/PUT /org/reports/preferences`
(channels `dashboard_inbox`, `pdf`). Report types: Morning Brief (manager 09:00 / owner 09:30), Evening
Report (manager 19:00 / owner 19:30, owner also PDF), Weekly Summary (owner, Monday 09:30). Each starts with
Diala's voice line (`voice`) and has `link` to the matching screen; first report shows `intro`.

### 13. Notes
`POST /org/notes {lead_id|call_id, body, mentions[]}` → appears on the lead timeline and in the mentioned
users' inboxes (telecallers see it in the app).

### 14. People & devices (client admin; managers read their team)
Users `GET/POST /org/users` (+`seats {paid, used}`), `GET/PATCH /org/users/{id}`, reset password
(`temporary_password` once), work SIM `PUT /org/users/{id}/work-sim`, deactivate
`POST /org/users/{id}/deactivate {reassign_to}` (leads + follow-ups move by background job). Teams
`GET/POST/PATCH /org/teams`. Devices `GET /org/devices?colour=red` (health colour + reasons); device change
requests `GET /org/device-requests`, approve/reject. Leave `POST/DELETE /org/users/{id}/leave`,
`GET /org/leaves`; holidays `GET/POST/DELETE /org/holidays`.

### 15. Settings (client admin edits; managers can only `POST /org/settings/suggestions`)
`GET/PATCH /org/settings` (timezone, summary language hi/hinglish/en, working hours per weekday, report times,
alert thresholds, leaderboard visibility, track-working-hours-only, auto-reassign {enabled, days, rule},
recording consent line, default targets). Lookups: projects, lead statuses, tags (`category`), custom fields,
targets (day/week/month × user/team), commission slabs (flat / percent / tiered), lead-capture keys (key shown
once, rotate, deactivate; the endpoint URL to give to portals is in the create response). System lookups
cannot be deleted (`409 system_item`); delete custom ones with `DELETE /org/settings/lookups/{kind}/{id}`.

### 16. Exports `POST /org/exports {type, format: xlsx|csv|pdf, + filters}`
Types: leads, calls, followups, telecallers, attendance, alerts, bookings, audit (client admin), shared_customers,
site_visits. Poll `GET /org/exports/{id}` until `done` → `download.url`. Audited.

### 17. Subscription, audit, support access, exit (client admin)
`GET /org/subscription` (plan, seats paid/used, period end; changes are requested from Menntun).
`GET /org/audit`. Support access requests `GET /org/support-access`, approve/reject
`POST /org/support-access/{id}/decide`, revoke `POST /org/support-access/{id}/revoke`.
Exit `POST /org/exit` → full export zip, deletion after 30 days (show a strong confirmation).

<!-- ENDPOINTS:/api/v1/org -->

#### `POST /api/v1/org/users`
Create a user; temporary password returned once; seat limit enforced.

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `email` | string (email) | yes |  |
| `phone` | string | null |  |  |
| `role` | client_admin / manager / telecaller | yes |  |
| `team_id` | string (uuid) | null |  |  |
| `manager_id` | string (uuid) | null |  |  |
| `work_sim_number` | string | null |  |  |
| `work_sim_subscription_id` | string | null |  |  |
| `language` | string | null |  |  |
| `commission_slab_id` | string (uuid) | null |  |  |

Request example:
```json
{
  "name": "X",
  "email": "x4@acme.in",
  "role": "telecaller"
}
```

Response 201 example:
```json
{
  "user": {
    "id": "...",
    "email": "ravi@acmerealty.in",
    "role": "telecaller"
  },
  "temporary_password": "Xk7#p2Lm9QaZr4",
  "temporary_password_expires_at": "2026-12-24T03:00:00+00:00",
  "note": "Shown once."
}
```

Documented error statuses: `422`, `409` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/users`
List Users.

| param | in | type | required | notes |
|---|---|---|---|---|
| `role` | query | Role | null |  |  |
| `team_id` | query | string (uuid) | null |  |  |
| `status` | query | UserStatus | null |  |  |
| `q` | query | string | null |  |  |
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |

Response 200 example:
```json
{
  "items": [
    {
      "id": "...",
      "name": "Ravi",
      "role": "telecaller",
      "status": "active"
    }
  ],
  "page": 1,
  "size": 50,
  "total": 1,
  "has_more": false,
  "seats": {
    "paid": 10,
    "used": 8
  }
}
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/users/{user_id}`
Get User.

| param | in | type | required | notes |
|---|---|---|---|---|
| `user_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "4abfd4f5-589a-4227-8c15-486e4d693321",
  "tenant_id": "4c5d4e92-e810-4def-8b74-6c3d995c5c78",
  "name": "New TC",
  "email": "newtc@acme.in",
  "phone": null,
  "role": "telecaller",
  "sub_role": null,
  "team_id": "e17097e1-b7df-4e8c-9720-cd3be7aed033",
  "manager_id": null,
  "status": "active",
  "must_change_password": true,
  "two_factor_enabled": false,
  "work_sim_number": null,
  "language": null,
  "last_login_at": null
}
```

Documented error statuses: `422`, `404` (envelope `{error:{code,message,details}}`).

#### `PATCH /api/v1/org/users/{user_id}`
Update role / team / manager (audited).

| param | in | type | required | notes |
|---|---|---|---|---|
| `user_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | null |  |  |
| `phone` | string | null |  |  |
| `role` | client_admin / manager / telecaller | null |  |  |
| `team_id` | string (uuid) | null |  |  |
| `manager_id` | string (uuid) | null |  |  |
| `language` | string | null |  |  |
| `commission_slab_id` | string (uuid) | null |  |  |

Request example:
```json
{
  "team_id": "aeb89aaa-fd98-4932-966d-7df1c9cfb42c"
}
```

Response 200 example:
```json
{
  "id": "521a9798-e69f-4d68-a80f-dd90641be4f5",
  "tenant_id": "9fb4c64f-c470-4319-a562-1920a648ac3b",
  "name": "Ravi",
  "email": "telecaller-521a9798@test.in",
  "phone": null,
  "role": "telecaller",
  "sub_role": null,
  "team_id": "aeb89aaa-fd98-4932-966d-7df1c9cfb42c",
  "manager_id": "235502a9-ae70-4e7c-b43f-c7dc5ad522fb",
  "status": "active",
  "must_change_password": false,
  "two_factor_enabled": false,
  "work_sim_number": "+919800000001",
  "language": null,
  "last_login_at": null
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/users/{user_id}/reset-password`
Reset a manager's or telecaller's password; temporary password returned once.

| param | in | type | required | notes |
|---|---|---|---|---|
| `user_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "user_id": "8f95e37c-bab1-4bf3-a29c-dd95ce9a753c",
  "email": "telecaller-8f95e37c@test.in",
  "temporary_password": "1XHeku%lUj...",
  "temporary_password_expires_at": "2026-12-24...",
  "note": "Shown once. Share it with the user directly; it cannot be retrieved again."
}
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `PUT /api/v1/org/users/{user_id}/work-sim`
Set the telecaller's work SIM (only this SIM is tracked).

| param | in | type | required | notes |
|---|---|---|---|---|
| `user_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `work_sim_number` | string | null |  |  |
| `work_sim_subscription_id` | string | null |  |  |

Request example:
```json
{
  "work_sim_number": "9812300002",
  "work_sim_subscription_id": "1"
}
```

Response 200 example:
```json
{
  "id": "2fbdc1ad-1c92-4b7c-93f0-983affa9110b",
  "tenant_id": "7c47869e-8500-4b8c-bd89-5a3dbb495b8b",
  "name": "Sita",
  "email": "telecaller-2fbdc1ad@test.in",
  "phone": null,
  "role": "telecaller",
  "sub_role": null,
  "team_id": "c673f4f2-6540-42b0-a332-a428baf4fe02",
  "manager_id": "14d2c7d6-77dc-491c-85aa-29023ac71028",
  "status": "active",
  "must_change_password": false,
  "two_factor_enabled": false,
  "work_sim_number": "+919812300002",
  "language": null,
  "last_login_at": null
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/users/{user_id}/deactivate`
Deactivate: revoke tokens, free seat, reassign leads.

| param | in | type | required | notes |
|---|---|---|---|---|
| `user_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `reassign_to` | string (uuid) | yes | Active user who receives the leads and follow-ups |

Request example:
```json
{
  "reassign_to": "c1f71f91-deb7-4ece-842b-554999aa7bff"
}
```

Response 200 example:
```json
{
  "user": {
    "id": "af235d88-f3fa-4cd7-998a-12aec6d891d2",
    "tenant_id": "05192a75-bab0-432f-9972-ef78a1bfbab8",
    "name": "T0",
    "email": "t0@seat.in",
    "phone": null,
    "role": "telecaller",
    "sub_role": null,
    "team_id": null,
    "manager_id": null,
    "status": "deactivated",
    "must_change_password": true,
    "two_factor_enabled": false,
    "work_sim_number": null,
    "language": null,
    "last_login_at": null
  },
  "reassign_job": "queued",
  "seat_freed": true
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/teams`
List Teams.

Response 200 example:
```json
[
  {
    "id": "26005ed4-ffb4-4b50-b5fa-4fbf05a1d47a",
    "name": "Team A",
    "manager_id": "b78a582d-aa15-4bea-8f48-ce3c583d6269"
  },
  {
    "id": "ff88cfab-53fb-4053-8a45-9d10c79d3dc6",
    "name": "Team B",
    "manager_id": "ee4cb835-748e-4bd6-8096-6e379cf7b6d3"
  }
]
```

#### `POST /api/v1/org/teams`
Create Team.

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `manager_id` | string (uuid) | null |  |  |

Request example:
```json
{
  "name": "Z"
}
```

Response 201 example:
```json
{
  "id": "a8f60667-1dbb-4fba-9711-23c646fd40b0",
  "name": "Z",
  "manager_id": null
}
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `PATCH /api/v1/org/teams/{team_id}`
Update Team.

| param | in | type | required | notes |
|---|---|---|---|---|
| `team_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `manager_id` | string (uuid) | null |  |  |

Request example:
```json
{
  "name": "Team Alpha",
  "manager_id": "14d2c7d6-77dc-491c-85aa-29023ac71028"
}
```

Response 200 example:
```json
{
  "id": "c673f4f2-6540-42b0-a332-a428baf4fe02",
  "name": "Team Alpha",
  "manager_id": "14d2c7d6-77dc-491c-85aa-29023ac71028"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/devices`
Phones of the team / tenant with health colour.

| param | in | type | required | notes |
|---|---|---|---|---|
| `colour` | query | string | null |  |  |

Response 200 example:
```json
{
  "items": [
    {
      "id": "9accf212-f2af-49da-b315-dc99377c9749",
      "tenant_id": "69ee2f87-7036-4e77-be04-8995a188d6a8",
      "tenant": "Acme Realty",
      "user_id": "55359590-abbb-4f69-8d76-f2aabad8af6a",
      "user": "Ravi",
      "device_id": "dev-1",
      "model": "Redmi Note 13",
      "manufacturer": "Xiaomi",
      "android_version": null,
      "app_version": 100,
      "permissions": {
        "storage": true,
        "call_log": false,
        "phone_state": true
      },
      "recorder_enabled": true,
      "battery_optimisation_off": true,
      "autostart_ok": true,
      "storage_free_mb": 2048,
      "last_heartbeat_at": "2026-12-17T04:16:48.413120+00:00",
      "last_sync_at": null,
      "recordings_pending": 1,
      "capture_rate_7d": null,
      "status": "active",
      "setup_passed_at": "2026-12-17T04:16:48.408296+00:00",
      "tamper_flags": [
        "call_log_permission_revoked",
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/device-requests`
Device Requests.

| param | in | type | required | notes |
|---|---|---|---|---|
| `status` | query | RequestStatus | null |  |  |

Response 200 example:
```json
[
  {
    "id": "178b1376-7d3d-4f37-9f65-da0e48559b48",
    "user_id": "c33425f6-01f2-4c68-8870-23b25c7e2d33",
    "user": "Kiran",
    "old_device_id": "p1",
    "new_device_id": "p2",
    "new_device": {
      "model": null,
      "app_version": 100,
      "manufacturer": null,
      "android_version": null
    },
    "status": "pending",
    "created_at": "2026-12-17T04:15:46.477963+00:00",
    "decided_at": null
  }
]
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/device-requests/{request_id}/approve`
Approve a new phone; the old one is revoked.

| param | in | type | required | notes |
|---|---|---|---|---|
| `request_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "1dbe7b59-9ab8-44c4-8d26-233fbd35ee83",
  "status": "approved"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/device-requests/{request_id}/reject`
Reject Device.

| param | in | type | required | notes |
|---|---|---|---|---|
| `request_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "178b1376-7d3d-4f37-9f65-da0e48559b48",
  "status": "rejected"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/users/{user_id}/leave`
Mark a leave day (reports are skipped).

| param | in | type | required | notes |
|---|---|---|---|---|
| `user_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `date` | string (date) | yes |  |
| `type` | string |  |  |
| `note` | string | null |  |  |

Request example:
```json
{
  "date": "2026-12-30"
}
```

Response 201 example:
```json
{
  "user_id": "a8c85e4f-c1d1-40af-a54e-473d0e547a7d",
  "date": "2026-12-30",
  "type": "leave"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `DELETE /api/v1/org/users/{user_id}/leave/{day}`
Remove Leave.

| param | in | type | required | notes |
|---|---|---|---|---|
| `user_id` | path | string (uuid) | yes |  |
| `day` | path | string (date) | yes |  |

Response 204: no body.

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/leaves`
List Leaves.

| param | in | type | required | notes |
|---|---|---|---|---|
| `date_from` | query | string (date) | null |  |  |
| `date_to` | query | string (date) | null |  |  |

Response 200 example:
```json
[
  {
    "user_id": "a8c85e4f-c1d1-40af-a54e-473d0e547a7d",
    "date": "2026-12-30",
    "type": "leave",
    "note": null
  }
]
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/holidays`
List Holidays.

| param | in | type | required | notes |
|---|---|---|---|---|
| `year` | query | integer | null |  |  |

Response 200 example:
```json
[
  {
    "id": "ca3cbd91-5dd7-4fa1-81d3-8ed55e337ef7",
    "date": "2027-01-26",
    "name": "Republic Day"
  }
]
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/holidays`
Add Holiday.

Body:

| field | type | required | notes |
|---|---|---|---|
| `date` | string (date) | yes |  |
| `name` | string |  |  |

Request example:
```json
{
  "date": "2027-01-26",
  "name": "Republic Day"
}
```

Response 201 example:
```json
{
  "date": "2027-01-26",
  "name": "Republic Day"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `DELETE /api/v1/org/holidays/{day}`
Remove Holiday.

| param | in | type | required | notes |
|---|---|---|---|---|
| `day` | path | string (date) | yes |  |

Response 204: no body.

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/support-access`
Menntun support access requests and grants.

Response 200 example:
```json
[]
```

#### `POST /api/v1/org/support-access/{grant_id}/decide`
Approve or reject a support access request.

| param | in | type | required | notes |
|---|---|---|---|---|
| `grant_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `decision` | approve / reject | yes |  |

Request example:
```json
{
  "decision": "approve"
}
```

Response 200 example:
```json
{
  "id": "ec157564-1f97-4b13-8419-361aa300baa3",
  "super_admin_id": "c55a078e-d252-4b74-b118-f5de11532830",
  "reason": "Missing recordings issue",
  "requested_hours": 2,
  "status": "approved",
  "starts_at": "2026-12-17T04:16:33.963624+00:00",
  "ends_at": "2026-12-17T06:16:33.963624+00:00",
  "revoked_at": null
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/support-access/{grant_id}/revoke`
Revoke Grant.

| param | in | type | required | notes |
|---|---|---|---|---|
| `grant_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "ec157564-1f97-4b13-8419-361aa300baa3",
  "super_admin_id": "c55a078e-d252-4b74-b118-f5de11532830",
  "reason": "Missing recordings issue",
  "requested_hours": 2,
  "status": "approved",
  "starts_at": "2026-12-17T04:16:33.963624+00:00",
  "ends_at": "2026-12-17T06:16:33.963624+00:00",
  "revoked_at": "2026-12-17T04:16:33.984581+00:00"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/settings`
Effective tenant settings (defaults merged).

Response 200 example:
```json
{
  "tenant": {
    "id": "428b2483-5157-447d-bdc7-cea5bccb88e9",
    "name": "Acme Realty",
    "timezone": "Asia/Kolkata",
    "summary_language": "hinglish",
    "working_hours": {
      "fri": {
        "end": "18:30",
        "off": false,
        "start": "09:30"
      },
      "mon": {
        "end": "18:30",
        "off": false,
        "start": "09:30"
      },
      "sat": {
        "end": "18:30",
        "off": false,
        "start": "09:30"
      },
      "sun": {
        "end": "18:30",
        "off": true,
        "start": "09:30"
      },
      "thu": {
        "end": "18:30",
        "off": false,
  ...
```

Documented error statuses: `403` (envelope `{error:{code,message,details}}`).

#### `PATCH /api/v1/org/settings`
Update settings (client admin).

Body:

| field | type | required | notes |
|---|---|---|---|
| `timezone` | string | null |  |  |
| `summary_language` | SummaryLanguage | null |  |  |
| `working_hours` | object | null |  |  |
| `report_times` | object | null |  |  |
| `report_channels` | object | null |  |  |
| `alert_thresholds` | object | null |  |  |
| `leaderboard_visible_to_telecallers` | boolean | null |  |  |
| `track_working_hours_only` | boolean | null |  |  |
| `auto_reassign` | object | null |  |  |
| `recording_consent_line` | string | null |  |  |
| `default_targets` | object | null |  |  |
| `leaderboard_metric` | string | null |  |  |

Request example:
```json
{
  "working_hours": {
    "mon": {
      "start": "10:00",
      "end": "19:00",
      "off": false
    }
  },
  "alert_thresholds": {
    "missed_return": {
      "green_max_min": 10
    }
  },
  "leaderboard_visible_to_telecallers": false,
  "summary_language": "hi"
}
```

Response 200 example:
```json
{
  "tenant": {
    "id": "79ecabc9-368e-4d2e-b74f-87515db88cae",
    "name": "Acme Realty",
    "timezone": "Asia/Kolkata",
    "summary_language": "hi",
    "working_hours": {
      "fri": {
        "end": "18:30",
        "off": false,
        "start": "09:30"
      },
      "mon": {
        "start": "10:00",
        "end": "19:00",
        "off": false
      },
      "sat": {
        "end": "18:30",
        "off": false,
        "start": "09:30"
      },
      "sun": {
        "end": "18:30",
        "off": true,
        "start": "09:30"
      },
      "thu": {
        "end": "18:30",
        "off": false,
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/settings/suggestions`
Manager suggests a settings change to the client admins.

Body:

| field | type | required | notes |
|---|---|---|---|
| `area` | string | yes |  |
| `suggestion` | string | yes |  |

Request example:
```json
{
  "area": "targets",
  "suggestion": "Raise daily calls to 120"
}
```

Response 201 example:
```json
{
  "sent_to": 1
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/settings/projects`
List Projects.

Response 200 example:
```json
[
  {
    "id": "870459fc-3876-4a33-95e5-431be98a0a6b",
    "name": "Green Acres",
    "location": null,
    "active": true
  }
]
```

#### `POST /api/v1/org/settings/projects`
Create Project.

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `location` | string | null |  |  |
| `active` | boolean |  |  |

Request example:
```json
{
  "name": "Green Acres"
}
```

Response 201 example:
```json
{
  "id": "870459fc-3876-4a33-95e5-431be98a0a6b",
  "name": "Green Acres",
  "location": null,
  "active": true
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `PUT /api/v1/org/settings/projects/{project_id}`
Update Project.

| param | in | type | required | notes |
|---|---|---|---|---|
| `project_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `location` | string | null |  |  |
| `active` | boolean |  |  |

Request example:
```json
{
  "name": "Green Acres Phase 2",
  "location": "Hinjewadi"
}
```

Response 200 example:
```json
{
  "id": "870459fc-3876-4a33-95e5-431be98a0a6b",
  "name": "Green Acres Phase 2",
  "location": "Hinjewadi",
  "active": true
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/settings/lead-statuses`
List Statuses.

Response 200 example:
```json
[
  {
    "id": "edb7570c-ad66-4c1f-a269-ca6a7ebb2bf8",
    "name": "New",
    "colour": "blue",
    "order": 0,
    "system": true,
    "is_closed": false
  },
  {
    "id": "c909a3ac-6eb5-4c5f-86f2-4cf1d84d8707",
    "name": "Contacted",
    "colour": "blue",
    "order": 1,
    "system": true,
    "is_closed": false
  }
]
```

#### `POST /api/v1/org/settings/lead-statuses`
Add Status.

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `colour` | green / yellow / red / blue / purple / grey |  |  |
| `order` | integer |  |  |
| `category` | string | null |  | Tags only |
| `is_closed` | boolean |  |  |

Request example:
```json
{
  "name": "On hold",
  "colour": "grey",
  "order": 20
}
```

Response 201 example:
```json
{
  "id": "ba59ae05-acbf-4602-902c-c08c5ba29151",
  "name": "On hold",
  "colour": "grey",
  "order": 20,
  "system": false,
  "is_closed": false
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/settings/tags`
List Tags.

| param | in | type | required | notes |
|---|---|---|---|---|
| `category` | query | string | null |  |  |

Response 200 example:
```json
[
  {
    "id": "9d85db52-5a5e-4584-af00-6eca6c5e5f04",
    "name": "Connected",
    "colour": "green",
    "order": 0,
    "system": true,
    "category": "call_result"
  },
  {
    "id": "4c0c97f9-34f0-4515-8f93-fbb83e50206e",
    "name": "Not answered",
    "colour": "yellow",
    "order": 1,
    "system": true,
    "category": "call_result"
  }
]
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/settings/tags`
Add a custom tag (system tags cannot be deleted).

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `colour` | green / yellow / red / blue / purple / grey |  |  |
| `order` | integer |  |  |
| `category` | string | null |  | Tags only |
| `is_closed` | boolean |  |  |

Request example:
```json
{
  "name": "VIP",
  "category": "custom",
  "colour": "purple"
}
```

Response 201 example:
```json
{
  "id": "f5ce406c-d333-4859-badc-858b0a9872bb",
  "name": "VIP",
  "colour": "purple",
  "order": 0,
  "system": false,
  "category": "custom"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `DELETE /api/v1/org/settings/lookups/{kind}/{item_id}`
Delete a custom status / tag / field (kind: tags, lead-statuses, custom-fields).

| param | in | type | required | notes |
|---|---|---|---|---|
| `kind` | path | string | yes |  |
| `item_id` | path | string (uuid) | yes |  |

Response 204: no body.

Documented error statuses: `422`, `409` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/settings/custom-fields`
List Fields.

Response 200 example:
```json
[
  {
    "id": "55d36dcc-59f1-46e7-996a-5d7708d65a47",
    "name": "facing",
    "label": "Facing",
    "field_type": "select",
    "options": [
      "East",
      "West"
    ],
    "order": 0,
    "system": false
  }
]
```

#### `POST /api/v1/org/settings/custom-fields`
Add Field.

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `label` | string | yes |  |
| `field_type` | text / number / date / select / bool |  |  |
| `options` | array[string] |  |  |
| `order` | integer |  |  |

Request example:
```json
{
  "name": "facing",
  "label": "Facing",
  "field_type": "select",
  "options": [
    "East",
    "West"
  ]
}
```

Response 201 example:
```json
{
  "id": "55d36dcc-59f1-46e7-996a-5d7708d65a47",
  "name": "facing",
  "label": "Facing",
  "field_type": "select",
  "options": [
    "East",
    "West"
  ],
  "order": 0
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/settings/targets`
List Targets.

Response 200 example:
```json
[
  {
    "id": "7dcc13c5-df1b-45a7-b3c7-98fb3d70bafb",
    "scope": "user",
    "scope_id": "310a5432-1766-4e19-aae7-e3a675353c98",
    "period": "month",
    "metric": "bookings",
    "value": 4.0,
    "effective_from": "2026-12-01"
  }
]
```

#### `POST /api/v1/org/settings/targets`
Set a day/week/month target for a user or team.

Body:

| field | type | required | notes |
|---|---|---|---|
| `scope` | TargetScope | yes |  |
| `scope_id` | string (uuid) | yes |  |
| `period` | Period | yes |  |
| `metric` | calls_made / connected / talk_seconds / followups_done_on_time / site_visits_done / site_visits_booked / bookings / booking_value | yes |  |
| `value` | number | string | yes |  |
| `effective_from` | string (date) | yes |  |

Request example:
```json
{
  "scope": "user",
  "scope_id": "310a5432-1766-4e19-aae7-e3a675353c98",
  "period": "month",
  "metric": "bookings",
  "value": 4,
  "effective_from": "2026-12-01"
}
```

Response 201 example:
```json
{
  "id": "7dcc13c5-df1b-45a7-b3c7-98fb3d70bafb",
  "scope": "user",
  "scope_id": "310a5432-1766-4e19-aae7-e3a675353c98",
  "period": "month",
  "metric": "bookings",
  "value": 4.0,
  "effective_from": "2026-12-01"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `DELETE /api/v1/org/settings/targets/{target_id}`
Delete Target.

| param | in | type | required | notes |
|---|---|---|---|---|
| `target_id` | path | string (uuid) | yes |  |

Response 204: no body.

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/settings/commission-slabs`
List Slabs.

Response 200 example:
```json
[
  {
    "id": "a5147d59-3e6b-430e-ab74-c608b4fe2b6f",
    "name": "Flat",
    "rules": {
      "type": "flat",
      "amount": 5000
    }
  }
]
```

#### `POST /api/v1/org/settings/commission-slabs`
Add Slab.

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `rules` | object | yes |  |

Request example:
```json
{
  "name": "Flat",
  "rules": {
    "type": "flat",
    "amount": 5000
  }
}
```

Response 201 example:
```json
{
  "id": "a5147d59-3e6b-430e-ab74-c608b4fe2b6f",
  "name": "Flat",
  "rules": {
    "type": "flat",
    "amount": 5000
  }
}
```

Documented error statuses: `422`, `400` (envelope `{error:{code,message,details}}`).

#### `PUT /api/v1/org/settings/commission-slabs/{slab_id}`
Update Slab.

| param | in | type | required | notes |
|---|---|---|---|---|
| `slab_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `rules` | object | yes |  |

Request example:
```json
{
  "name": "Flat 6k",
  "rules": {
    "type": "flat",
    "amount": 6000
  }
}
```

Response 200 example:
```json
{
  "id": "a5147d59-3e6b-430e-ab74-c608b4fe2b6f",
  "name": "Flat 6k",
  "rules": {
    "type": "flat",
    "amount": 6000
  }
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/settings/lead-capture-keys`
List Keys.

Response 200 example:
```json
[
  {
    "id": "47e3ac31-1d3f-4386-9bcb-05ec7a9e5a8e",
    "name": "99acres",
    "key_prefix": "dlc_2iAI_DEV",
    "source": "99acres",
    "default_project_id": null,
    "assignment_rule": "round_robin",
    "assign_user_id": null,
    "active": true,
    "last_used_at": null
  }
]
```

#### `POST /api/v1/org/settings/lead-capture-keys`
Create a lead-capture API key (shown once).

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `source` | string | null |  |  |
| `default_project_id` | string (uuid) | null |  |  |
| `assignment_rule` | AssignmentRule |  |  |
| `assign_user_id` | string (uuid) | null |  |  |

Request example:
```json
{
  "name": "99acres",
  "source": "99acres"
}
```

Response 201 example:
```json
{
  "id": "47e3ac31-1d3f-4386-9bcb-05ec7a9e5a8e",
  "name": "99acres",
  "key_prefix": "dlc_2iAI_DEV",
  "source": "99acres",
  "default_project_id": null,
  "assignment_rule": "round_robin",
  "assign_user_id": null,
  "active": true,
  "last_used_at": null,
  "api_key": "dlc_2iAI_D...",
  "endpoint": "http://localhost:8000/api/v1/webhooks/leads/dlc_2iAI_DEVhOs4ckANAdx_ug6-EFLzti5e_-d6H7nH",
  "note": "Shown once. Store it in your website / portal integration."
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/settings/lead-capture-keys/{key_id}/rotate`
Rotate a key (old key stops working).

| param | in | type | required | notes |
|---|---|---|---|---|
| `key_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "d0e11f89-ba1f-454b-8b00-6d5a39a59b1d",
  "name": "Website",
  "key_prefix": "dlc_vjUbYWN9",
  "source": "Website",
  "default_project_id": null,
  "assignment_rule": "fixed_user",
  "assign_user_id": "053c5033-5f9a-4c9f-b5fa-23bf5e1346aa",
  "active": true,
  "last_used_at": "2026-12-17T04:16:45.654934+00:00",
  "api_key": "dlc_vjUbYW...",
  "endpoint": "http://localhost:8000/api/v1/webhooks/leads/dlc_vjUbYWN9HJr_0LCD_AG8ho_o5VH4yRn9Cg2RQmsX"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/settings/lead-capture-keys/{key_id}/deactivate`
Deactivate Key.

| param | in | type | required | notes |
|---|---|---|---|---|
| `key_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "47e3ac31-1d3f-4386-9bcb-05ec7a9e5a8e",
  "name": "99acres",
  "key_prefix": "dlc_2iAI_DEV",
  "source": "99acres",
  "default_project_id": null,
  "assignment_rule": "round_robin",
  "assign_user_id": null,
  "active": false,
  "last_used_at": null
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/leads`
Leads with filters; global filters apply to created date.

| param | in | type | required | notes |
|---|---|---|---|---|
| `status` | query | string | null |  |  |
| `temperature` | query | string | null |  |  |
| `owner_id` | query | string (uuid) | null |  |  |
| `unassigned` | query | boolean |  |  |
| `archived` | query | boolean |  |  |
| `untouched_days` | query | integer | null |  |  |
| `shared` | query | boolean | null |  |  |
| `q` | query | string | null |  |  |
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "items": [
    {
      "id": "5d1f...",
      "name": "Rahul Sharma",
      "phone": "+919876543210",
      "source": "99acres",
      "owner": "Ravi",
      "status": "Interested",
      "temperature": "hot",
      "colour": "purple",
      "colour_reason": "Diala AI flagged this as a hot lead",
      "next_followup_at": "2026-12-18T05:30:00Z"
    }
  ],
  "page": 1,
  "size": 50,
  "total": 1,
  "has_more": false
}
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/leads`
Create a lead (an existing number is merged, never duplicated).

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
  "name": "Idem",
  "phone": "9876511122"
}
```

Response 201 example:
```json
{
  "id": "81321a85-2598-4bc9-b198-eb3da614a6da",
  "name": "Idem",
  "phone": "+919876511122",
  "alt_phone": null,
  "email": null,
  "source": null,
  "campaign": null,
  "project_id": null,
  "owner_id": "38c58519-d643-40e4-ad3d-3a1961b0bff5",
  "owner": "Ravi",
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
  "created_at": "2026-12-17T04:16:13.274231+00:00",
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

#### `POST /api/v1/org/leads/import`
Upload CSV/XLSX (<= 10 MB); runs as a background job.

Multipart form:

| field | type | required | notes |
|---|---|---|---|
| `file` | string (binary) | yes |  |
| `assignment_rule` | AssignmentRule |  |  |
| `assign_user_id` | string (uuid) | null |  |  |
| `default_source` | string | null |  |  |

Response 202 example:
```json
{
  "id": "26190329-f50d-47ef-a00d-fb974106f469",
  "status": "queued"
}
```

Documented error statuses: `422`, `415` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/leads/imports`
List Imports.

| param | in | type | required | notes |
|---|---|---|---|---|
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
  "sort": "-created_at"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/leads/imports/{job_id}`
Get Import.

| param | in | type | required | notes |
|---|---|---|---|---|
| `job_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "...",
  "status": "done",
  "row_counts": {
    "total": 1000,
    "created": 812,
    "merged_existing": 103,
    "duplicates_in_file": 51,
    "invalid": 34
  },
  "errors": [
    {
      "row": 17,
      "error": "invalid phone: '12345'"
    }
  ]
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/leads/{lead_id}`
Get Lead.

| param | in | type | required | notes |
|---|---|---|---|---|
| `lead_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "895d575e-cb42-451e-b19f-08a30a4dc96c",
  "name": "Rahul",
  "phone": "+919876543210",
  "alt_phone": null,
  "email": null,
  "source": "99acres",
  "campaign": "Diwali",
  "project_id": null,
  "owner_id": "21fa3c98-da6c-42b5-9677-899c164401c0",
  "owner": "Ravi",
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
  "created_at": "2026-12-17T04:16:35.401011+00:00",
  "colour": "blue",
  "colour_reason": "New lead, not contacted yet",
  "budget_min": null,
  "budget_max": null,
  "bhk": "2",
  "purpose": null,
  "location_pref": null,
  "custom": {},
  ...
```

Documented error statuses: `422`, `404` (envelope `{error:{code,message,details}}`).

#### `PATCH /api/v1/org/leads/{lead_id}`
Update Lead.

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
  "status": "Lost",
  "lost_reason": "Budget"
}
```

Response 200 example:
```json
{
  "id": "dc6f112e-e512-4605-92fc-4fca39fb807b",
  "name": "A",
  "phone": "+919876500001",
  "alt_phone": null,
  "email": null,
  "source": null,
  "campaign": null,
  "project_id": null,
  "owner_id": "85c4dece-d0b8-48bf-8a6b-da5202ca9a97",
  "owner": "Ravi",
  "status": "Lost",
  "temperature": null,
  "lost_reason": "Budget",
  "is_shared": false,
  "archived": false,
  "hot_flag": false,
  "created_via": "manual",
  "first_contact_at": null,
  "last_contact_at": null,
  "next_followup_at": null,
  "created_at": "2026-12-17T04:16:35.741799+00:00",
  "colour": "grey",
  "colour_reason": "Closed: Lost",
  "budget_min": null,
  "budget_max": null,
  "bhk": null,
  "purpose": null,
  "location_pref": null,
  "custom": {},
  ...
```

Documented error statuses: `422`, `404` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/leads/bulk-assign`
Assign / reassign leads to a user or round robin.

Body:

| field | type | required | notes |
|---|---|---|---|
| `lead_ids` | array[string (uuid)] | yes |  |
| `user_id` | string (uuid) | null |  |  |
| `rule` | string | null |  |  |

Request example:
```json
{
  "lead_ids": [
    "511bb0c5-a7e7-4a37-be09-853be3782fa7",
    "7070b632-a584-4ed5-b573-b1e2f5bff130"
  ],
  "user_id": "6fe822a7-1399-409d-b5a9-4a55243f1d7b"
}
```

Response 200 example:
```json
{
  "requested": 2,
  "found": 2,
  "moved": 1
}
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/leads/archive`
Archive or unarchive leads (no deletes).

Body:

| field | type | required | notes |
|---|---|---|---|
| `lead_ids` | array[string (uuid)] | yes |  |
| `archived` | boolean |  |  |

Request example:
```json
{
  "lead_ids": [
    "511bb0c5-a7e7-4a37-be09-853be3782fa7"
  ]
}
```

Response 200 example:
```json
{
  "updated": 1
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/customers/{lead_id}/timeline`
Customer 360: calls, summaries, follow-ups, visits, notes, owner changes, shared events.

| param | in | type | required | notes |
|---|---|---|---|---|
| `lead_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "lead": {
    "id": "dc6f112e-e512-4605-92fc-4fca39fb807b",
    "name": "A",
    "phone": "+919876500001",
    "alt_phone": null,
    "email": null,
    "source": null,
    "campaign": null,
    "project_id": null,
    "owner_id": "85c4dece-d0b8-48bf-8a6b-da5202ca9a97",
    "owner": "Ravi",
    "status": "Lost",
    "temperature": null,
    "lost_reason": "Budget",
    "is_shared": false,
    "archived": false,
    "hot_flag": false,
    "created_via": "manual",
    "first_contact_at": null,
    "last_contact_at": null,
    "next_followup_at": null,
    "created_at": "2026-12-17T04:16:35.741799+00:00",
    "colour": "grey",
    "colour_reason": "Closed: Lost",
    "budget_min": null,
    "budget_max": null,
    "bhk": null,
    "purpose": null,
    "location_pref": null,
  ...
```

Documented error statuses: `422`, `404` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/search`
Search leads by name or phone; returns recent calls.

| param | in | type | required | notes |
|---|---|---|---|---|
| `q` | query | string | yes |  |

Response 200 example:
```json
{
  "query": "Mine",
  "items": []
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/shared-customers/{event_id}/decide`
Keep, hand over or co-own a shared customer.

| param | in | type | required | notes |
|---|---|---|---|---|
| `event_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `decision` | keep / handover / co_own | yes |  |

Request example:
```json
{
  "decision": "handover"
}
```

Response 200 example:
```json
{
  "id": "a4a5f319-12ec-4859-a9a9-e72f54b2770a",
  "decision": "handover",
  "owner_id": "f2d53ee7-01fc-4633-9d92-b6440a0b8565"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/alerts`
List Alerts.

| param | in | type | required | notes |
|---|---|---|---|---|
| `status` | query | AlertStatus | null |  |  |
| `severity` | query | Severity | null |  |  |
| `type` | query | string | null |  |  |
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "items": [
    {
      "id": "...",
      "type": "missed_call_not_returned",
      "severity": "red",
      "colour": "red",
      "message": "Diala noticed 3 missed callbacks.",
      "colour_reason": "Missed call not returned in 60 min",
      "status": "open"
    }
  ],
  "counts": {
    "red": 3,
    "yellow": 5
  }
}
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/alerts/{alert_id}/acknowledge`
Ack.

| param | in | type | required | notes |
|---|---|---|---|---|
| `alert_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "2a031429-2a5a-4d97-8dcd-540441b08e02",
  "type": "missed_call_not_returned",
  "severity": "red",
  "colour": "red",
  "colour_reason": "Missed call not returned in 60 min",
  "message": "Diala noticed Sita has not returned +91******0003's missed call for 65 minutes.",
  "status": "acknowledged",
  "user_id": "3f3d7f84-1b60-404a-9add-7089ac6a1129",
  "user": null,
  "lead_id": "de61a401-b5aa-4936-8bb6-256bb50b53a7",
  "call_id": "9cbb4a32-7ed5-4044-a895-1dfe4db5b211",
  "created_at": "2026-12-17T04:15:51.812510+00:00",
  "acknowledged_at": "2026-12-17T04:15:51.952237+00:00",
  "resolved_at": null
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/alerts/{alert_id}/resolve`
Resolve.

| param | in | type | required | notes |
|---|---|---|---|---|
| `alert_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "2a031429-2a5a-4d97-8dcd-540441b08e02",
  "type": "missed_call_not_returned",
  "severity": "red",
  "colour": "red",
  "colour_reason": "Missed call not returned in 60 min",
  "message": "Diala noticed Sita has not returned +91******0003's missed call for 65 minutes.",
  "status": "resolved",
  "user_id": "3f3d7f84-1b60-404a-9add-7089ac6a1129",
  "user": null,
  "lead_id": "de61a401-b5aa-4936-8bb6-256bb50b53a7",
  "call_id": "9cbb4a32-7ed5-4044-a895-1dfe4db5b211",
  "created_at": "2026-12-17T04:15:51.812510+00:00",
  "acknowledged_at": "2026-12-17T04:15:51.952237+00:00",
  "resolved_at": "2026-12-17T04:15:51.962412+00:00"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/notes`
Note on a lead or call with @mentions (goes to their inbox).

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
  "lead_id": "5eef261c-bc77-4613-9bfd-e5d2c4134005",
  "call_id": "703c689d-c055-4113-bf90-2350eb237ce1",
  "body": "@Ravi please call back",
  "mentions": [
    "5ff75144-fc52-480b-a191-97d503f4d19f"
  ]
}
```

Response 201 example:
```json
{
  "id": "7cea97df-5360-4aaa-ba38-b8dd8e3aeb3b",
  "lead_id": "5eef261c-bc77-4613-9bfd-e5d2c4134005",
  "call_id": "703c689d-c055-4113-bf90-2350eb237ce1",
  "body": "@Ravi please call back",
  "mentions": [
    "5ff75144-fc52-480b-a191-97d503f4d19f"
  ]
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/inbox`
Dashboard inbox (device requests, first logins, reports, suggestions, notes).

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
      "id": "ccae4338-4a4e-46e5-8481-919478b795b8",
      "type": "report",
      "title": "Diala's Morning Brief for 2026-12-17",
      "payload": {
        "date": "2026-12-17",
        "voice": "Good morning Asha Owner. Yesterday your team made 0 calls, connected 0, did 0 site visits and booked 0. Diala noticed 0 red alerts not acted on.",
        "report_type": "morning_brief_owner",
        "report_run_id": "c6e12034-a406-4ab2-8b59-0ef01755283e"
      },
      "created_at": "2026-12-17T04:16:03.630181+00:00",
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

#### `POST /api/v1/org/inbox/read`
Mark Read.

Body:

| field | type | required | notes |
|---|---|---|---|
| `ids` | array[string (uuid)] | null |  | Omit to mark everything read |

Response 200 example:
```json
{
  "marked": 1
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/bookings`
List Bookings.

| param | in | type | required | notes |
|---|---|---|---|---|
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "items": [
    {
      "id": "275216b8-e655-40d4-8f1f-dd8c0e63dc62",
      "lead_id": "44c57851-45ba-46bb-ad43-96fae834573f",
      "user_id": "61712c7e-0809-4875-9eac-39a935ef5635",
      "user": "Ravi",
      "project_id": null,
      "unit": "B-1204",
      "booking_value": 9000000.0,
      "booked_on": "2026-12-17",
      "commission_amount": 0.0,
      "cancelled": false,
      "colour": "green",
      "colour_reason": "Booked"
    }
  ],
  "page": 1,
  "size": 50,
  "total": 1,
  "has_more": false,
  "sort": "-booked_on"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/bookings`
Create Booking.

Body:

| field | type | required | notes |
|---|---|---|---|
| `lead_id` | string (uuid) | yes |  |
| `project_id` | string (uuid) | null |  |  |
| `unit` | string | null |  |  |
| `booking_value` | number | string | yes |  |
| `booked_on` | string | null |  | YYYY-MM-DD, default today |
| `user_id` | string (uuid) | null |  |  |

Request example:
```json
{
  "lead_id": "44c57851-45ba-46bb-ad43-96fae834573f",
  "booking_value": 9000000,
  "unit": "B-1204"
}
```

Response 201 example:
```json
{
  "id": "275216b8-e655-40d4-8f1f-dd8c0e63dc62",
  "lead_id": "44c57851-45ba-46bb-ad43-96fae834573f",
  "user_id": "61712c7e-0809-4875-9eac-39a935ef5635",
  "user": null,
  "project_id": null,
  "unit": "B-1204",
  "booking_value": 9000000.0,
  "booked_on": "2026-12-17",
  "commission_amount": 0.0,
  "cancelled": false,
  "colour": "green",
  "colour_reason": "Booked"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `PATCH /api/v1/org/bookings/{booking_id}`
Update or cancel a booking (commission recomputed).

| param | in | type | required | notes |
|---|---|---|---|---|
| `booking_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `unit` | string | null |  |  |
| `booking_value` | number | null |  |  |
| `booked_on` | string | null |  |  |
| `project_id` | string (uuid) | null |  |  |
| `cancelled` | boolean | null |  |  |

Request example:
```json
{
  "cancelled": true
}
```

Response 200 example:
```json
{
  "id": "b16d1bac-2871-4fac-8fed-02ba94cbd878",
  "lead_id": "a517fab1-a96d-4d10-bddc-5f45aa3eaf0a",
  "user_id": "e409a203-924b-4447-8da9-a167aeec15ca",
  "user": null,
  "project_id": null,
  "unit": "A-0",
  "booking_value": 5000000.0,
  "booked_on": "2026-12-01",
  "commission_amount": 0.0,
  "cancelled": true,
  "colour": "grey",
  "colour_reason": "Cancelled"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/exports`
Export any table view (XLSX/CSV/PDF) as a background job.

Body:

| field | type | required | notes |
|---|---|---|---|
| `type` | leads / calls / followups / telecallers / attendance / alerts / bookings / audit / shared_customers / site_visits | yes |  |
| `format` | xlsx / csv / pdf |  |  |
| `range` | string | null |  |  |
| `date_from` | string | null |  |  |
| `date_to` | string | null |  |  |
| `team_id` | string (uuid) | null |  |  |
| `user_id` | string (uuid) | null |  |  |
| `project_id` | string (uuid) | null |  |  |
| `source` | string | null |  |  |

Request example:
```json
{
  "type": "bookings",
  "format": "csv"
}
```

Response 202 example:
```json
{
  "id": "50e5188e-b033-439b-b219-3a0afeb8472b",
  "status": "queued"
}
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/exports`
List Exports.

| param | in | type | required | notes |
|---|---|---|---|---|
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |

Response 200 example:
```json
{
  "items": [
    {
      "id": "50e5188e-b033-439b-b219-3a0afeb8472b",
      "type": "bookings",
      "format": "csv",
      "status": "done",
      "params": {
        "range": null,
        "source": null,
        "date_to": null,
        "team_id": null,
        "user_id": null,
        "date_from": null,
        "project_id": null,
        "requested_role": "client_admin",
        "visible_user_ids": null
      },
      "row_counts": {
        "rows": 1
      },
      "created_at": "2026-12-17T04:15:47.474338+00:00",
      "finished_at": "2026-12-17T04:15:47.492197+00:00",
      "download": {
        "url": "http://loc...",
        "expires_in": 900
      },
      "errors": []
    }
  ],
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/exports/{export_id}`
Export status and pre-signed download link (audited).

| param | in | type | required | notes |
|---|---|---|---|---|
| `export_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "e964c6f1-8eca-4ddf-8ad9-2b238c0a6ef2",
  "type": "calls",
  "format": "xlsx",
  "status": "done",
  "params": {
    "range": null,
    "source": null,
    "date_to": null,
    "team_id": null,
    "user_id": null,
    "date_from": null,
    "project_id": null,
    "requested_role": "manager",
    "visible_user_ids": [
      "f25d9194-1f15-4e34-b6ca-bb2d41672e76",
      "8a4fc5d8-3ce4-4954-bb98-bd44b3e77526"
    ]
  },
  "row_counts": {
    "rows": 3
  },
  "created_at": "2026-12-17T04:16:07.281559+00:00",
  "finished_at": "2026-12-17T04:16:07.399703+00:00",
  "download": {
    "url": "http://loc...",
    "expires_in": 900
  },
  "errors": []
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/subscription`
Plan, seats used / paid, period end (changes are requested from Menntun).

Response 200 example:
```json
{
  "plan": "pro",
  "status": "active",
  "seats_paid": 4,
  "seats_used": 4,
  "period_end": "2027-01-16",
  "trial_ends_at": null,
  "subscription_status": "active",
  "how_to_change": "Contact Menntun to change plan or seats."
}
```

Documented error statuses: `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/audit`
Tenant audit log (client admin).

| param | in | type | required | notes |
|---|---|---|---|---|
| `action` | query | string | null |  |  |
| `actor_id` | query | string (uuid) | null |  |  |
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |

Response 200 example:
```json
{
  "items": [
    {
      "id": "7e86c594-ba65-4de9-9577-97228f9d2893",
      "tenant_id": "318f3296-4e8b-4d8f-93b6-0bc2984fb47e",
      "actor_id": "70ad0ef6-e5f1-4de0-b87e-bffd7ebd9b9a",
      "actor_role": "client_admin",
      "action": "login",
      "target_type": null,
      "target_id": null,
      "ip": "127.0.0.1",
      "device_id": null,
      "meta": {
        "client": "web"
      },
      "occurred_at": "2026-12-17T04:16:06.782245+00:00"
    },
    {
      "id": "a545cb69-7f4b-46b8-aa9c-b96d2ef4ab87",
      "tenant_id": "318f3296-4e8b-4d8f-93b6-0bc2984fb47e",
      "actor_id": "0d16e5aa-3009-4313-911f-09c05d5ac81c",
      "actor_role": "super_admin",
      "action": "billing_changed",
      "target_type": "payment",
      "target_id": "5937ea3f-680d-4cd9-a41f-663e9a5a6af5",
      "ip": "127.0.0.1",
      "device_id": null,
      "meta": {
        "mode": "cheque",
        "amount": "29970",
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/exit`
Request full data export, then deletion after 30 days.

Response 200 example:
```json
{
  "export_job_id": "06a23ddf-eb6c-45ab-80c3-fb086fe72e20",
  "delete_after": "2027-01-16T04:16:09.631690+00:00"
}
```

#### `GET /api/v1/org/dashboard/home`
KPI tiles vs yesterday, red alerts, calls by hour, telecaller status now, leaderboard.

| param | in | type | required | notes |
|---|---|---|---|---|
| `leaderboard_metric` | query | string | null |  |  |
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "tiles": [
    {
      "key": "calls_made",
      "label": "Calls made",
      "value": 412,
      "previous": 380,
      "change": 32,
      "change_pct": 8.4,
      "colour": "green",
      "colour_reason": "412 of 400 calls (103%)"
    }
  ],
  "red_alerts": [
    {
      "message": "Diala noticed Ravi never returned the missed call from Rahul."
    }
  ],
  "calls_by_hour": [
    {
      "hour": 10,
      "today": 42,
      "avg_4w_same_weekday": 37.5
    }
  ],
  "telecaller_status": [
    {
      "name": "Ravi",
      "status": "Active",
      "colour": "green",
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/dashboard/telecallers`
Telecaller tiles, comparison, daily trend, full metric table with cell colours.

| param | in | type | required | notes |
|---|---|---|---|---|
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "filters": {
    "date_from": "2026-12-17",
    "date_to": "2026-12-17",
    "team_id": null,
    "user_id": null,
    "project_id": null,
    "source": null,
    "timezone": "Asia/Kolkata"
  },
  "tiles": [
    {
      "key": "avg_calls",
      "label": "Avg calls per telecaller per day",
      "value": 2.0,
      "unit": null,
      "previous": null,
      "change": null,
      "change_pct": null,
      "colour": "blue",
      "colour_reason": "Average"
    },
    {
      "key": "avg_talk_time",
      "label": "Avg talk time per telecaller per day",
      "value": 120,
      "unit": "seconds",
      "previous": null,
      "change": null,
      "change_pct": null,
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/dashboard/calls`
Call tiles and outcome split per day (call log table: GET /org/calls).

| param | in | type | required | notes |
|---|---|---|---|---|
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "filters": {
    "date_from": "2026-12-17",
    "date_to": "2026-12-17",
    "team_id": null,
    "user_id": null,
    "project_id": null,
    "source": null,
    "timezone": "Asia/Kolkata"
  },
  "tiles": [
    {
      "key": "total",
      "label": "Total calls",
      "value": 9,
      "unit": null,
      "previous": null,
      "change": null,
      "change_pct": null,
      "colour": null,
      "colour_reason": null
    },
    {
      "key": "outgoing",
      "label": "Outgoing",
      "value": 6,
      "unit": null,
      "previous": null,
      "change": null,
      "change_pct": null,
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/dashboard/leads`
Lead tiles, funnel, sources, lost reasons, ageing (table: GET /org/leads).

| param | in | type | required | notes |
|---|---|---|---|---|
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "filters": {
    "date_from": "2026-12-01",
    "date_to": "2026-12-17",
    "team_id": null,
    "user_id": null,
    "project_id": null,
    "source": null,
    "timezone": "Asia/Kolkata"
  },
  "tiles": [
    {
      "key": "new",
      "label": "New leads",
      "value": 9,
      "unit": null,
      "previous": null,
      "change": null,
      "change_pct": null,
      "colour": null,
      "colour_reason": null
    },
    {
      "key": "contacted_pct",
      "label": "Contacted %",
      "value": 100.0,
      "unit": null,
      "previous": null,
      "change": null,
      "change_pct": null,
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/dashboard/followups`
Follow-up tiles, calendar feed, discipline per telecaller.

| param | in | type | required | notes |
|---|---|---|---|---|
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "filters": {
    "date_from": "2026-12-14",
    "date_to": "2026-12-17",
    "team_id": null,
    "user_id": null,
    "project_id": null,
    "source": null,
    "timezone": "Asia/Kolkata"
  },
  "tiles": [
    {
      "key": "due",
      "label": "Due",
      "value": 0,
      "unit": null,
      "previous": null,
      "change": null,
      "change_pct": null,
      "colour": null,
      "colour_reason": null
    },
    {
      "key": "done_on_time",
      "label": "Done on time",
      "value": 0,
      "unit": null,
      "previous": null,
      "change": null,
      "change_pct": null,
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/dashboard/ai-insights`
Listen list, hot-lead flags, top objections, coaching cards, script score trend.

| param | in | type | required | notes |
|---|---|---|---|---|
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "filters": {
    "date_from": "2026-12-11",
    "date_to": "2026-12-17",
    "team_id": null,
    "user_id": null,
    "project_id": null,
    "source": null,
    "timezone": "Asia/Kolkata"
  },
  "listen_list": [
    {
      "why": "Negative sentiment",
      "call_id": "d7254739-96a9-423f-a409-77cae8cb667b",
      "lead_id": "e01e119a-6641-4f56-97be-c299526aacb9",
      "summary": "Customer wants 2BHK under 75 lakh in Wakad. Site visit Saturday.",
      "user_id": "6d5cd582-d863-47bc-894d-aab3ece0b9d0",
      "customer": "Rahul Sharma",
      "sentiment": "negative",
      "started_at": "2026-12-17T03:45:58.444955+00:00",
      "telecaller": "Ravi",
      "script_score": 40,
      "duration_seconds": 60,
      "recording_url_endpoint": "/api/v1/or..."
    },
    {
      "why": "Longest call",
      "call_id": "09729e72-1c4f-456a-bace-dcf45fb41114",
      "lead_id": "bd2173ab-6fb6-49d8-914d-376694e4cb5c",
      "summary": "Customer wants 2BHK under 75 lakh in Wakad. Site visit Saturday.",
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/dashboard/wins`
Bookings by telecaller and month, leaderboards, badges, commission.

| param | in | type | required | notes |
|---|---|---|---|---|
| `metric` | query | string |  |  |
| `period` | query | string |  |  |
| `team_vs_team` | query | boolean |  |  |
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "filters": {
    "date_from": "2026-12-01",
    "date_to": "2026-12-17",
    "team_id": null,
    "user_id": null,
    "project_id": null,
    "source": null,
    "timezone": "Asia/Kolkata"
  },
  "bookings_by_month": [],
  "leaderboard": {
    "metric": "bookings",
    "period": "month",
    "team_vs_team": false,
    "rows": [
      {
        "user_id": "e708785b-e919-400f-a215-af3779fc0a0f",
        "name": "Ravi",
        "value": 0,
        "rank": 1
      },
      {
        "user_id": "1d746b04-e47f-4f7b-8a4b-72c98d3231e5",
        "name": "Sita",
        "value": 0,
        "rank": 2
      }
    ]
  },
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/dashboard/attendance`
Per day per telecaller: check-in, first/last call, check-out, active, idle, leave.

| param | in | type | required | notes |
|---|---|---|---|---|
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "filters": {
    "date_from": "2026-12-14",
    "date_to": "2026-12-17",
    "team_id": null,
    "user_id": null,
    "project_id": null,
    "source": null,
    "timezone": "Asia/Kolkata"
  },
  "rows": [
    {
      "date": "2026-12-14",
      "user_id": "e708785b-e919-400f-a215-af3779fc0a0f",
      "name": "Ravi",
      "checkin_at": null,
      "first_call_at": null,
      "last_call_at": null,
      "checkout_at": null,
      "active_hours": 0.0,
      "idle_minutes": 0,
      "leave_or_holiday": null,
      "colour": "green",
      "colour_reason": "Idle 0 min"
    },
    {
      "date": "2026-12-14",
      "user_id": "1d746b04-e47f-4f7b-8a4b-72c98d3231e5",
      "name": "Sita",
      "checkin_at": null,
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/dashboard/shared-customers`
Customers touched by more than one telecaller.

| param | in | type | required | notes |
|---|---|---|---|---|
| `decision` | query | string | null |  |  |
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "filters": {
    "date_from": "2026-11-18",
    "date_to": "2026-12-17",
    "team_id": null,
    "user_id": null,
    "project_id": null,
    "source": null,
    "timezone": "Asia/Kolkata"
  },
  "items": [],
  "pending": 0
}
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/calls`
Call log with filters (global filters + direction, result, duration).

| param | in | type | required | notes |
|---|---|---|---|---|
| `direction` | query | Direction | null |  |  |
| `result_tag` | query | string | null |  |  |
| `min_duration` | query | integer | null |  |  |
| `has_recording` | query | boolean | null |  |  |
| `hot_lead` | query | boolean | null |  |  |
| `lead_id` | query | string (uuid) | null |  |  |
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |
| `range` | query | string | null |  | Shortcut date range (tenant timezone) |
| `date_from` | query | string (date) | null |  | Start date, tenant timezone (YYYY-MM-DD) |
| `date_to` | query | string (date) | null |  | End date inclusive, tenant timezone |
| `team_id` | query | string (uuid) | null |  |  |
| `user_id` | query | string (uuid) | null |  | Telecaller filter |
| `project_id` | query | string (uuid) | null |  |  |
| `source` | query | string | null |  |  |

Response 200 example:
```json
{
  "items": [
    {
      "id": "c0a8...",
      "started_at": "2026-12-17T05:12:03Z",
      "telecaller": "Ravi",
      "customer": "Rahul",
      "direction": "outgoing",
      "duration_seconds": 184,
      "result_tag": "Connected",
      "lead_status": "Interested",
      "summary": "Wants 2BHK under 75L",
      "sentiment": "positive",
      "script_score": 82,
      "recording_url_endpoint": "/api/v1/org/calls/c0a8.../recording-url"
    }
  ],
  "page": 1,
  "size": 50,
  "total": 1,
  "has_more": false
}
```

Documented error statuses: `422`, `400` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/calls/{call_id}`
Get Call.

| param | in | type | required | notes |
|---|---|---|---|---|
| `call_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "65692b63-8e6b-4386-a376-79ca9c93fac0",
  "started_at": "2026-12-17T03:15:47.336436+00:00",
  "telecaller": "Ravi",
  "user_id": "61712c7e-0809-4875-9eac-39a935ef5635",
  "lead_id": "44c57851-45ba-46bb-ad43-96fae834573f",
  "customer": null,
  "customer_phone": "+919876500222",
  "direction": "outgoing",
  "channel": "sim",
  "duration_seconds": 90,
  "ring_seconds": 5,
  "result_tag": "Connected",
  "lead_status": "Contacted",
  "is_callback": false,
  "returned_in_minutes": null,
  "recording_status": "pending",
  "recording_url_endpoint": null,
  "summary": null,
  "sentiment": null,
  "script_score": null,
  "temperature_suggested": null,
  "next_step": null,
  "objections": [],
  "ai_status": "not_eligible",
  "transcript_status": "none",
  "colour": "green",
  "colour_reason": "Connected",
  "ai": null
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/calls/{call_id}/recording-url`
Pre-signed GET URL for the recording (15 min, read-only, audited).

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

Documented error statuses: `422`, `404` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/calls/{call_id}/transcript`
Full transcript (shown only on demand, audited).

| param | in | type | required | notes |
|---|---|---|---|---|
| `call_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "call_id": "cd7b28dc-b213-430c-8ab0-3f5435a69f3f",
  "language": "hinglish",
  "generated_by": "Diala AI",
  "deep": false,
  "turns": [
    {
      "text": "Namaste, Skyline Towers se bol raha hoon",
      "speaker": "Telecaller",
      "start_seconds": 0.0
    },
    {
      "text": "Haan, 2BHK chahiye 75 lakh tak",
      "speaker": "Customer",
      "start_seconds": 4.0
    }
  ],
  "unclear_segments": [],
  "created_at": "2026-12-17T04:15:57.334458+00:00"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/org/calls/{call_id}/transcript`
Re-run Diala AI with the deeper model (e.g. if a client disputes the transcript).

| param | in | type | required | notes |
|---|---|---|---|---|
| `call_id` | path | string (uuid) | yes |  |

Response 202 example:
```json
{
  "call_id": "cd7b28dc-b213-430c-8ab0-3f5435a69f3f",
  "status": "queued"
}
```

Documented error statuses: `422`, `402` (envelope `{error:{code,message,details}}`).

#### `DELETE /api/v1/org/calls/{call_id}/recording`
Delete a recording (client admin, audited).

| param | in | type | required | notes |
|---|---|---|---|---|
| `call_id` | path | string (uuid) | yes |  |

Response 204: no body.

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/reports`
Report runs in my report inbox.

| param | in | type | required | notes |
|---|---|---|---|---|
| `report_type` | query | string | null |  |  |
| `date_from` | query | string (date) | null |  |  |
| `date_to` | query | string (date) | null |  |  |
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |

Response 200 example:
```json
{
  "items": [
    {
      "id": "6d84d2e0-9606-45cb-aaf7-11de53fa3cf7",
      "report_type": "morning_brief_owner",
      "title": "Diala's Morning Brief",
      "voice": "Good morning Asha Owner. Yesterday your team made 0 calls, connected 0, did 0 site visits and booked 0. Diala noticed 0 red alerts not acted on.",
      "period_date": "2026-12-17",
      "channel": "pdf",
      "recipient_id": "19b56afc-5b19-48bf-a992-0f5e685dddb0",
      "status": "generated",
      "has_pdf": true,
      "sent_at": "2026-12-17T04:16:03.651009+00:00",
      "read_at": null
    },
    {
      "id": "c6e12034-a406-4ab2-8b59-0ef01755283e",
      "report_type": "morning_brief_owner",
      "title": "Diala's Morning Brief",
      "voice": "Good morning Asha Owner. Yesterday your team made 0 calls, connected 0, did 0 site visits and booked 0. Diala noticed 0 red alerts not acted on.",
      "period_date": "2026-12-17",
      "channel": "dashboard_inbox",
      "recipient_id": "19b56afc-5b19-48bf-a992-0f5e685dddb0",
      "status": "generated",
      "has_pdf": false,
      "sent_at": "2026-12-17T04:16:03.647603+00:00",
      "read_at": null
    }
  ],
  "page": 1,
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/reports/preview`
Preview a report for a date without saving it.

| param | in | type | required | notes |
|---|---|---|---|---|
| `report_type` | query | string | yes |  |
| `on` | query | string (date) | null |  |  |
| `as_html` | query | boolean |  |  |

Response 200 example:
```json
{
  "type": "weekly_summary",
  "title": "Diala's Weekly Summary",
  "date": "2026-12-17",
  "recipient": "Asha Owner",
  "voice": "Here's your week, Asha Owner: 0 bookings, 0 new leads and an open pipeline worth INR 0.",
  "intro": null,
  "sections": [
    {
      "title": "Week at a glance",
      "kind": "stats",
      "items": {
        "Bookings": 0,
        "Booking value": "INR 0",
        "Pipeline value": "INR 0",
        "Calls made": 0,
        "Connect rate": "0%"
      }
    },
    {
      "title": "Funnel (leads created this week)",
      "kind": "table",
      "columns": [
        "Stage",
        "Leads"
      ],
      "rows": [
        [
          "New",
          0
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/reports/preferences`
Get Prefs.

Response 200 example:
```json
[
  {
    "report_type": "morning_brief_owner",
    "title": "Diala's Morning Brief",
    "channels": [
      "dashboard_inbox"
    ],
    "enabled": true
  },
  {
    "report_type": "evening_report_owner",
    "title": "Diala's Evening Report",
    "channels": [
      "dashboard_inbox",
      "pdf"
    ],
    "enabled": true
  }
]
```

#### `PUT /api/v1/org/reports/preferences`
Set channels for a report (dashboard_inbox, pdf).

Body:

| field | type | required | notes |
|---|---|---|---|
| `report_type` | string | yes |  |
| `channels` | array[string] |  |  |
| `enabled` | boolean |  |  |

Request example:
```json
{
  "report_type": "morning_brief_owner",
  "channels": [
    "dashboard_inbox",
    "pdf"
  ]
}
```

Response 200 example:
```json
{
  "report_type": "morning_brief_owner",
  "channels": [
    "dashboard_inbox",
    "pdf"
  ],
  "enabled": true
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/reports/{run_id}`
Report content (JSON).

| param | in | type | required | notes |
|---|---|---|---|---|
| `run_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "6d84d2e0-9606-45cb-aaf7-11de53fa3cf7",
  "report_type": "morning_brief_owner",
  "title": "Diala's Morning Brief",
  "voice": "Good morning Asha Owner. Yesterday your team made 0 calls, connected 0, did 0 site visits and booked 0. Diala noticed 0 red alerts not acted on.",
  "period_date": "2026-12-17",
  "channel": "pdf",
  "recipient_id": "19b56afc-5b19-48bf-a992-0f5e685dddb0",
  "status": "generated",
  "has_pdf": true,
  "sent_at": "2026-12-17T04:16:03.651009+00:00",
  "read_at": "2026-12-17T04:16:04.026424+00:00",
  "payload": {
    "date": "2026-12-17",
    "from": "Diala, your team's AI",
    "link": "http://localhost:3000/dashboard/home?range=yesterday",
    "type": "morning_brief_owner",
    "intro": "Hi, I'm Diala. I keep track of every call and follow-up your team handles, and tell you what needs attention, every morning and every evening.",
    "title": "Diala's Morning Brief",
    "voice": "Good morning Asha Owner. Yesterday your team made 0 calls, connected 0, did 0 site visits and booked 0. Diala noticed 0 red alerts not acted on.",
    "sections": [
      {
        "kind": "stats",
        "items": {
          "Bookings": 0,
          "Calls made": 0,
          "Site visits": 0,
          "Connect rate": "0%",
          "Booking value": "INR 0"
        },
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/reports/{run_id}/html`
Report rendered as HTML for the inbox view.

| param | in | type | required | notes |
|---|---|---|---|---|
| `run_id` | path | string (uuid) | yes |  |

Response 200 example:
```html
<!doctype html><html>...<h1>Diala's Evening Report</h1><div class="voice">Good evening Asha. Today: 412 calls...</div>...</html>
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/org/reports/{run_id}/pdf`
Pre-signed link to the PDF (rendered on first request if needed).

| param | in | type | required | notes |
|---|---|---|---|---|
| `run_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "url": "http://loc...",
  "expires_in": 900
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

<!-- /ENDPOINTS -->
