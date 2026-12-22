# WhatsApp readiness

WhatsApp (messaging, WhatsApp calling, Meta Lead Ads, call gateway) is **not in this build**. It will be
added on this codebase and infrastructure. What is already in place:

## Flag
- `WHATSAPP_ENABLED` (env, default `false`). Returned by `GET /api/v1/app/config` (`whatsapp_enabled`) and
  `GET /api/v1/auth/me`, so the Android app hides WhatsApp screens and dashboards omit WhatsApp widgets.
- No WhatsApp endpoints, jobs or schedules exist (asserted by `tests/test_cp16_hardening.py`).

## Schema created in migration `0001_initial`
Tables: `whatsapp_accounts` (business token stored AES-GCM encrypted at application level),
`whatsapp_numbers` (routing rule `round_robin | fixed_user | unassigned_queue`), `whatsapp_templates`,
`whatsapp_messages` (`wa_message_id` unique), `whatsapp_conversations_window`, `whatsapp_calls` (→ `calls`),
`wa_call_permissions`, `wa_call_rate_card`, `wa_rate_card`, `wa_usage_ledger`; enums `wadirection`,
`wamessagetype`, `wamessagestatus`, `waroutingrule`, `wapermissionstatus`, `waverificationstatus`,
`watemplatestatus`, `wapricingcategory`. All tenant tables have RLS. `webhook_events.source` already has `meta`.

## Extension points
| Extension point | Where | How WhatsApp plugs in |
|---|---|---|
| Call channel | `calls.channel` (`sim` / `whatsapp`) | WhatsApp calls insert into `calls` with `channel = whatsapp`, device fields null (the unique key only covers SIM calls); metrics, timeline, AI, reports work unchanged. |
| Lead timeline | `lead_events.type` is free text; `services/leads.timeline` renders unknown types generically | add `whatsapp_message` / `whatsapp_call` events. |
| Lead creation | `services/leads.upsert_lead` with `CreatedVia.whatsapp` (enum value exists) | inbound messages / Lead Ads create or merge leads. |
| Ownership & routing | `services/assignment` (`pick_assignee`, `change_owner`, `reassign_all`) | number routing rules reuse round robin / fixed user / unassigned. |
| Shared customers | `services/shared.touch(db, lead, user, channel, at)` takes a `Channel` | call with `Channel.whatsapp` when B messages A's lead. |
| Report channels | `report_preferences.channels` is a JSON list; `services/reports.ALLOWED_CHANNELS` | add `whatsapp` and a sender. |
| Metrics columns | `metrics_daily_user.wa_sent`, `wa_replied`; `usage_daily_tenant.wa_messages`, `wa_cost_inr` | fill from `whatsapp_messages`; usage roll-up already sums them. |
| Webhook dedupe | `webhook_events (source, event_id)` unique | Meta webhook delivery ids. |
| Secrets | app config secret already holds Meta / TURN placeholders (not mapped in this build) | map them in `scripts/render_task_def.py` when enabled. |
| Tags | system tag category `wa_message` (Sent, Delivered, Read, Replied, Awaiting reply, Failed, Opted out) | used by message status colours. |
| Audit | `audit.TEMPLATE_SUBMIT`, `audit.CHAT_VIEWED` action names exist | log template submissions / chat views. |
| Plans | `plans.features` JSON | add `whatsapp` feature gating. |
