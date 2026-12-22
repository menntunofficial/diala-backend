"""S3 access (task role credentials in ECS, MinIO/moto locally).

Clients never get public objects: uploads and downloads go through
short-lived pre-signed URLs (``app.utils.presign``). The boto3 client is sync,
so every call runs in a worker thread.
"""
from __future__ import annotations

import asyncio
import io
from functools import lru_cache
from typing import Any, Literal

import boto3
from botocore.config import Config

from app.config import get_settings

Bucket = Literal["recordings", "media", "exports", "releases"]


@lru_cache(maxsize=1)
def _client() -> Any:
    s = get_settings()
    kwargs: dict[str, Any] = {
        "region_name": s.AWS_REGION,
        "config": Config(signature_version="s3v4", retries={"max_attempts": 4, "mode": "standard"},
                         s3={"addressing_style": "path" if s.S3_ENDPOINT_URL else "virtual"}),
    }
    if s.S3_ENDPOINT_URL:
        kwargs["endpoint_url"] = s.S3_ENDPOINT_URL
    return boto3.client("s3", **kwargs)


def reset_client() -> None:
    _client.cache_clear()


def bucket_name(b: Bucket) -> str:
    s = get_settings()
    return {"recordings": s.S3_BUCKET_RECORDINGS, "media": s.S3_BUCKET_MEDIA,
            "exports": s.S3_BUCKET_EXPORTS, "releases": s.S3_BUCKET_RELEASES}[b]


def presign_put(b: Bucket, key: str, content_type: str, expires: int = 900) -> str:
    return _client().generate_presigned_url(
        "put_object", Params={"Bucket": bucket_name(b), "Key": key, "ContentType": content_type},
        ExpiresIn=expires)


def presign_get(b: Bucket, key: str, expires: int = 900, filename: str | None = None) -> str:
    params: dict[str, Any] = {"Bucket": bucket_name(b), "Key": key}
    if filename:
        params["ResponseContentDisposition"] = f'attachment; filename="{filename}"'
    return _client().generate_presigned_url("get_object", Params=params, ExpiresIn=expires)


async def head(b: Bucket, key: str) -> dict[str, Any] | None:
    def _h() -> dict[str, Any] | None:
        try:
            return _client().head_object(Bucket=bucket_name(b), Key=key)
        except _client().exceptions.ClientError as e:  # type: ignore[attr-defined]
            if e.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise
    return await asyncio.to_thread(_h)


async def get_bytes(b: Bucket, key: str) -> bytes:
    def _g() -> bytes:
        return _client().get_object(Bucket=bucket_name(b), Key=key)["Body"].read()
    return await asyncio.to_thread(_g)


async def download_to(b: Bucket, key: str, path: str) -> None:
    await asyncio.to_thread(_client().download_file, bucket_name(b), key, path)


async def put_bytes(b: Bucket, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
    await asyncio.to_thread(_client().put_object, Bucket=bucket_name(b), Key=key, Body=data,
                            ContentType=content_type)


async def upload_file(b: Bucket, key: str, path: str, content_type: str) -> None:
    await asyncio.to_thread(_client().upload_file, path, bucket_name(b), key,
                            ExtraArgs={"ContentType": content_type})


async def put_stream(b: Bucket, key: str, buf: io.BytesIO, content_type: str) -> None:
    buf.seek(0)
    await asyncio.to_thread(_client().upload_fileobj, buf, bucket_name(b), key,
                            ExtraArgs={"ContentType": content_type})


async def delete(b: Bucket, key: str) -> None:
    await asyncio.to_thread(_client().delete_object, Bucket=bucket_name(b), Key=key)


async def delete_prefix(b: Bucket, prefix: str) -> int:
    def _d() -> int:
        c, n = _client(), 0
        paginator = c.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket_name(b), Prefix=prefix):
            objs = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            for i in range(0, len(objs), 1000):
                c.delete_objects(Bucket=bucket_name(b), Delete={"Objects": objs[i:i + 1000], "Quiet": True})
                n += len(objs[i:i + 1000])
        return n
    return await asyncio.to_thread(_d)


async def prefix_size_bytes(b: Bucket, prefix: str) -> int:
    def _s() -> int:
        total = 0
        for page in _client().get_paginator("list_objects_v2").paginate(Bucket=bucket_name(b), Prefix=prefix):
            total += sum(o["Size"] for o in page.get("Contents", []))
        return total
    return await asyncio.to_thread(_s)


async def ping_s3() -> bool:
    await asyncio.to_thread(_client().head_bucket, Bucket=bucket_name("recordings"))
    return True
