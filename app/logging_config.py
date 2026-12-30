"""Lightweight structured JSON logging with call/incident correlation fields."""

from __future__ import annotations

import contextvars
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from app.pii import redact_phone_numbers

call_sid_context: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "signalroom_call_sid", default=None
)
incident_id_context: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "signalroom_incident_id", default=None
)

_RESERVED_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)


class JsonFormatter(logging.Formatter):
    """Render each log record as one JSON object with correlation fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_phone_numbers(record.getMessage()),
        }
        call_sid = getattr(record, "call_sid", None) or call_sid_context.get()
        incident_id = getattr(record, "incident_id", None) or incident_id_context.get()
        if call_sid:
            payload["call_sid"] = call_sid
        if incident_id:
            payload["incident_id"] = incident_id
        for key, value in record.__dict__.items():
            if key in _RESERVED_ATTRS or key in payload or key in {"call_sid", "incident_id"}:
                continue
            if key.startswith("_"):
                continue
            payload[key] = redact_phone_numbers(value) if isinstance(value, str) else value
        if record.exc_info:
            payload["exc_info"] = redact_phone_numbers(self.formatException(record.exc_info))
        if record.stack_info:
            payload["stack_info"] = redact_phone_numbers(self.formatStack(record.stack_info))
        return json.dumps(payload, default=str, separators=(",", ":"))


def configure_logging(level: int = logging.INFO) -> None:
    """Install the JSON formatter on the root logger exactly once."""

    root = logging.getLogger()
    if any(getattr(handler, "_signalroom_json", False) for handler in root.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    handler._signalroom_json = True  # type: ignore[attr-defined]
    if not root.handlers:
        root.addHandler(handler)
    else:
        for existing in root.handlers:
            existing.setFormatter(JsonFormatter())
    root.setLevel(level)


@contextmanager
def log_context(
    *, call_sid: str | None = None, incident_id: str | None = None
) -> Iterator[None]:
    """Attach correlation fields to every log emitted inside the block."""

    tokens: list[tuple[contextvars.ContextVar[str | None], contextvars.Token[str | None]]] = []
    if call_sid is not None:
        tokens.append((call_sid_context, call_sid_context.set(call_sid)))
    if incident_id is not None:
        tokens.append((incident_id_context, incident_id_context.set(incident_id)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
