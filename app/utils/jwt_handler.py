"""JWT access tokens (HS256, 15 min)."""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import jwt

from app.config import get_settings
from app.utils.time import utcnow

ALGO = "HS256"
ISSUER = "diala"


class TokenError(Exception):
    pass


def create_access_token(*, user_id: uuid.UUID, tenant_id: uuid.UUID | None, role: str, client: str,
                        device_id: str | None = None, must_change_password: bool = False,
                        mfa: bool = False, sub_role: str | None = None, ttl_min: int | None = None) -> str:
    s = get_settings()
    now = utcnow()
    payload: dict[str, Any] = {
        "iss": ISSUER, "sub": str(user_id), "tid": str(tenant_id) if tenant_id else None,
        "role": role, "cl": client, "dev": device_id, "mcp": must_change_password, "mfa": mfa,
        "sr": sub_role, "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl_min or s.JWT_ACCESS_TTL_MIN)).timestamp()),
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(payload, s.JWT_SECRET, algorithm=ALGO)


def decode_access_token(token: str) -> dict[str, Any]:
    try:
        return jwt.decode(token, get_settings().JWT_SECRET, algorithms=[ALGO], issuer=ISSUER,
                          options={"require": ["exp", "sub", "iat"]})
    except jwt.ExpiredSignatureError as exc:
        raise TokenError("token_expired") from exc
    except jwt.PyJWTError as exc:
        raise TokenError("invalid_token") from exc
