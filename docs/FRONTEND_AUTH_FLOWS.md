# Diala auth flows (all clients)

Base URL: `{API_BASE_URL}/api/v1`. JSON everywhere. Errors always use the envelope
`{"error": {"code": "...", "message": "human text", "details": ...}}`; branch on `code`, show `message`.

## Accounts and roles
- Roles: `super_admin` (Menntun; `sub_role: support` = read-only tenant health), `client_admin` (owner),
  `manager`, `telecaller`.
- **No e-mail is ever sent.** Accounts are created by the level above, which receives a **temporary password
  once** in the API response (`temporary_password`). Show it once with a copy button and a clear "share it with
  the user now; it cannot be shown again" message. It expires in 7 days if unused.
  - Super admin → tenant + owner (`POST /admin/tenants`), other super admins (`POST /admin/super-admins`).
  - Client admin → managers / telecallers / other client admins (`POST /org/users`; telecallers need a free
    paid seat, else `409 seat_limit_reached`).
- Forgot password: no self-service. The level above resets it (`POST /org/users/{id}/reset-password` or
  `POST /admin/users/{id}/reset-password`) → new temporary password shown once, all sessions revoked.
- `email` is the login id (unique across the platform).
- **Android app login is telecallers only** (`403 app_login_not_allowed` otherwise). Managers / admins use the web.

## Tokens
| Token | Lifetime | Storage |
|---|---|---|
| access (JWT, `Authorization: Bearer`) | 15 min | memory |
| refresh (opaque) web | 12 h, extended on every refresh | httpOnly storage of your choice (never localStorage if avoidable) |
| refresh (opaque) Android | 30 days, rolling | Android Keystore-encrypted storage |

- Refresh **rotates** on every `POST /auth/refresh`; always store the new refresh token. Re-using an old one
  is treated as theft: the whole session family is revoked (`401 refresh_token_reused`) → sign in again.
- On `401 token_expired` from any call: refresh once, retry the call once; if refresh fails → sign-in screen.
- Single-flight your refresh (one refresh at a time; queue other requests until it completes).
- `POST /auth/logout` with the refresh token ends that session; `all_sessions: true` ends every session.

## Sign-in state machine
```
POST /auth/login {email, password[, totp_code], client: web|app[, device_id...]}
 ├─ 200 tokens ─┬─ must_change_password: true  → screen "Set your password"  (POST /auth/password/change)
 │              ├─ two_factor_setup_required    → screen "Set up 2FA"        (2fa/setup → 2fa/verify)
 │              └─ otherwise                    → app
 ├─ 401 invalid_credentials           wrong email or password (same message either way)
 ├─ 401 two_factor_required           ask for the 6-digit code (or a backup code) and resend login with totp_code
 ├─ 401 invalid_two_factor_code
 ├─ 423 account_locked                5 failures → 15 min lock; details.locked_until
 ├─ 401 temp_password_expired         ask your admin for a new temporary password
 ├─ 401 account_inactive              deactivated user
 ├─ 403 tenant_closed
 ├─ 403 app_login_not_allowed         (Android, non-telecaller)
 ├─ 403 device_change_pending         (Android) new phone: wait for admin approval, then log in again
 └─ 426 app_update_required           (Android) details.min_version → GET /auth/app/version-check
```
While `must_change_password` is true every endpoint except `/auth/password/change`, `/auth/me`,
`/auth/logout`, `/auth/refresh` returns `403 password_change_required`. The current (temporary) password is
required as `current_password`. Password rules: 8–128 characters, not a common password, at least 4 distinct
characters (`400 weak_password`). The response returns fresh tokens. All other sessions are revoked.

### 2FA (required for `super_admin` and `client_admin`, optional for managers)
1. `POST /auth/2fa/setup` → `otpauth_uri`, `secret`, `qr_svg_base64` (render `data:image/svg+xml;base64,...`).
2. `POST /auth/2fa/verify {code}` → **10 backup codes (shown once)** + fresh tokens (older sessions revoked).
Until 2FA is on, admin roles get `403 two_factor_setup_required` everywhere except the 2FA/password endpoints.
Backup codes are single-use and accepted in `totp_code` at login.

