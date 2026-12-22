# Diala super-admin console (Menntun): API handoff

For the agent building the Menntun console. Read `FRONTEND_AUTH_FLOWS.md` first (super admins: forced password
change + 2FA on first login). Base `{API_BASE_URL}/api/v1/admin`. `sub_role: support` users can only open
tenant health views (tenants list without revenue, tenant detail without owner/subscription, usage without
revenue, device fleet, device models, releases list, system health, metrics); everything else returns
`403 forbidden`.

## Screens
| Screen | Endpoints | Notes |
|---|---|---|
| Overview | `GET /kpis`, `GET /revenue-by-month?months=12`, `GET /subscriptions/renewals?days=7`, `GET /system-health`, `GET /metrics`, `GET /digest/preview` | KPI tiles: active tenants, trials, paid seats, MRR, revenue this month, AI cost this month, margin %, at-risk tenants. Seats/revenue/cost by month → combo chart. Banner when `renewals.overdue` is non-empty. |
| Tenants | `GET /tenants?status=&health=&q=` (paginated), `GET /tenants/{id}`, `PATCH /tenants/{id}` | Row: health tag (Healthy / Low usage / Payment due / Device issues, colour it), seats used/paid, AI minutes & cost this month, payment status. |
| Create tenant | `POST /tenants` | Response has `owner_temporary_password` **once**: show with copy button + "share with the owner now". |
| Tenant lifecycle | `POST /tenants/{id}/suspend`, `/reactivate`, `/close`, `/exit` | Suspend = read-only for the tenant. Close revokes sessions. Exit = full export + deletion in 30 days. Confirm dialogs with reason. |
| Subscription (manual billing) | `GET/PUT /tenants/{id}/subscription`, `GET/POST /tenants/{id}/payments` | PUT sets plan (basic/pro), seats, period, status (trial/active/due/overdue/suspended), amount. Payments: amount, date, mode (bank_transfer/upi/cheque), reference; `mark_active` turns due/overdue into active. Nothing is charged online. Overdue only reminds (daily SNS e-mail); suspension is a manual action. |
| Plans | `GET /plans`, `PATCH /plans/{code}` | price per seat, min seats, trial days, features. |
| Users | `GET /users?tenant_id=&role=&q=`, `POST /users/{id}/reset-password` (client admins & super admins; temp password once), `POST /super-admins` | |
| Usage & cost | `GET /usage` | per tenant AI minutes, AI cost (INR), storage GB, calls; revenue and margin this month. |
| Device fleet | `GET /devices?colour=red&tenant_id=` | colour + `colour_reason`, tamper flags, last heartbeat, capture rate. `counts` by colour. |
| Supported device models | `GET/POST /device-models`, `PUT/DELETE /device-models/{id}` | recording folders and filename regexes (named groups `number`, `ts`) used by the app. |
| App releases | `POST /releases/upload-url` → PUT APK → `POST /releases`, `GET /releases`, `PATCH /releases/{id}` | `min_supported` + `force_update` drive the app's version gate (`426`). Shows `devices_updated_pct`. |
| Diala AI models | `GET /ai-models`, `PATCH /ai-models/{purpose}` | purposes: call_analysis, call_analysis_deep, coaching. Model names are checked against the provider's model list; unknown names are refused (`400 unknown_model`). Prices are per 1M tokens (USD) for cost logging. Internal console only: never surface model names to tenants. |
| Support access | `POST /support-access {tenant_id, reason, hours ≤ 72}`, `GET /support-access?active_only=` | Tenant's client admin approves. While active, call `/org/...` GET endpoints with `X-Tenant-Id` (read-only, audited). |
| Audit | `GET /audit?tenant_id=&action=&actor_id=` | append-only. |

## Notes
- Money values are strings with 2 decimals (`"999.00"`) in plan/subscription payloads and numbers in KPI/usage
  payloads (INR).
- All lists: `page`, `size`, `sort`; error envelope as everywhere.
- SNS e-mails (errors, billing, tenants, devices, daily digest at 08:00 IST) come from the backend; the console
  mirrors the same data.

