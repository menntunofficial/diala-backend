# Deploying Diala on AWS (ap-south-1)

All infrastructure already exists (CloudFormation stack). The pipeline never creates VPCs, databases,
caches, buckets, topics, roles or secrets. It builds the image, registers a task definition, runs migrations
as a one-off Fargate task and creates/updates the ECS service.

## 1. Before the first deploy (owner)

1. **Secrets Manager → app config secret** must contain every key the task definition maps, or ECS cannot
   start the task. Add each key (the value may be `FILL_ME` for now):
   - `SUPER_ADMIN_EMAIL`
   - `SUPER_ADMIN_INITIAL_PASSWORD` (8+ chars, not a common password)
   - `GEMINI_API_KEY` (paid-tier Gemini Developer API key; `FILL_ME` = Diala AI off, calls are marked
     `ai_status = skipped_no_key`)
   The secret's other keys (Meta, TURN placeholders) are not mapped by this build.
2. RDS master secret (`username`, `password`), Redis auth secret (`password`), JWT secret (`JWT_SECRET`) and
   encryption secret (`ENCRYPTION_KEY`) exist from the stack.
3. Set `EnableLoadBalancer = true` on the stack (adds the ALB outputs). Add an HTTPS listener/certificate when
   the domain is ready. Until then the deploy job stops with a clear "missing repository variables" message.
4. **GitHub repository secrets** (Settings → Secrets and variables → Actions → Secrets):
   `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` of the least-privilege deploy user.
5. **GitHub repository variables** (same page → Variables), copied from the stack Outputs:

| Variable | Example | Notes |
|---|---|---|
| `AWS_REGION` | `ap-south-1` | |
| `ECR_REPOSITORY` | `diala-api` | |
| `ECS_CLUSTER` | `diala-cluster` | |
| `ECS_SERVICE` / `TASK_FAMILY` | `diala-api` | names the pipeline uses |
| `TASK_EXECUTION_ROLE_ARN`, `TASK_ROLE_ARN` | `arn:aws:iam::…` | |
| `LOG_GROUP` | `/ecs/diala-api` | |
| `PUBLIC_SUBNET_IDS` | `subnet-aaa,subnet-bbb` | comma separated, no spaces |
| `APP_SECURITY_GROUP_ID` | `sg-…` | |
| `TARGET_GROUP_ARN` | `arn:aws:elasticloadbalancing:…` | port 8000, health check `/healthz` |
| `API_BASE_URL` | `https://api.example.in` or `http://<alb-dns>` | used in lead-capture URLs and smoke test |
| `DB_HOST`, `DB_PORT`, `DB_NAME` | `…rds.amazonaws.com`, `5432`, `diala` | |
| `REDIS_HOST`, `REDIS_PORT` | `…cache.amazonaws.com`, `6379` | TLS + AUTH (`rediss://`) |
| `S3_BUCKET_RECORDINGS`, `S3_BUCKET_MEDIA`, `S3_BUCKET_EXPORTS`, `S3_BUCKET_RELEASES` | | |
| `SNS_TOPIC_ERRORS`, `SNS_TOPIC_BILLING`, `SNS_TOPIC_TENANTS`, `SNS_TOPIC_DEVICES`, `SNS_TOPIC_DAILY_DIGEST` | topic ARNs | |
| `DB_SECRET_ARN`, `REDIS_SECRET_ARN`, `JWT_SECRET_ARN`, `ENCRYPTION_SECRET_ARN`, `APP_CONFIG_SECRET_ARN` | secret ARNs | values are injected by ECS at runtime; GitHub never sees them |
| `CORS_ORIGINS` | `https://app.example.in` | dashboard origins |
| `DASHBOARD_BASE_URL` | `https://app.example.in` | links inside reports |
| `MIN_ANDROID_APP_VERSION` | `1` | floor; app releases can raise it |
| `TASK_CPU`, `TASK_MEMORY` (optional) | `512`, `1024` | see Scaling |

## 2. First deploy
Push to `main` (or run the workflow manually). Jobs:
1. **test**: PostgreSQL 17 + Redis 7 service containers, full pytest suite (Gemini is mocked).
2. **deploy**: check variables → build & push `diala-api:<git sha>` → register task definition
   (`scripts/render_task_def.py`: Fargate 0.5 vCPU / 1 GB, execution + task role, `awslogs`, every secret
   mapped from its ARN, plain env vars for identifiers) → **migrations** as a one-off task
   (`python -m app.cli.migrate`, advisory-locked, each migration in one transaction with `lock_timeout=5s`,
   `statement_timeout=60s`); the deploy stops if it exits non-zero → create the service on the first run
   (2 tasks, public subnets with public IP, app security group, the existing target group, deployment
   circuit breaker with rollback) or update it → wait for `services-stable` → auto-scaling → smoke test.

