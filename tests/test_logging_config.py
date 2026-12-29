"""Structured JSON logging with call_sid and incident_id correlation."""

from __future__ import annotations

import json
import logging

from app.logging_config import JsonFormatter, log_context


def _record(message: str, **extra: object) -> logging.LogRecord:
    record = logging.LogRecord(
        name="signalroom.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_emits_one_object_with_correlation_fields():
    formatter = JsonFormatter()
    with log_context(call_sid="CA123", incident_id="INC-009"):
        payload = json.loads(
            formatter.format(_record("Incident updated", custom_field="value"))
        )

    assert payload["level"] == "INFO"
    assert payload["logger"] == "signalroom.test"
    assert payload["message"] == "Incident updated"
    assert payload["call_sid"] == "CA123"
    assert payload["incident_id"] == "INC-009"
    assert payload["custom_field"] == "value"
    assert payload["timestamp"].endswith("Z")


def test_json_formatter_prefers_explicit_record_fields_and_drops_context_after_block():
    formatter = JsonFormatter()
    with log_context(call_sid="CA-context", incident_id="INC-context"):
        explicit = json.loads(
            formatter.format(_record("explicit", call_sid="CA-record", incident_id="INC-record"))
        )
    outside = json.loads(formatter.format(_record("outside")))

    assert explicit["call_sid"] == "CA-record"
    assert explicit["incident_id"] == "INC-record"
    assert "call_sid" not in outside
    assert "incident_id" not in outside