<!-- ENDPOINTS:/api/v1/admin -->

#### `POST /api/v1/admin/tenants`
Create a tenant and its owner (temporary password returned once).

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `legal_name` | string | null |  |  |
| `gst_number` | string | null |  |  |
| `address` | string | null |  |  |
| `timezone` | string |  |  |
| `summary_language` | SummaryLanguage |  |  |
| `plan` | Plan |  |  |
| `seats_paid` | integer | null |  |  |
| `trial_days` | integer | null |  |  |
| `working_hours` | object | null |  |  |
| `owner` | OwnerIn | yes |  |

Request example:
```json
{
  "name": "Acme Realty",
  "plan": "pro",
  "seats_paid": 5,
  "trial_days": 14,
  "owner": {
    "name": "Asha",
    "email": "asha@acme.in",
    "phone": "9812345678"
  }
}
```

Response 201 example:
```json
{
  "tenant": {
    "id": "7b0e...",
    "name": "Acme Realty",
    "plan": "pro",
    "status": "trial"
  },
  "owner": {
    "id": "...",
    "email": "asha@acmerealty.in",
    "role": "client_admin"
  },
  "owner_temporary_password": "Xk7#p2Lm9QaZr4",
  "temporary_password_expires_at": "2026-12-24T03:00:00+00:00",
  "note": "Shown once."
}
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/tenants`
List Tenants.

