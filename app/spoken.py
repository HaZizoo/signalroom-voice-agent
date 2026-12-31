"""Spoken-form sanitization: TTS cleanup, number words, and spoken service names."""

from __future__ import annotations

import re

from app.pii import redact_phone_numbers
from app.services_registry import SPOKEN_SERVICE_NAMES, spoken_service_name

__all__ = [
    "SPOKEN_SERVICE_NAMES",
    "service_spoken_form",
    "sanitize_spoken",
    "split_spoken_sentences",
]


def service_spoken_form(service_name: str, *, capitalize: bool = False) -> str:
    return spoken_service_name(service_name, capitalize=capitalize)


_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u20E3]+")
_SENTENCE_END_RE = re.compile(r"[.!?]+(?=\s|$)")
# Unicode-aware \w keeps non-ASCII Latin letters (ä/ö/ü/ß, á/é/í/ó/ú/ñ) intact.
_DISALLOWED_SPOKEN_RE = re.compile(r"[^\w\s.,?!'’]", re.UNICODE)

_ONES = {
    0: "zero", 1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six",
    7: "seven", 8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve",
    13: "thirteen", 14: "fourteen", 15: "fifteen", 16: "sixteen", 17: "seventeen",
    18: "eighteen", 19: "nineteen",
}
_TENS = {
    2: "twenty", 3: "thirty", 4: "forty", 5: "fifty",
    6: "sixty", 7: "seventy", 8: "eighty", 9: "ninety",
}


def _below_hundred(number: int) -> str:
    if number < 20:
        return _ONES[number]
    tens, ones = divmod(number, 10)
    return _TENS[tens] if ones == 0 else f"{_TENS[tens]} {_ONES[ones]}"


def _number_to_words(value: str) -> str:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return value
    if number < 0 or number > 9999:
        return " ".join(value)
    if number == 0:
        return "zero"
    thousands, remainder = divmod(number, 1000)
    hundreds, remainder = divmod(remainder, 100)
    parts: list[str] = []
    if thousands:
        parts.extend([_below_hundred(thousands), "thousand"])
    if hundreds:
        parts.extend([_ONES[hundreds], "hundred"])
    if remainder:
        parts.append(_below_hundred(remainder))
    return " ".join(parts)


def sanitize_spoken(text: str) -> str:
    """Turn model text into plain spoken English with no markdown, emojis, or raw symbols."""

    if not text:
        return ""

    # Never let a raw E.164 caller or handoff number reach TTS.
    cleaned = redact_phone_numbers(text)
    cleaned = re.sub(r"```.*?```", " ", cleaned, flags=re.S)
    cleaned = re.sub(r"`([^`]*)`", r"\1", cleaned)
    cleaned = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"https?://\S+|www\.\S+", " ", cleaned, flags=re.I)
    cleaned = _EMOJI_RE.sub("", cleaned)
    cleaned = re.sub(r"(?m)^\s{0,3}(?:#{1,6}\s+|[-*+•>]\s+|\d+[.)]\s+)", "", cleaned)
    cleaned = cleaned.replace("•", " ")
    cleaned = re.sub(r"[*_`~#>|]+", " ", cleaned)

    for service_name, spoken in SPOKEN_SERVICE_NAMES.items():
        cleaned = re.sub(
            rf"(?<![A-Za-z0-9-]){re.escape(service_name)}(?![A-Za-z0-9-])",
            spoken,
            cleaned,
            flags=re.I,
        )

    cleaned = re.sub(r"\bv(\d+(?:\.\d+)+)\b", lambda m: "version " + m.group(1).replace(".", " point "), cleaned)
    cleaned = re.sub(r"(?<=\d),(?=\d{3}\b)", "", cleaned)
    cleaned = re.sub(r"\b(\d+(?:\.\d+)?)\s*ms\b", r"\1 milliseconds", cleaned, flags=re.I)
    cleaned = re.sub(r"\b(\d+(?:\.\d+)?)\s*s\b", r"\1 seconds", cleaned, flags=re.I)
    cleaned = re.sub(r"\b(\d+(?:\.\d+)?)%", r"\1 percent", cleaned)

    sev_words = {"1": "one", "2": "two", "3": "three", "4": "four"}
    cleaned = re.sub(
        r"\bSEV[- ]?([1-4])\b",
        lambda m: f"severity {sev_words[m.group(1)]}",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(
        r"\bINC-([0-9]+)\b",
        lambda m: f"incident {_number_to_words(m.group(1))}",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(
        r"\bP([0-9]{2,3})\b",
        lambda m: f"P {_number_to_words(m.group(1))}",
        cleaned,
    )
    cleaned = cleaned.replace("&", " and ")
    acronyms = r"API|CDN|SQL|SMS|HTTP|DNS|CPU|SLA|P99|DB|TTS|STT"
    cleaned = re.sub(rf"\b({acronyms})\b", lambda m: " ".join(m.group(1)), cleaned)

    cleaned = re.sub(r"(?<=\w)-(?=\w)", " ", cleaned)
    cleaned = cleaned.replace("_", " ")
    cleaned = cleaned.replace("/", " slash ")
    cleaned = re.sub(r"[\[\]{}()<>\"“”]", " ", cleaned)
    cleaned = cleaned.replace(":", ",").replace(";", ",")
    cleaned = _DISALLOWED_SPOKEN_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"\s+([,.?!])", r"\1", cleaned)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = re.sub(r",{2,}", ",", cleaned)
    return cleaned.strip()


def collapse_repeated_text(text: str) -> str:
    """Collapse a final answer that the model stream delivered twice in one piece."""

    stripped = text.strip()
    if len(stripped) < 16:
        return text
    for split_at in range(8, len(stripped) - 7):
        left = stripped[:split_at].strip()
        right = stripped[split_at:].strip()
        if left and left == right:
            return left
    return text


def split_spoken_sentences(text: str) -> list[str]:
    """Sanitize text and split it into complete, punctuated sentences."""

    cleaned = sanitize_spoken(text)
    if not cleaned:
        return []
    sentences: list[str] = []
    start = 0
    for match in _SENTENCE_END_RE.finditer(cleaned):
        piece = cleaned[start:match.end()].strip()
        if piece:
            sentences.append(piece)
        start = match.end()
    tail = cleaned[start:].strip()
    if tail:
        if not re.search(r"[.!?]$", tail):
            tail += "."
        sentences.append(tail)
    return sentences
