"""Application-level encryption (AES-256-GCM) and token hashing.

The 32-byte key is derived from ``ENCRYPTION_KEY`` with HKDF-SHA256, so the
secret can be any length/format. Ciphertext format: ``v1:`` + base64(nonce|ct).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from functools import lru_cache

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.config import get_settings


@lru_cache(maxsize=4)
def _key(purpose: str = "diala-app-encryption") -> bytes:
    secret = get_settings().ENCRYPTION_KEY.encode()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"diala-hkdf-salt-v1",
                info=purpose.encode()).derive(secret)


def encrypt(plaintext: str) -> str:
    nonce = os.urandom(12)
    ct = AESGCM(_key()).encrypt(nonce, plaintext.encode(), b"diala")
    return "v1:" + base64.b64encode(nonce + ct).decode()


def decrypt(token: str) -> str:
    if not token.startswith("v1:"):
        raise ValueError("unknown ciphertext version")
    raw = base64.b64decode(token[3:])
    return AESGCM(_key()).decrypt(raw[:12], raw[12:], b"diala").decode()


def hash_token(token: str) -> str:
    """Keyed SHA-256 for refresh tokens / API keys (lookup by hash)."""
    return hmac.new(_key("diala-token-hash"), token.encode(), hashlib.sha256).hexdigest()


def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def constant_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
