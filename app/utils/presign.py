"""Pre-signed URL helpers (15-minute, single object, never public)."""
from __future__ import annotations

import re
import uuid
from datetime import datetime

from app.bootstrap import s3_storage

URL_TTL_SECONDS = 900
_SAFE = re.compile(r"[^A-Za-z0-9._-]")


def safe_name(name: str) -> str:
    return _SAFE.sub("_", name)[-120:] or "file"


def recording_key(tenant_id: uuid.UUID, user_id: uuid.UUID, call_id: uuid.UUID, ext: str,
                  started_at: datetime) -> str:
    # unique per upload so two files claimed for the same call never overwrite each other
    return (f"t/{tenant_id}/rec/{started_at:%Y/%m/%d}/{user_id}/{call_id}-{uuid.uuid4().hex[:8]}."
            f"{safe_name(ext.lstrip('.')) or 'm4a'}")


def tenant_prefix(tenant_id: uuid.UUID) -> str:
    return f"t/{tenant_id}/"


def upload_url(bucket: s3_storage.Bucket, key: str, content_type: str) -> dict:
    return {"url": s3_storage.presign_put(bucket, key, content_type, URL_TTL_SECONDS), "method": "PUT",
            "headers": {"Content-Type": content_type}, "s3_key": key, "expires_in": URL_TTL_SECONDS}


def download_url(bucket: s3_storage.Bucket, key: str, filename: str | None = None) -> dict:
    return {"url": s3_storage.presign_get(bucket, key, URL_TTL_SECONDS, filename), "expires_in": URL_TTL_SECONDS}
