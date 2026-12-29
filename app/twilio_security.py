"""Twilio request signature validation for HTTP webhooks and the voice WebSocket."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import Request
from twilio.request_validator import RequestValidator

from app.config import Settings

logger = logging.getLogger(__name__)


def signature_validation_enabled(settings: Settings) -> bool:
    """Signatures are skipped in mock mode or when validation is turned off."""

    return (not settings.twilio_mock_mode) and bool(settings.twilio_validate_signatures)


def public_request_url(settings: Settings, request: Request) -> str:
    """Rebuild the full public HTTPS URL Twilio signed for this request."""

    base = settings.public_http_base
    path = request.url.path or "/"
    if not path.startswith("/"):
        path = f"/{path}"
    query = request.url.query
    url = f"{base}{path}"
    if query:
        url = f"{url}?{query}"
    return url


def is_valid_twilio_signature(
    settings: Settings,
    url: str,
    params: Mapping[str, Any] | None,
    signature: str | None,
    *,
    validator: RequestValidator | None = None,
) -> bool:
    """Validate `X-Twilio-Signature` with the Twilio SDK RequestValidator.

    Returns True when validation is bypassed (mock mode or disabled).
    """

    if not signature_validation_enabled(settings):
        return True
    token = settings.twilio_auth_token.get_secret_value()
    if not token or not signature:
        return False
    normalized_params = {str(key): str(value) for key, value in (params or {}).items()}
    checker = validator or RequestValidator(token)
    try:
        return bool(checker.validate(url, normalized_params, signature))
    except Exception:
        logger.warning("Twilio signature validation raised", exc_info=True)
        return False
