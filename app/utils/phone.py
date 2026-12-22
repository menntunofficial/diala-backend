"""E.164 normalisation (default country India, +91)."""
from __future__ import annotations

import re

import phonenumbers

DEFAULT_REGION = "IN"


class InvalidPhone(ValueError):
    pass


def normalize(raw: str | None, region: str = DEFAULT_REGION) -> str:
    """Return E.164 or raise InvalidPhone."""
    if raw is None:
        raise InvalidPhone("empty")
    s = str(raw).strip()
    if s.endswith(".0"):  # excel numeric cells
        s = s[:-2]
    s = re.sub(r"[^\d+]", "", s)
    if not s:
        raise InvalidPhone("empty")
    if s.startswith("00"):
        s = "+" + s[2:]
    # Indian numbers written with trunk 0 or bare 91 prefix
    if not s.startswith("+"):
        if len(s) == 11 and s.startswith("0"):
            s = s[1:]
        if len(s) == 12 and s.startswith("91"):
            s = "+" + s
    try:
        num = phonenumbers.parse(s, region)
    except phonenumbers.NumberParseException as exc:
        raise InvalidPhone(str(exc)) from exc
    if not phonenumbers.is_possible_number(num) or not phonenumbers.is_valid_number(num):
        raise InvalidPhone(f"invalid number {raw!r}")
    return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)


def try_normalize(raw: str | None, region: str = DEFAULT_REGION) -> str | None:
    try:
        return normalize(raw, region)
    except InvalidPhone:
        return None


def mask(e164: str | None) -> str:
    if not e164:
        return ""
    return e164[:3] + "*" * max(len(e164) - 7, 0) + e164[-4:]


def digits_tail(e164: str, n: int = 10) -> str:
    return re.sub(r"\D", "", e164)[-n:]
