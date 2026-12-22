# Diala backend

Multi-tenant B2B SaaS backend for telecalling teams (Menntun Technologies Private Limited).
FastAPI · Python 3.11 · PostgreSQL 17 with row-level security · Redis · arq · APScheduler · S3 · SNS ·
CloudWatch · Diala AI (Gemini, server-side only).

## Run locally
```bash
cp .env.example .env            # fill the FILL_ME values (local values are fine)
docker compose -f docker-compose.local.yml up --build
docker compose -f docker-compose.local.yml exec api python -m app.cli.migrate
docker compose -f docker-compose.local.yml exec api python -m app.cli.seed_reference_data
docker compose -f docker-compose.local.yml exec api python -m app.cli.create_super_admin
open http://localhost:8000/docs
```

## Tests
```bash
python3.11 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
# needs Postgres (role with CREATEROLE, db diala_test) and Redis; see .env.test
python -m pytest -q
OPENAPI_RECORD_EXAMPLES=1 python -m pytest -q   # re-records the real request/response examples
python scripts/gen_api_docs.py                    # refreshes docs/openapi.json + frontend endpoint references
```

## Layout
| Path | What |
|---|---|
| `app/main.py` | app factory, routers, middleware order, OpenAPI |
| `app/routes/` | HTTP routes (`/api/v1/auth`, `/admin`, `/org`, `/app`, `/webhooks`, health) |
| `app/services/` | business logic (ingestion, metrics, dashboards, AI pipeline, reports, billing, retention…) |
| `app/models_*.py`, `migrations/` | SQLAlchemy models, Alembic (RLS policies, roles, seeds) |
| `app/bootstrap/` | leader locks, scheduler, in-process arq worker, S3 |
| `app/workers/` | background jobs and cron entry points |
| `app/cli/` | `migrate`, `create_super_admin`, `seed_reference_data`, `ops`, `ai_eval` |
| `docs/` | deploy, runbook, metrics, WhatsApp readiness, frontend handoffs, `openapi.json` |

## Docs
- `docs/DEPLOY_AWS.md`: ECS/RDS/ElastiCache/S3/SNS/Secrets Manager setup and the GitHub Actions deploy.
- `docs/RUNBOOK.md`: alerts and what to do; `python -m app.cli.ops ...` commands.
- `docs/METRICS.md`: every metric and colour threshold.
- `docs/FRONTEND_AUTH_FLOWS.md`, `FRONTEND_ANDROID_APP_API.md`, `FRONTEND_DASHBOARD_API.md`,
  `FRONTEND_SUPER_ADMIN_API.md`: handoffs for the app, dashboard and console builders.
- `docs/WHATSAPP_READINESS.md`: what exists for WhatsApp (tables only; `WHATSAPP_ENABLED=false`).
