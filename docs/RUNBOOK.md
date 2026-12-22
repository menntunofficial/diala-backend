# Diala runbook

Logs: CloudWatch `/ecs/diala-api` (JSON; filter `{ $.level = "ERROR" }` or by `request_id` / `tenant_id`).
Alerts: SNS errors / billing / tenants / devices / daily-digest e-mails. Live view: super-admin
`GET /api/v1/admin/system-health` and `GET /api/v1/admin/metrics` (queue depth, job failures, webhook lag,
AI cost today). One-off commands run as Fargate tasks (see DEPLOY_AWS §5); `run …` below means that.

## Deploy
Merge to `main` → GitHub Actions `deploy` (tests → image → task definition → migrations → service update →
stable → smoke test). Watch the run; ECS rolls back automatically on failed health checks.
Manual redeploy of the same image: `aws ecs update-service --cluster diala-cluster --service diala-api --force-new-deployment`.

## Migrate
Runs automatically in every deploy before the service update. Manually: `run python -m app.cli.migrate`
(`current`, `history`, `downgrade -1` also available). Advisory lock prevents concurrent migrators; each
migration has `lock_timeout=5s`/`statement_timeout=60s`, so a blocked migration fails fast instead of locking
production tables. If one fails on a lock timeout: find the blocking session
(`select pid, query from pg_stat_activity where wait_event_type='Lock'`), retry in a quiet window.
`RUN_MIGRATIONS_ON_STARTUP=true` exists for local use only.

## Rotate secrets
| Secret | Steps |
|---|---|
| RDS master (Secrets Manager rotation) | Rotate → `aws ecs update-service … --force-new-deployment` so new tasks read the new value. Old tasks that hit an auth failure dispose their pool and retry (`db_retry`), but only new tasks see the new value. |
| Redis AUTH token | Use ElastiCache token rotation (`ROTATE` strategy keeps old+new valid) → update the secret → force new deployment → finish rotation (`SET`). |
| `JWT_SECRET` | Update secret → force new deployment. All access tokens become invalid (15 min) and refresh still works (refresh tokens are opaque, stored hashed). Users on web re-login only if their refresh expired. |
| `ENCRYPTION_KEY` | **Do not change casually**: TOTP secrets (and later WhatsApp tokens) are encrypted with a key derived from it. To rotate: deploy code that can read v1 and write v2, re-encrypt, then remove v1. Until then, keep the value. |
| `GEMINI_API_KEY` | Update secret → force new deployment. Missing/`FILL_ME` switches AI off (calls `skipped_no_key`). |
| Deploy user keys | Create new access key → update GitHub secrets → delete old key. |

## Replay webhooks (lead capture)
Every delivery is stored in `webhook_events` (de-duplicated by `event_id`). Portals retry on non-2xx, which is
safe. To re-process failed deliveries after a fix:
`run python -m app.cli.ops replay-webhooks --status failed [--since 2026-12-01]` or one event:
`… --event-id <portal event id>`. Re-processing merges into existing leads (never duplicates).

## Re-run a report
Reports are unique per (tenant, type, recipient, date, channel); the scheduler marks a tenant job done per
local date. To regenerate one (e.g. after fixing data):
`run python -m app.cli.ops rerun-report --tenant <uuid> --type evening_report_owner --date 2026-12-17 --force`
(`--force` deletes that day's runs for that type first; without it only missing recipients are generated).
Types: `morning_plan`, `morning_brief_manager`, `morning_brief_owner`, `evening_summary`,
`evening_report_manager`, `evening_report_owner`, `weekly_summary`. Listen list and weekly coaching
(generated once per recipient per date; missing ones only):
`run python -m app.cli.ops listen-list --tenant <uuid> --date 2026-12-17`,
`run python -m app.cli.ops coaching --tenant <uuid> --date 2026-12-21`.
Metrics for a past day: `run python -m app.cli.ops rollup --tenant <uuid> --date 2026-12-16 --finalise`.

## Handle a stuck queue
1. `run python -m app.cli.ops queue-status` → queue depth, jobs in progress, unprocessed calls, AI jobs
   queued/processing, open imports/exports.
2. Check a consumer is alive: one arq consumer runs **per container** (host lease `diala:lease:arq:<host>`).
   `redis-cli --tls -a … keys 'diala:lease:*'`. If leases are missing, tasks are unhealthy: force a new
   deployment.
3. Re-enqueue old unfinished work (safe, all jobs are idempotent):
   `run python -m app.cli.ops requeue-stuck --minutes 30`.
4. Calls synced but not processed are also swept every 5 min by `process_pending_calls`.
5. If Gemini is failing (circuit open, 429s): AI calls stay `queued`; they continue after recovery via
   requeue. Check the AI model configuration (`GET /api/v1/admin/ai-models`) for a renamed model.

## Cron jobs
Each container runs one scheduler (host lease); every job body takes a cluster-wide once-only lock
`diala:cron:once:{job}:{slot}`, so a slot runs once across replicas. Per-tenant daily jobs (reports, roll-up
finalise, badges, auto-reassign, best time, listen list, coaching) run from `tenant_daily_dispatch` (every
5 min) in each tenant's timezone and catch up if a slot was missed (morning items are skipped after 14:00).

## Common incidents
| Symptom | Check / action |
|---|---|
| Recording capture < 85 % alert | Device fleet (`/admin/devices?colour=red`): recorder off, permissions, storage, unsupported dialer. `recording_diagnostics` table lists unmatched files. |
| "phone offline" alerts for a whole tenant | Their working hours/timezone settings; app version (version gate 426). |
| 426 `app_update_required` everywhere | A release raised `min_supported`. Lower it with `PATCH /admin/releases/{id}`. |
| DB connection errors at scale | `replicas × workers × 5` vs `max_connections`; lower `DB_POOL_SIZE` or add RDS Proxy. |
| Tenant asks for deletion | Client admin `POST /org/exit` (or super admin `/admin/tenants/{id}/exit`): full export zip, deletion 30 days later by the retention job. |