## Android device binding
- Every app request sends `X-Device-Id` (stable per install, e.g. a UUID in encrypted prefs) and
  `X-App-Version` (versionCode integer). Login also sends them (and `device_id`, `model`, `manufacturer`,
  `android_version`, `app_version` in the body).
- First phone is bound automatically. A different phone → `403 device_change_pending`; the client admin
  approves in the dashboard (old phone revoked, its sessions end with `403 device_revoked`).
- Header/device mismatch → `403 device_mismatch`.
- Version gate: any `/app/*` call below the minimum → `426 app_update_required`; call
  `GET /auth/app/version-check` (no auth) for `apk_url` (pre-signed, 15 min) and `force_update`.

## Employee monitoring consent (Android)
After the first login show `GET /app/consent` text; `POST /app/consent {text_version}`. Tracking endpoints
return `403 consent_required` until accepted, and `403 setup_required` until the phone setup check passes.

## Cross-cutting rules
- **Idempotency**: send `Idempotency-Key: <uuid>` on every POST that creates something; reuse the same key
  when retrying the same request. Replays return the original response with `Idempotent-Replay: true`;
  `409 idempotency_in_progress` = still running (retry later); `422 idempotency_key_reused` = same key, different
  body (bug in the client).
- **Rate limits**: login 10/min/IP, general 120/min/user, sync/recordings/heartbeat 600/min/user →
  `429 rate_limited` with `Retry-After`.
- `X-Request-Id` is returned on every response (send your own to correlate logs).
- Suspended tenants are read-only: writes return `403 tenant_suspended`.
- Super-admin support access to a tenant's `/org` screens: request a grant (`POST /admin/support-access`),
  the tenant's client admin approves (`POST /org/support-access/{id}/decide`), then send
  `X-Tenant-Id: <tenant>` on GET requests (`403 support_access_required` / `support_access_read_only`).
- Brand: show the AI as "Diala AI" / "Diala". Never show model or vendor names.

<!-- ENDPOINTS:/api/v1/auth -->

#### `POST /api/v1/auth/login`
Email + password login (Android: telecallers only, device-bound).

Body:

| field | type | required | notes |
|---|---|---|---|
| `email` | string | yes |  |
| `password` | string | yes |  |
| `totp_code` | string | null |  | TOTP or backup code when 2FA is on |
| `client` | web / app |  |  |
| `device_id` | string | null |  | Android only (also X-Device-Id header) |
| `model` | string | null |  |  |
| `manufacturer` | string | null |  |  |
| `android_version` | string | null |  |  |
| `app_version` | integer | null |  |  |

Request example:
```json
{
  "email": "super_admin-4b630c7a@test.in",
  "password": "Str0ng#Pas...",
  "client": "web",
  "totp_code": "804740"
}
```

Response 200 example:
```json
{
  "access_token": "eyJhbGciOi...",
  "refresh_token": "kJ8...xyz",
  "token_type": "bearer",
  "expires_in": 900,
  "refresh_expires_in": 43200,
  "must_change_password": false,
  "two_factor_setup_required": false,
  "user": {
    "id": "6f1c...",
    "tenant_id": "a3d2...",
    "name": "Asha Mehta",
    "email": "owner@acmerealty.in",
    "role": "client_admin"
  }
}
```

Documented error statuses: `422`, `403` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/auth/refresh`
Rotate the refresh token.

Body:

| field | type | required | notes |
|---|---|---|---|
| `refresh_token` | string | yes |  |

Request example:
```json
{
  "refresh_token": "JDSFFMBjHG..."
}
```

Response 200 example:
```json
{
  "access_token": "eyJhbGciOi...",
  "refresh_token": "kJ8...xyz",
  "token_type": "bearer",
  "expires_in": 900,
  "refresh_expires_in": 43200,
  "must_change_password": false,
  "two_factor_setup_required": false,
  "user": {
    "id": "6f1c...",
    "tenant_id": "a3d2...",
    "name": "Asha Mehta",
    "email": "owner@acmerealty.in",
    "role": "client_admin"
  }
}
```

Documented error statuses: `422`, `401` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/auth/logout`
Logout.

