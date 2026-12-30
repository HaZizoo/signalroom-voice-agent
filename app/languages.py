"""BCP-47 language tag helpers for multilingual ConversationRelay calls."""

from __future__ import annotations

import re

DEFAULT_LANGUAGE = "en-US"
DEFAULT_LANGUAGE_HINTS = "en-US,de-DE,es-ES,fr-FR"
LANGUAGE_TAG_PATTERN = r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$"

_TAG_RE = re.compile(LANGUAGE_TAG_PATTERN)
_LANGUAGE_NAMES = {
    "en": "English",
    "de": "German",
    "es": "Spanish",
    "fr": "French",
}


def _canonical_language_tag(value: str) -> str | None:
    raw = value.strip().replace("_", "-")
    if not raw or not _TAG_RE.fullmatch(raw):
        return None
    parts = raw.split("-")
    normalized = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 2 and part.isalpha():
            normalized.append(part.upper())
        elif len(part) == 4 and part.isalpha():
            normalized.append(part.title())
        else:
            normalized.append(part)
    return "-".join(normalized)


def normalize_language_tag(value: str | None, *, fallback: str = DEFAULT_LANGUAGE) -> str:
    """Return a canonical BCP-47 tag, or the fallback when omitted/invalid."""

    if not value:
        return fallback
    canonical = _canonical_language_tag(value)
    return canonical if canonical is not None else fallback


def parse_language_hints(raw: str) -> list[str]:
    """Parse and validate comma-separated BCP-47 language hints."""

    tags: list[str] = []
    for piece in raw.split(","):
        candidate = piece.strip()
        if not candidate:
            continue
        canonical = _canonical_language_tag(candidate)
        if canonical is None:
            raise ValueError(
                "CONVERSATION_RELAY_LANGUAGE_HINTS must be comma-separated BCP-47 tags like en-US,de-DE."
            )
        if canonical not in tags:
            tags.append(canonical)
    if not tags:
        raise ValueError("CONVERSATION_RELAY_LANGUAGE_HINTS must contain at least one language tag.")
    return tags


def language_display_name(tag: str) -> str:
    """Human-readable language name for LLM instructions."""

    canonical = normalize_language_tag(tag)
    primary = canonical.split("-", 1)[0].lower()
    return _LANGUAGE_NAMES.get(primary, canonical)
