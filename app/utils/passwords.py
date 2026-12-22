"""Password hashing (Argon2id, bcrypt-12 fallback), policy and temp passwords."""
from __future__ import annotations

import secrets
import string

try:
    from argon2 import PasswordHasher
    from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
    _ph: PasswordHasher | None = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)
except Exception:  # pragma: no cover - argon2 unavailable
    _ph = None
import bcrypt

# Most common passwords (subset of public breach top-lists) + obvious local ones.
COMMON_PASSWORDS = {
    "12345678", "123456789", "1234567890", "password", "password1", "password123", "qwerty123",
    "qwertyuiop", "11111111", "00000000", "abc12345", "iloveyou", "admin123", "welcome1",
    "welcome123", "letmein1", "sunshine1", "football1", "princess1", "1q2w3e4r", "1qaz2wsx",
    "baseball1", "dragon123", "monkey123", "trustno1", "passw0rd", "p@ssw0rd", "p@ssword1",
    "changeme", "changeme1", "default1", "india123", "india@123", "admin@123", "diala123",
    "diala@123", "telecaller", "password@1", "pass@123", "test1234", "computer1", "88888888",
    "12341234", "87654321", "asdfghjk", "zxcvbnm1", "qwerty12", "abcd1234", "superman1",
}
MIN_LENGTH = 8


class WeakPassword(ValueError):
    pass


def validate_policy(pw: str) -> None:
    if len(pw) < MIN_LENGTH:
        raise WeakPassword(f"Password must be at least {MIN_LENGTH} characters")
    if len(pw) > 128:
        raise WeakPassword("Password is too long")
    if pw.lower() in COMMON_PASSWORDS:
        raise WeakPassword("Password is too common")
    if len(set(pw)) < 4:
        raise WeakPassword("Password is too simple")


def hash_password(pw: str) -> str:
    if _ph is not None:
        return _ph.hash(pw)
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt(rounds=12)).decode()


def verify_password(pw: str, hashed: str | None) -> bool:
    if not hashed:
        return False
    if hashed.startswith("$argon2") and _ph is not None:
        try:
            return _ph.verify(hashed, pw)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False
    try:
        return bcrypt.checkpw(pw.encode(), hashed.encode())
    except ValueError:
        return False


def needs_rehash(hashed: str) -> bool:
    return bool(_ph and hashed.startswith("$argon2") and _ph.check_needs_rehash(hashed))


_DUMMY = None


def dummy_verify() -> None:
    """Spend the same time as a real verify (user enumeration defence)."""
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password("dummy-password-for-timing")
    verify_password("not-the-password", _DUMMY)


def generate_temp_password(length: int = 14) -> str:
    alphabet = string.ascii_letters + string.digits + "@#%+=!"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw)
                and any(c.isdigit() for c in pw) and any(c in "@#%+=!" for c in pw)):
            return pw
