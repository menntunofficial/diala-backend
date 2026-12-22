"""Gunicorn config sized from the container's cgroup CPU limit (not host cores).

Fargate 0.5 vCPU -> 2 workers, 1 vCPU -> 3, 2 vCPU -> 5 (2*cpu+1, min 2, max 8).
GUNICORN_WORKERS overrides. Async uvicorn workers, threads=1.
"""
import math
import os


def _cgroup_cpus() -> float | None:
    # cgroup v2
    try:
        with open("/sys/fs/cgroup/cpu.max") as f:
            quota, period = f.read().split()
            if quota != "max":
                return int(quota) / int(period)
    except (OSError, ValueError):
        pass
    # cgroup v1
    try:
        with open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us") as fq, open("/sys/fs/cgroup/cpu/cpu.cfs_period_us") as fp:
            quota, period = int(fq.read()), int(fp.read())
            if quota > 0:
                return quota / period
    except (OSError, ValueError):
        pass
    # ECS metadata fallback (task-level CPU units)
    units = os.environ.get("ECS_TASK_CPU_UNITS")
    if units and units.isdigit():
        return int(units) / 1024
    return None


def compute_workers() -> int:
    override = os.environ.get("GUNICORN_WORKERS")
    if override and override.isdigit() and int(override) > 0:
        return int(override)
    cpus = _cgroup_cpus() or float(os.cpu_count() or 1)
    return max(2, min(8, int(math.ceil(cpus)) * 2 + 1 if cpus >= 1 else 2))


bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
workers = compute_workers()
worker_class = "uvicorn.workers.UvicornWorker"
threads = 1
timeout = 75            # > request timeout (60 s)
graceful_timeout = 30
keepalive = 75          # > ALB idle timeout (60 s) to avoid 502s
max_requests = 5000
max_requests_jitter = 500
accesslog = None        # the app writes structured access logs
errorlog = "-"
loglevel = os.environ.get("LOG_LEVEL", "info")
forwarded_allow_ips = "*"
proxy_allow_ips = "*"
preload_app = False     # each worker builds its own pools / event loop
