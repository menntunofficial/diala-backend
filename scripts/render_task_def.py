"""Render the ECS task definition for the Diala API from environment
variables (GitHub repository variables / stack outputs). Fails with a clear
message listing every missing value.

    IMAGE=...:sha python scripts/render_task_def.py > taskdef.json
"""
from __future__ import annotations

import json
import os
import sys

REQUIRED = [
    "IMAGE", "AWS_REGION", "TASK_FAMILY", "TASK_EXECUTION_ROLE_ARN", "TASK_ROLE_ARN", "LOG_GROUP",
    "DB_HOST", "DB_NAME", "REDIS_HOST", "S3_BUCKET_RECORDINGS", "S3_BUCKET_MEDIA", "S3_BUCKET_EXPORTS",
    "S3_BUCKET_RELEASES", "DB_SECRET_ARN", "REDIS_SECRET_ARN", "JWT_SECRET_ARN", "ENCRYPTION_SECRET_ARN",
    "APP_CONFIG_SECRET_ARN", "API_BASE_URL",
]
OPTIONAL_ENV = {
    "DB_PORT": "5432", "REDIS_PORT": "6379", "APP_ENV": "production", "WHATSAPP_ENABLED": "false",
    "SNS_TOPIC_ERRORS": "", "SNS_TOPIC_BILLING": "", "SNS_TOPIC_TENANTS": "", "SNS_TOPIC_DEVICES": "",
    "SNS_TOPIC_DAILY_DIGEST": "", "CORS_ORIGINS": "", "DASHBOARD_BASE_URL": "", "MIN_ANDROID_APP_VERSION": "1",
    "DB_POOL_SIZE": "3", "DB_MAX_OVERFLOW": "2", "DB_POOL_TIMEOUT": "10", "DB_POOL_RECYCLE": "1800",
    "REDIS_MAX_CONNECTIONS": "30", "USD_INR_RATE": "88", "AI_MONTHLY_MINUTES_CAP": "2500",
    "GEMINI_TIMEOUT_SECONDS": "120", "TASK_CPU": "512", "TASK_MEMORY": "1024",
}


def main() -> int:
    missing = [k for k in REQUIRED if not os.environ.get(k)]
    if missing:
        print("ERROR: missing deploy configuration (set them as GitHub repository variables from the "
              "CloudFormation stack Outputs; see docs/DEPLOY_AWS.md):\n  " + "\n  ".join(missing), file=sys.stderr)
        return 2
    e = {k: os.environ.get(k) or v for k, v in OPTIONAL_ENV.items()}
    cpu, mem = e.pop("TASK_CPU"), e.pop("TASK_MEMORY")
    env = {
        "APP_VERSION": os.environ.get("APP_VERSION", "unknown"), "AWS_REGION": os.environ["AWS_REGION"],
        "DB_HOST": os.environ["DB_HOST"], "DB_NAME": os.environ["DB_NAME"], "DB_SSLMODE": "require",
        "REDIS_HOST": os.environ["REDIS_HOST"], "REDIS_TLS": "true", "API_BASE_URL": os.environ["API_BASE_URL"],
        "S3_BUCKET_RECORDINGS": os.environ["S3_BUCKET_RECORDINGS"], "S3_BUCKET_MEDIA": os.environ["S3_BUCKET_MEDIA"],
        "S3_BUCKET_EXPORTS": os.environ["S3_BUCKET_EXPORTS"], "S3_BUCKET_RELEASES": os.environ["S3_BUCKET_RELEASES"],
        "RUN_MIGRATIONS_ON_STARTUP": "false", "ENABLE_BACKGROUND": "true", "ECS_TASK_CPU_UNITS": cpu,
        **e,
    }
    db, rd, jwt, enc, app = (os.environ[k] for k in ("DB_SECRET_ARN", "REDIS_SECRET_ARN", "JWT_SECRET_ARN",
                                                     "ENCRYPTION_SECRET_ARN", "APP_CONFIG_SECRET_ARN"))
    secrets = [
        {"name": "DB_USER", "valueFrom": f"{db}:username::"},
        {"name": "DB_PASSWORD", "valueFrom": f"{db}:password::"},
        {"name": "REDIS_AUTH_TOKEN", "valueFrom": f"{rd}:password::"},
        {"name": "JWT_SECRET", "valueFrom": f"{jwt}:JWT_SECRET::"},
        {"name": "ENCRYPTION_KEY", "valueFrom": f"{enc}:ENCRYPTION_KEY::"},
        # only these three keys of the app config secret are mapped (Meta / TURN keys are for later builds)
        {"name": "SUPER_ADMIN_EMAIL", "valueFrom": f"{app}:SUPER_ADMIN_EMAIL::"},
        {"name": "SUPER_ADMIN_INITIAL_PASSWORD", "valueFrom": f"{app}:SUPER_ADMIN_INITIAL_PASSWORD::"},
        {"name": "GEMINI_API_KEY", "valueFrom": f"{app}:GEMINI_API_KEY::"},
    ]
    td = {
        "family": os.environ["TASK_FAMILY"], "networkMode": "awsvpc", "requiresCompatibilities": ["FARGATE"],
        "cpu": cpu, "memory": mem, "executionRoleArn": os.environ["TASK_EXECUTION_ROLE_ARN"],
        "taskRoleArn": os.environ["TASK_ROLE_ARN"],
        "runtimePlatform": {"operatingSystemFamily": "LINUX", "cpuArchitecture": "X86_64"},
        "containerDefinitions": [{
            "name": "api", "image": os.environ["IMAGE"], "essential": True,
            "portMappings": [{"containerPort": 8000, "protocol": "tcp"}],
            "environment": [{"name": k, "value": str(v)} for k, v in sorted(env.items()) if v != ""],
            "secrets": secrets, "stopTimeout": 30,
            "healthCheck": {"command": ["CMD-SHELL", "python -c \"import urllib.request,sys; sys.exit(0 if "
                                        "urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=2).status==200"
                                        " else 1)\""], "interval": 30, "timeout": 5, "retries": 3, "startPeriod": 30},
            "logConfiguration": {"logDriver": "awslogs", "options": {
                "awslogs-group": os.environ["LOG_GROUP"], "awslogs-region": os.environ["AWS_REGION"],
                "awslogs-stream-prefix": "api"}},
            "ulimits": [{"name": "nofile", "softLimit": 65536, "hardLimit": 65536}],
        }],
    }
    json.dump(td, sys.stdout, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