Then create the first super admin (one-off task, see §5) and sign in: forced password change + 2FA setup.

## 3. Rollback
- Automatic: the deployment circuit breaker rolls back to the previous task definition if new tasks fail
  health checks.
- Manual: `aws ecs update-service --cluster diala-cluster --service diala-api --task-definition diala-api:<previous revision>`.
- Database: migrations are additive in normal releases; to undo the latest one run the one-off task with
  `python -m app.cli.migrate downgrade -1` (only when the previous image does not need the new schema).

## 4. Scaling
- Workers per task come from the **container cgroup CPU limit**: 0.5 vCPU → 2 gunicorn workers, 1 vCPU → 3,
  2 vCPU → 5 (`GUNICORN_WORKERS` overrides).
- DB pool: per worker `DB_POOL_SIZE=3` + `DB_MAX_OVERFLOW=2` → 10 tasks × 2 workers × 5 = **100** connections
  at full scale-out. Keep `replicas × workers × (pool + overflow)` well under the instance's
  `max_connections` (a db.t4g.micro has ~80–110). Lower the pool or add RDS Proxy before scaling beyond.
  The app works unchanged behind RDS Proxy (point `DB_HOST` at the proxy).
- Auto-scaling 2–10 tasks on 60 % CPU: the workflow tries to register it. If the deploy user lacks
  `application-autoscaling:*` it prints a warning; run once as an admin:
  ```
  aws application-autoscaling register-scalable-target --service-namespace ecs \
    --scalable-dimension ecs:service:DesiredCount --resource-id service/diala-cluster/diala-api \
    --min-capacity 2 --max-capacity 10
  aws application-autoscaling put-scaling-policy --service-namespace ecs \
    --scalable-dimension ecs:service:DesiredCount --resource-id service/diala-cluster/diala-api \
    --policy-name diala-cpu-60 --policy-type TargetTrackingScaling \
    --target-tracking-scaling-policy-configuration '{"TargetValue":60.0,"PredefinedMetricSpecification":{"PredefinedMetricType":"ECSServiceAverageCPUUtilization"},"ScaleOutCooldown":60,"ScaleInCooldown":300}'
  ```
- **When to move to 1 vCPU / 2 GB** (`TASK_CPU=1024`, `TASK_MEMORY=2048`): when tasks sit above ~70 % memory
  (CloudWatch `MemoryUtilization`), when Diala AI is on for many telecallers (ffmpeg + audio buffers in the
  in-process worker), when PDF/export jobs are frequent, or when tasks routinely scale past 4. Memory budget
  at 0.5 vCPU / 1 GB: 2 workers × ~180 MB + one ffmpeg/WeasyPrint job ~250 MB; `MALLOC_ARENA_MAX=2` keeps
  fragmentation down.

## 5. One-off commands (Fargate run-task with a command override)
```
NET="awsvpcConfiguration={subnets=[subnet-aaa,subnet-bbb],securityGroups=[sg-xxx],assignPublicIp=ENABLED}"
run() {  # usage: run python -m app.cli.create_super_admin
  aws ecs run-task --cluster diala-cluster --launch-type FARGATE --task-definition diala-api \
    --network-configuration "$NET" \
    --overrides "{\"containerOverrides\":[{\"name\":\"api\",\"command\":$(printf '%s\n' "$@" | jq -R . | jq -s -c .)}]}"
}
run python -m app.cli.create_super_admin                                   # first super admin from the secret
run python -m app.cli.create_super_admin --email ops2@menntun.in --name "Ops Two"   # prints a temp password
run python -m app.cli.seed_reference_data
run python -m app.cli.ai_eval --dir /tmp/samples --configs call_analysis,call_analysis_deep
run python -m app.cli.ops queue-status
```
Output goes to the `/ecs/diala-api` log group (stream prefix `api`). For `ai_eval`, the sample calls have to be
inside the container (bake a small eval image, or run it locally with a paid key; nothing is written to the
database). Temporary passwords printed by `create_super_admin --email` appear in the logs: share and rotate
promptly, or run that one locally against the database through a bastion instead.

## 6. Local development
`docker compose -f docker-compose.local.yml up --build` starts PostgreSQL 17, Redis 7, MinIO (+ buckets),
runs migrations, the API on :8000 and a background worker. No AWS access needed. Tests: `pip install -r
requirements-dev.txt && pytest` (needs local Postgres/Redis; see `.env.test`).
