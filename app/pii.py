"""Caller PII helpers: opaque handles, log masking, and phone redaction."""

from __future__ import annotations

import hashlib
import hmac
import re

from app.config import E164_PATTERN

DEFAULT_CALLER_HASH_SALT = "signalroom-dev-caller-salt"
CALLER_HANDLE_HEX_LENGTH = 10
REDACTED_PHONE = "[redacted-phone]"

# E.164 numbers embedded in free text, without consuming adjacent digits.
_PHONE_IN_TEXT_PATTERN = re.compile(r"(?<!\w)\+[1-9][0-9]{7,14}(?!\d)")


def tokenize_caller_id(raw_caller: str, salt: str) -> str:
    """Return a deterministic opaque handle for a caller identifier.

    The same caller and salt always produce the same handle; a different salt
    produces a different handle. No part of the raw identifier is retained.
    """

    identifier = (raw_caller or "").strip().lower()
    effective_salt = (salt or "").strip() or DEFAULT_CALLER_HASH_SALT
    digest = hmac.new(
        effective_salt.encode("utf-8"),
        identifier.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"caller_{digest[:CALLER_HANDLE_HEX_LENGTH]}"


def mask_phone_for_log(raw_caller: str) -> str:
    """Mask an E.164 caller number for logs while preserving client identities."""

    value = (raw_caller or "").strip()
    if not value:
        return "unknown"
    if value.startswith("client:"):
        return value
    if E164_PATTERN.fullmatch(value):
        return f"{value[:5]}***{value[-4:]}"
    return redact_phone_numbers(value)


def redact_phone_numbers(text: str) -> str:
    """Scrub accidental E.164 phone numbers from free text."""

    if not text:
        return text
    return _PHONE_IN_TEXT_PATTERN.sub(REDACTED_PHONE, text)
