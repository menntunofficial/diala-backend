"""Structured JSON logging for CloudWatch + embedded-metric-format helpers.

* One JSON object per line on stdout (the ``awslogs`` driver ships it).
* ``request_id``, ``tenant_id``, ``user_id`` come from context variables.
* PII scrubbing: phone numbers, e-mails, bearer tokens, passwords, OTPs and
  pre-signed URL signatures are masked before the line is written.
* ``emit_metric`` prints a CloudWatch EMF document so custom metrics are
  created from logs without extra API calls.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import time
import traceback
from typing import Any

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
tenant_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("tenant_id", default=None)
user_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("user_id", default=None)

_SCRUBBERS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9\-_\.=]+"), "Bearer [REDACTED]"),
    (re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+(\.[A-Za-z0-9_\-]+)?"), "[JWT]"),
    (re.compile(r"(?i)\"?(password|passwd|otp|totp|token|secret|api_key|refresh_token|access_token|code)\"?\s*[:=]\s*\"?[^\s\",}]+"),
     r"\1=[REDACTED]"),
    (re.compile(r"(?i)(X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token)=[^&\s\"]+"), r"\1=[REDACTED]"),
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[EMAIL]"),
    (re.compile(r"(?<![\w])\+?\d[\d \-]{8,}\d(?![\w])"), "[PHONE]"),
]


def scrub(text: str) -> str:
    for pat, repl in _SCRUBBERS:
        text = pat.sub(repl, text)
    return text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "message": scrub(record.getMessage()),
            "request_id": request_id_var.get(),
            "tenant_id": tenant_id_var.get(),
            "user_id": user_id_var.get(),
        }
        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, dict):
            payload.update({k: (scrub(v) if isinstance(v, str) else v) for k, v in extra.items()})
        if record.exc_info:
            etype, evalue, _ = record.exc_info
            payload["exception_type"] = etype.__name__ if etype else None
            payload["exception"] = scrub(str(evalue))
            payload["stack_trace"] = scrub("".join(traceback.format_exception(*record.exc_info)))
        return json.dumps(payload, default=str, ensure_ascii=False)


_configured = False


def configure_logging(level: str = "INFO") -> None:
    global _configured
    if _configured:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for noisy in ("botocore", "boto3", "urllib3", "s3transfer", "asyncio", "apscheduler.executors.default",
                  "httpx", "google_genai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "gunicorn.error", "gunicorn.access", "arq"):
        lg = logging.getLogger(name)
        lg.handlers[:] = []
        lg.propagate = True
    _configured = True


def log_extra(**fields: Any) -> dict[str, Any]:
    return {"extra_fields": fields}


def emit_metric(name: str, value: float, unit: str = "Count", **dimensions: str) -> None:
    """Print a CloudWatch Embedded Metric Format record (namespace Diala)."""
    dims = {k: str(v) for k, v in dimensions.items() if v is not None}
    doc = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": "Diala",
                "Dimensions": [list(dims.keys())] if dims else [[]],
                "Metrics": [{"Name": name, "Unit": unit}],
            }],
        },
        name: value,
        **dims,
    }
    sys.stdout.write(json.dumps(doc) + "\n")
    sys.stdout.flush()