| param | in | type | required | notes |
|---|---|---|---|---|
| `status` | query | TenantStatus | null |  |  |
| `health` | query | string | null |  |  |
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
      "name": "Acme Realty",
      "status": "active",
      "plan": "pro",
      "health_tag": "Healthy",
      "seats_paid": 10,
      "seats_used": 8,
      "payment_status": "active",
      "usage_month": {
        "ai_minutes": 812.5,
        "ai_cost_inr": 96.4
      }
    }
  ],
  "page": 1,
  "size": 50,
  "total": 1,
  "has_more": false
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/tenants/{tenant_id}`
Tenant Detail.

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "id": "2770425d-107c-4833-a6ed-e1071bd45e80",
  "name": "Acme Realty",
  "legal_name": null,
  "gst_number": null,
  "address": null,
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
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `PATCH /api/v1/admin/tenants/{tenant_id}`
Update Tenant.

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | null |  |  |
| `legal_name` | string | null |  |  |
| `gst_number` | string | null |  |  |
| `address` | string | null |  |  |
| `timezone` | string | null |  |  |
| `plan` | Plan | null |  |  |
| `seats_paid` | integer | null |  |  |
| `trial_ends_at` | string (date-time) | null |  |  |
| `ai_minutes_cap` | integer | null |  | Per telecaller per month override |

Request example:
```json
{
  "seats_paid": 8,
  "ai_minutes_cap": 3000
}
```

Response 200 example:
```json
{
  "id": "0c122500-82fa-4d52-a385-79a87ec0e821",
  "name": "Acme Realty",
  "legal_name": null,
  "gst_number": null,
  "address": null,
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
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/admin/tenants/{tenant_id}/suspend`
Suspend.

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `reason` | string | null |  |  |

Request example:
```json
{
  "reason": "unpaid"
}
```

Response 200 example:
```json
{
  "id": "2770425d-107c-4833-a6ed-e1071bd45e80",
  "name": "Acme Realty",
  "legal_name": null,
  "gst_number": null,
  "address": null,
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
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/admin/tenants/{tenant_id}/reactivate`
Reactivate.

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `reason` | string | null |  |  |

Response 200 example:
```json
{
  "id": "c8f0104c-2ebd-46ef-bd2a-2e34aa079d48",
  "name": "Acme Realty",
  "legal_name": null,
  "gst_number": null,
  "address": null,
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
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/admin/tenants/{tenant_id}/close`
Close.

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `reason` | string | null |  |  |

Request example:
```json
{
  "reason": "left"
}
```

Response 200 example:
```json
{
  "id": "c8f0104c-2ebd-46ef-bd2a-2e34aa079d48",
  "name": "Acme Realty",
  "legal_name": null,
  "gst_number": null,
  "address": null,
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
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/admin/tenants/{tenant_id}/exit`
Start tenant exit: full export, deletion after 30 days.

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "export_job_id": "20c32a31-961b-4d57-9992-55d8ff12f48a",
  "delete_after": "2027-01-16T04:15:45.500177+00:00"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `PUT /api/v1/admin/tenants/{tenant_id}/subscription`
Set plan, seats, period and status (manual billing).

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `plan` | Plan | yes |  |
| `seats` | integer | yes |  |
| `period_start` | string (date) | yes |  |
| `period_end` | string (date) | yes |  |
| `status` | SubscriptionStatus | yes |  |
| `amount_inr` | number | string |  |  |
| `notes` | string | null |  |  |

Request example:
```json
{
  "plan": "basic",
  "seats": 10,
  "period_start": "2026-12-17",
  "period_end": "2027-01-16",
  "status": "active"
}
```

Response 200 example:
```json
{
  "id": "429f9e70-98cf-4040-96c6-127bdca3e861",
  "plan": "basic",
  "seats": 10,
  "period_start": "2026-12-17",
  "period_end": "2027-01-16",
  "amount_inr": "0",
  "status": "active",
  "notes": null
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/tenants/{tenant_id}/subscription`
Get Subscription.

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "current": {
    "id": "9a2ccb92-0990-4604-b22e-d5e36239a652",
    "plan": "basic",
    "seats": 4,
    "period_start": "2026-12-01",
    "period_end": "2026-12-20",
    "amount_inr": "1996.00",
    "status": "active",
    "notes": null
  },
  "history": [
    {
      "id": "9a2ccb92-0990-4604-b22e-d5e36239a652",
      "plan": "basic",
      "seats": 4,
      "period_start": "2026-12-01",
      "period_end": "2026-12-20",
      "amount_inr": "1996.00",
      "status": "active",
      "notes": null
    },
    {
      "id": "cdb19a0a-5777-49bb-80f7-9df59f3c9936",
      "plan": "pro",
      "seats": 10,
      "period_start": "2026-12-16",
      "period_end": "2027-01-16",
      "amount_inr": "0.00",
      "status": "active",
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/admin/tenants/{tenant_id}/payments`
Record a payment received offline.

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `amount` | number | string | yes |  |
| `date` | string (date) | yes |  |
| `mode` | PaymentMode | yes |  |
| `reference` | string | null |  |  |
| `mark_active` | boolean |  |  |

Request example:
```json
{
  "amount": 29970,
  "date": "2026-12-17",
  "mode": "cheque",
  "reference": "CHQ-1"
}
```

Response 201 example:
```json
{
  "id": "5937ea3f-680d-4cd9-a41f-663e9a5a6af5",
  "amount": "29970",
  "date": "2026-12-17",
  "mode": "cheque",
  "reference": "CHQ-1",
  "recorded_by": "0d16e5aa-3009-4313-911f-09c05d5ac81c",
  "created_at": "2026-12-17T04:16:06.684339+00:00"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/tenants/{tenant_id}/payments`
List Payments.

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | path | string (uuid) | yes |  |
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |

Response 200 example:
```json
{
  "items": [
    {
      "id": "abcb3344-368c-49cd-ac29-43944f146fec",
      "amount": "1996.00",
      "date": "2026-12-15",
      "mode": "upi",
      "reference": "UPI-123",
      "recorded_by": "7f05b345-d1e1-4da1-a12b-1c5cf7468011",
      "created_at": "2026-12-17T04:16:32.930965+00:00"
    }
  ],
  "page": 1,
  "size": 50,
  "total": 1,
  "has_more": false,
  "sort": "-date"
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/subscriptions/renewals`
Renewals due in 7 days and overdue.

| param | in | type | required | notes |
|---|---|---|---|---|
| `days` | query | integer |  |  |

Response 200 example:
```json
{
  "due": [
    {
      "tenant_id": "5b4f5ae1-4ceb-4932-ab9e-0a7a24399f77",
      "tenant": "Acme Realty",
      "plan": "basic",
      "seats": 4,
      "period_end": "2026-12-20",
      "status": "active",
      "days_left": 3,
      "amount_inr": "1996.00"
    }
  ],
  "overdue": []
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/plans`
List Plans.

Response 200 example:
```json
[
  {
    "code": "basic",
    "name": "Basic",
    "price_per_seat_inr": "499.00",
    "min_seats": 3,
    "trial_days": 14,
    "features": {
      "ai": false,
      "alerts": true,
      "reports": true,
      "dashboard": true,
      "recordings": true
    },
    "active": true
  },
  {
    "code": "pro",
    "name": "Pro",
    "price_per_seat_inr": "999.00",
    "min_seats": 3,
    "trial_days": 14,
    "features": {
      "ai": true,
      "alerts": true,
      "reports": true,
      "dashboard": true,
      "recordings": true
    },
    "active": true
  ...
```

#### `PATCH /api/v1/admin/plans/{code}`
Update Plan.

| param | in | type | required | notes |
|---|---|---|---|---|
| `code` | path | string | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | null |  |  |
| `price_per_seat_inr` | number | string | null |  |  |
| `min_seats` | integer | null |  |  |
| `trial_days` | integer | null |  |  |
| `features` | object | null |  |  |
| `active` | boolean | null |  |  |

Request example:
```json
{
  "price_per_seat_inr": 1199,
  "trial_days": 7
}
```

Response 200 example:
```json
{
  "code": "pro",
  "name": "Pro",
  "price_per_seat_inr": "1199.00",
  "min_seats": 3,
  "trial_days": 7,
  "features": {
    "ai": true,
    "alerts": true,
    "reports": true,
    "dashboard": true,
    "recordings": true
  },
  "active": true
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/users`
Users across tenants (read only).

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | query | string (uuid) | null |  |  |
| `role` | query | Role | null |  |  |
| `q` | query | string | null |  |  |
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |

Response 200 example:
```json
{
  "items": [
    {
      "id": "5b08ccdf-3db1-4e8a-8e46-1099cdd07cfa",
      "tenant_id": "d0d8bafb-69ab-4eea-b53c-c2899f0d468d",
      "name": "Kiran",
      "email": "telecaller-5b08ccdf@test.in",
      "phone": null,
      "role": "telecaller",
      "sub_role": null,
      "team_id": "2191bd96-85e1-4d12-807f-521d6e6542f5",
      "manager_id": "baa0eacf-0243-41ec-812e-f1ca8b0e9c15",
      "status": "active",
      "must_change_password": false,
      "two_factor_enabled": false,
      "work_sim_number": "+919800000003",
      "language": null,
      "last_login_at": null
    },
    {
      "id": "934aab1b-c548-4063-93dc-69e3bb28911b",
      "tenant_id": "d0d8bafb-69ab-4eea-b53c-c2899f0d468d",
      "name": "Sita",
      "email": "telecaller-934aab1b@test.in",
      "phone": null,
      "role": "telecaller",
      "sub_role": null,
      "team_id": "eef00004-b943-401f-a2f3-05dd8e2ac969",
      "manager_id": "958bb478-14de-49d0-9b8d-b641d9add63d",
      "status": "active",
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/admin/users/{user_id}/reset-password`
Reset a client admin's (or super admin's) password; temporary password returned once.

| param | in | type | required | notes |
|---|---|---|---|---|
| `user_id` | path | string (uuid) | yes |  |

Response 200 example:
```json
{
  "user_id": "1f3c6e16-59ca-43a4-956e-cb40b1448bec",
  "email": "client_admin-1f3c6e16@test.in",
  "temporary_password": "yf6xK!g!=Q...",
  "temporary_password_expires_at": "2026-12-24...",
  "note": "Shown once. Share it with the user directly; it cannot be retrieved again."
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/admin/super-admins`
Create another super admin (temporary password once).

Body:

| field | type | required | notes |
|---|---|---|---|
| `name` | string | yes |  |
| `email` | string (email) | yes |  |
| `support_only` | boolean |  | Read-only support sub-role (tenant health only) |

Request example:
```json
{
  "name": "Ops Two",
  "email": "ops2@menntun.in"
}
```

Response 201 example:
```json
{
  "user": {
    "id": "4a63e373-56b8-460b-9b9d-8920a57bef3f",
    "tenant_id": null,
    "name": "Ops Two",
    "email": "ops2@menntun.in",
    "phone": null,
    "role": "super_admin",
    "sub_role": null,
    "team_id": null,
    "manager_id": null,
    "status": "active",
    "must_change_password": true,
    "two_factor_enabled": false,
    "work_sim_number": null,
    "language": null,
    "last_login_at": null
  },
  "temporary_password": "n6swsmuw!%...",
  "temporary_password_expires_at": "2026-12-24...",
  "note": "Shown once. Share it with the user directly; it cannot be retrieved again."
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/kpis`
Kpis.

Response 200 example:
```json
{
  "active_tenants": 12,
  "trials": 3,
  "paid_seats": 140,
  "mrr_inr": 139860.0,
  "revenue_month_inr": 98000.0,
  "cost_month_inr": 4200.5,
  "margin_pct": 95.7,
  "at_risk_tenants": 2
}
```

Documented error statuses: `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/usage`
Usage and cost per tenant (this month), margin.

Response 200 example:
```json
{
  "items": [
    {
      "id": "74e9122a-f774-44b7-8c01-bd4c7ed8dab9",
      "name": "Acme Realty",
      "plan": "pro",
      "seats_paid": 10,
      "seats_used": 3,
      "usage_month": {
        "ai_minutes": 0.0,
        "ai_cost_inr": 0.0,
        "storage_gb": 0.0,
        "calls": 2
      },
      "revenue_month_inr": 0.0,
      "margin_month_inr": 0.0
    }
  ]
}
```

#### `GET /api/v1/admin/revenue-by-month`
Seats, revenue and cost by month.

| param | in | type | required | notes |
|---|---|---|---|---|
| `months` | query | integer |  |  |

Response 200 example:
```json
[
  {
    "month": "2026-10",
    "paid_seats": 0,
    "revenue_inr": 0.0,
    "cost_inr": 0.0
  },
  {
    "month": "2026-11",
    "paid_seats": 0,
    "revenue_inr": 0.0,
    "cost_inr": 0.0
  }
]
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/devices`
Device fleet across tenants (filter colour=red).

| param | in | type | required | notes |
|---|---|---|---|---|
| `colour` | query | string | null |  |  |
| `tenant_id` | query | string (uuid) | null |  |  |
| `page` | query | integer |  | 1-based page number |
| `size` | query | integer |  | Items per page (max 200) |
| `sort` | query | string | null |  | Field to sort by; prefix with '-' for descending, e.g. -created_at |

Response 200 example:
```json
{
  "items": [
    {
      "id": "19eed476-fbcc-4e72-b464-9a71508d8277",
      "tenant_id": "74e9122a-f774-44b7-8c01-bd4c7ed8dab9",
      "tenant": "Acme Realty",
      "user_id": "795b5ce7-c8bd-4171-8682-450435cb84bc",
      "user": "Ravi",
      "device_id": "dev-1",
      "model": "Redmi Note 13",
      "manufacturer": "Xiaomi",
      "android_version": null,
      "app_version": 100,
      "permissions": {
        "storage": true,
        "call_log": true,
        "contacts": true,
        "phone_state": true
      },
      "recorder_enabled": true,
      "battery_optimisation_off": true,
      "autostart_ok": true,
      "storage_free_mb": null,
      "last_heartbeat_at": null,
      "last_sync_at": "2026-12-17T04:16:10.573362+00:00",
      "recordings_pending": 0,
      "capture_rate_7d": 50.0,
      "status": "active",
      "setup_passed_at": "2026-12-17T04:16:10.569129+00:00",
      "tamper_flags": [],
  ...
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/device-models`
List Device Models.

Response 200 example:
```json
[
  {
    "id": "def7853c-8b0f-4ddc-8a7d-891e799e6215",
    "manufacturer": "Google",
    "model": "*",
    "recording_paths": [],
    "filename_patterns": [],
    "notes": "Pixel dialer stores recordings in app-private storage; not supported",
    "is_supported": false
  },
  {
    "id": "116f7811-71a2-4c78-881b-dd3f30751c4a",
    "manufacturer": "Nothing",
    "model": "Phone (2a)",
    "recording_paths": [
      "Recordings/Call"
    ],
    "filename_patterns": [
      ".*(?P<number>\\+?\\d{10,13}).*\\.m4a$"
    ],
    "notes": "Nothing OS dialer",
    "is_supported": true
  }
]
```

#### `POST /api/v1/admin/device-models`
Create Device Model.

Body:

| field | type | required | notes |
|---|---|---|---|
| `manufacturer` | string | yes |  |
| `model` | string | yes |  |
| `recording_paths` | array[string] |  |  |
| `filename_patterns` | array[string] |  |  |
| `notes` | string | null |  |  |
| `is_supported` | boolean |  |  |

Request example:
```json
{
  "manufacturer": "Nothing",
  "model": "Phone (2a)",
  "recording_paths": [
    "Recordings/Call"
  ],
  "filename_patterns": [
    ".*(?P<number>\\+?\\d{10,13}).*\\.m4a$"
  ],
  "notes": "Nothing OS dialer"
}
```

Response 201 example:
```json
{
  "id": "116f7811-71a2-4c78-881b-dd3f30751c4a",
  "manufacturer": "Nothing",
  "model": "Phone (2a)",
  "recording_paths": [
    "Recordings/Call"
  ],
  "filename_patterns": [
    ".*(?P<number>\\+?\\d{10,13}).*\\.m4a$"
  ],
  "notes": "Nothing OS dialer",
  "is_supported": true
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `PUT /api/v1/admin/device-models/{model_id}`
Update Device Model.

| param | in | type | required | notes |
|---|---|---|---|---|
| `model_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `manufacturer` | string | yes |  |
| `model` | string | yes |  |
| `recording_paths` | array[string] |  |  |
| `filename_patterns` | array[string] |  |  |
| `notes` | string | null |  |  |
| `is_supported` | boolean |  |  |

Request example:
```json
{
  "manufacturer": "Nothing",
  "model": "Phone (2a)",
  "recording_paths": [
    "Recordings/Call",
    "Call"
  ],
  "filename_patterns": [],
  "is_supported": true
}
```

Response 200 example:
```json
{
  "id": "116f7811-71a2-4c78-881b-dd3f30751c4a",
  "manufacturer": "Nothing",
  "model": "Phone (2a)",
  "recording_paths": [
    "Recordings/Call",
    "Call"
  ],
  "filename_patterns": [],
  "notes": null,
  "is_supported": true
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `DELETE /api/v1/admin/device-models/{model_id}`
Delete Device Model.

| param | in | type | required | notes |
|---|---|---|---|---|
| `model_id` | path | string (uuid) | yes |  |

Response 204: no body.

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/admin/releases/upload-url`
Pre-signed PUT URL to upload an APK to the releases bucket.

Body:

| field | type | required | notes |
|---|---|---|---|
| `version_code` | integer | yes |  |
| `version_name` | string | yes |  |

Request example:
```json
{
  "version_code": 5,
  "version_name": "1.0.5"
}
```

Response 200 example:
```json
{
  "url": "http://loc...",
  "method": "PUT",
  "headers": {
    "Content-Type": "application/vnd.android.package-archive"
  },
  "s3_key": "apk/5-1.0.5.apk",
  "expires_in": 900
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/releases`
List Releases.

Response 200 example:
```json
[
  {
    "id": "691b0fae-5d73-427f-b110-5c126c97f0e1",
    "version_code": 120,
    "version_name": "1.2.0",
    "apk_s3_key": "apk/120-1.2.0.apk",
    "min_supported": 110,
    "force_update": true,
    "notes": "Faster sync",
    "published": true,
    "created_at": "2026-12-17T04:16:10.123391+00:00",
    "devices_total": 1,
    "devices_updated": 1,
    "devices_updated_pct": 100.0
  }
]
```

#### `POST /api/v1/admin/releases`
Create Release.

Body:

| field | type | required | notes |
|---|---|---|---|
| `version_code` | integer | yes |  |
| `version_name` | string | yes |  |
| `apk_s3_key` | string | yes |  |
| `min_supported` | integer | yes |  |
| `force_update` | boolean |  |  |
| `notes` | string | null |  |  |
| `published` | boolean |  |  |

Request example:
```json
{
  "version_code": 5,
  "version_name": "1.0.5",
  "apk_s3_key": "apk/5-1.0.5.apk",
  "min_supported": 1
}
```

Response 201 example:
```json
{
  "id": "9d1f5d3c-aed3-4c3d-9721-595b4bb7dc84",
  "version_code": 5,
  "version_name": "1.0.5",
  "apk_s3_key": "apk/5-1.0.5.apk",
  "min_supported": 1,
  "force_update": false,
  "notes": null,
  "published": true,
  "created_at": "2026-12-17T04:15:45.458678+00:00",
  "devices_total": 0,
  "devices_updated": 0,
  "devices_updated_pct": null
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `PATCH /api/v1/admin/releases/{release_id}`
Update Release.

| param | in | type | required | notes |
|---|---|---|---|---|
| `release_id` | path | string (uuid) | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `min_supported` | integer | null |  |  |
| `force_update` | boolean | null |  |  |
| `notes` | string | null |  |  |
| `published` | boolean | null |  |  |

Request example:
```json
{
  "force_update": true
}
```

Response 200 example:
```json
{
  "id": "9d1f5d3c-aed3-4c3d-9721-595b4bb7dc84",
  "version_code": 5,
  "version_name": "1.0.5",
  "apk_s3_key": "apk/5-1.0.5.apk",
  "min_supported": 1,
  "force_update": true,
  "notes": null,
  "published": true,
  "created_at": "2026-12-17T04:15:45.458678+00:00",
  "devices_total": 0,
  "devices_updated": 0,
  "devices_updated_pct": null
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/ai-models`
Diala AI model configuration (no deploy needed to change).

Response 200 example:
```json
[
  {
    "purpose": "call_analysis",
    "provider": "gemini",
    "model": "gemini-3.1-flash-lite",
    "temperature": 0.2,
    "max_tokens": 8192,
    "thinking_budget": 0,
    "input_price_per_m_usd": 0.1,
    "audio_input_price_per_m_usd": 0.3,
    "output_price_per_m_usd": 0.4,
    "enabled": true,
    "validated_at": null
  },
  {
    "purpose": "call_analysis_deep",
    "provider": "gemini",
    "model": "gemini-3.6-flash",
    "temperature": 0.2,
    "max_tokens": 16384,
    "thinking_budget": 1024,
    "input_price_per_m_usd": 0.3,
    "audio_input_price_per_m_usd": 1.0,
    "output_price_per_m_usd": 2.5,
    "enabled": true,
    "validated_at": null
  }
]
```

#### `PATCH /api/v1/admin/ai-models/{purpose}`
Update Ai Model.

| param | in | type | required | notes |
|---|---|---|---|---|
| `purpose` | path | string | yes |  |

Body:

| field | type | required | notes |
|---|---|---|---|
| `model` | string | null |  |  |
| `temperature` | number | string | null |  |  |
| `max_tokens` | integer | null |  |  |
| `thinking_budget` | integer | null |  |  |
| `input_price_per_m_usd` | number | string | null |  |  |
| `audio_input_price_per_m_usd` | number | string | null |  |  |
| `output_price_per_m_usd` | number | string | null |  |  |
| `enabled` | boolean | null |  |  |

Request example:
```json
{
  "temperature": 0.3,
  "thinking_budget": 512
}
```

Response 200 example:
```json
{
  "purpose": "coaching",
  "provider": "gemini",
  "model": "gemini-3.6-flash",
  "temperature": 0.3,
  "max_tokens": 8192,
  "thinking_budget": 512,
  "input_price_per_m_usd": 0.3,
  "audio_input_price_per_m_usd": 1.0,
  "output_price_per_m_usd": 2.5,
  "enabled": true,
  "validated_at": null
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/admin/support-access`
Request support access; the tenant's admin approves.

Body:

| field | type | required | notes |
|---|---|---|---|
| `tenant_id` | string (uuid) | yes |  |
| `reason` | string | yes |  |
| `hours` | integer |  |  |

Request example:
```json
{
  "tenant_id": "1b8ccd25-bd62-4a85-9daf-91a1d5c31691",
  "reason": "Missing recordings issue",
  "hours": 2
}
```

Response 201 example:
```json
{
  "id": "ec157564-1f97-4b13-8419-361aa300baa3",
  "tenant_id": "1b8ccd25-bd62-4a85-9daf-91a1d5c31691",
  "super_admin_id": "c55a078e-d252-4b74-b118-f5de11532830",
  "granted_by": null,
  "reason": "Missing recordings issue",
  "requested_hours": 2,
  "status": "pending",
  "starts_at": null,
  "ends_at": null,
  "revoked_at": null,
  "active": false
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/support-access`
List Support.

| param | in | type | required | notes |
|---|---|---|---|---|
| `active_only` | query | boolean |  |  |

Response 200 example:
```json
[]
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/system-health`
System Health.

Response 200 example:
```json
{
  "window": "24h",
  "failed_uploads": 3,
  "failed_ai_jobs": 1,
  "webhook_errors": 0,
  "capture_rate": 96.2
}
```

#### `GET /api/v1/admin/metrics`
Queue depth, job failures, webhook lag, AI cost today.

Response 200 example:
```json
{
  "queue_depth": 0,
  "job_failures_last_hour": {},
  "webhook_lag_seconds_max_1h": null,
  "ai_cost_today_inr": 0.0
}
```

#### `GET /api/v1/admin/audit`
Audit log (all tenants).

| param | in | type | required | notes |
|---|---|---|---|---|
| `tenant_id` | query | string (uuid) | null |  |  |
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
      "id": "d1c3da4a-e998-45a3-bc5f-04b43629b2f2",
      "tenant_id": "9fb4c64f-c470-4319-a562-1920a648ac3b",
      "actor_id": "25557b13-db17-4462-a5b4-ca221945b1fc",
      "actor_role": null,
      "action": "login_failed",
      "target_type": null,
      "target_id": null,
      "ip": "127.0.0.1",
      "device_id": null,
      "meta": {
        "count": 1,
        "reason": "bad_password"
      },
      "occurred_at": "2026-12-17T04:16:34.616150+00:00"
    },
    {
      "id": "0c8213d0-0f68-408d-ad2e-387be90470ac",
      "tenant_id": "9fb4c64f-c470-4319-a562-1920a648ac3b",
      "actor_id": "3b1c21be-2255-4edf-a0f0-8a0dee20ff3f",
      "actor_role": "super_admin",
      "action": "temp_password_issued",
      "target_type": "user",
      "target_id": "1f3c6e16-59ca-43a4-956e-cb40b1448bec",
      "ip": "127.0.0.1",
      "device_id": null,
      "meta": {
        "target_role": "client_admin"
  ...
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/admin/digest/preview`
Preview of today's super-admin daily digest.

Response 200 example:
```json
{
  "date": "2026-12-17",
  "kpis": {
    "active_tenants": 1,
    "trials": 0,
    "suspended": 0,
    "paid_seats": 10,
    "mrr_inr": 9990.0,
    "revenue_month_inr": 0.0,
    "cost_month_inr": 0.0,
    "margin_pct": null,
    "at_risk_tenants": 1,
    "as_of": "2026-12-17"
  },
  "new_tenants": [
    {
      "id": "74e9122a-f774-44b7-8c01-bd4c7ed8dab9",
      "name": "Acme Realty"
    }
  ],
  "at_risk": [
    {
      "id": "74e9122a-f774-44b7-8c01-bd4c7ed8dab9",
      "name": "Acme Realty",
      "health_tag": "Device issues"
    }
  ],
  "system_health": {
    "window": "24h",
    "failed_uploads": 0,
  ...
```

<!-- /ENDPOINTS -->