Body:

| field | type | required | notes |
|---|---|---|---|
| `refresh_token` | string | null |  |  |
| `all_sessions` | boolean |  |  |

Request example:
```json
{
  "refresh_token": "wYWORAvCOh..."
}
```

Response 200 example:
```json
{
  "ok": true
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/auth/2fa/setup`
Twofa Setup.

Response 200 example:
```json
{
  "otpauth_uri": "otpauth://totp/Diala:owner@acme.in?secret=...",
  "secret": "JBSWY3DPEHPK3PXP",
  "qr_svg_base64": "PHN2Zy..."
}
```

#### `POST /api/v1/auth/2fa/verify`
Confirm the first TOTP code; returns backup codes once and fresh tokens.

Body:

| field | type | required | notes |
|---|---|---|---|
| `code` | string | yes |  |

Request example:
```json
{
  "code": "935656"
}
```

Response 200 example:
```json
{
  "access_token": "eyJhbGciOi...",
  "refresh_token": "kJ8...xyz",
  "token_type": "bearer",
  "expires_in": 900,
  "refresh_expires_in": 43200,
  "must_change_password": false,
  "two_factor_setup_required": false,
  "user": {
    "id": "6f1c...",
    "tenant_id": "a3d2...",
    "name": "Asha Mehta",
    "email": "owner@acmerealty.in",
    "role": "client_admin"
  },
  "backup_codes": [
    "k2j4x8a9q1",
    "..."
  ]
}
```

Documented error statuses: `422`, `400` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/auth/password/change`
Set own password (required after a temporary password); revokes other sessions.

Body:

| field | type | required | notes |
|---|---|---|---|
| `current_password` | string | yes |  |
| `new_password` | string | yes |  |

Request example:
```json
{
  "current_password": "NSp6y55DR4...",
  "new_password": "My-own-Pas..."
}
```

Response 200 example:
```json
{
  "access_token": "eyJhbGciOi...",
  "refresh_token": "kJ8...xyz",
  "token_type": "bearer",
  "expires_in": 900,
  "refresh_expires_in": 43200,
  "must_change_password": false,
  "two_factor_setup_required": false,
  "user": {
    "id": "6f1c...",
    "tenant_id": "a3d2...",
    "name": "Asha Mehta",
    "email": "owner@acmerealty.in",
    "role": "client_admin"
  }
}
```

Documented error statuses: `422`, `400` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/auth/me`
Me.

Response 200 example:
```json
{
  "user": {
    "id": "6f1c...",
    "tenant_id": "a3d2...",
    "name": "Asha Mehta",
    "email": "owner@acmerealty.in",
    "role": "client_admin"
  },
  "tenant": {
    "id": "a3d2...",
    "name": "Acme Realty",
    "plan": "pro"
  },
  "whatsapp_enabled": false
}
```

Documented error statuses: `401` (envelope `{error:{code,message,details}}`).

#### `POST /api/v1/auth/device/register`
Android: update the bound phone's details.

Body:

| field | type | required | notes |
|---|---|---|---|
| `model` | string | null |  |  |
| `manufacturer` | string | null |  |  |
| `android_version` | string | null |  |  |
| `app_version` | integer | null |  |  |

Request example:
```json
{
  "model": "Redmi 13C",
  "app_version": 100
}
```

Response 200 example:
```json
{
  "device_id": "a1b2c3d4e5",
  "status": "active",
  "setup_passed": false
}
```

Documented error statuses: `422` (envelope `{error:{code,message,details}}`).

#### `GET /api/v1/auth/app/version-check`
Android: minimum version, latest APK (pre-signed URL), force flag.

Response 200 example:
```json
{
  "min_version": 10,
  "latest_version_code": 12,
  "latest_version_name": "1.4.0",
  "force_update": false,
  "apk_url": "https://...presigned...",
  "notes": "Bug fixes"
}
```

<!-- /ENDPOINTS -->
