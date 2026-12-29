"""Shared SQLite plumbing, temporal helpers, and row mappers for repositories."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from app.clock import iso_z, parse_iso, utcnow
from app.models import CallRecord, Escalation, Incident

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    provider_call_sid TEXT NOT NULL UNIQUE,
    direction TEXT NOT NULL,
    mode TEXT NOT NULL,
    from_number TEXT,
    to_number TEXT,
    status TEXT NOT NULL,
    end_reason TEXT,
    started_at TEXT NOT NULL,
    connected_at TEXT,
    ended_at TEXT
);
CREATE TABLE IF NOT EXISTS incidents (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    severity TEXT NOT NULL,
    service_name TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    github_issue_url TEXT,
    github_issue_number INTEGER,
    caller_number TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_incidents_one_active_service
    ON incidents(service_name) WHERE status <> 'resolved';
CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS caller_profiles (
    caller_number TEXT PRIMARY KEY,
    last_call_at TEXT,
    call_count INTEGER NOT NULL DEFAULT 0,
    last_summary TEXT,
    last_incident_id TEXT
);
CREATE TABLE IF NOT EXISTS service_states (
    service_name TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    latency_ms INTEGER NOT NULL,
    error_rate REAL NOT NULL,
    version TEXT NOT NULL,
    fault_type TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS escalations (
    call_sid TEXT NOT NULL,
    caller_number TEXT,
    incident_id TEXT,
    reason TEXT NOT NULL,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_escalations_call_sid ON escalations(call_sid);
"""


__all__ = [
    "Database",
    "SCHEMA",
    "call_from_row",
    "escalation_from_row",
    "incident_from_row",
    "iso_z",
    "jsonable",
    "parse_iso",
    "safe_json",
    "utcnow",
]


def jsonable(value: Any) -> Any:
    """Convert models, datetimes, and containers into JSON-safe primitives."""

    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, datetime):
        return iso_z(value)
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    return value


def call_from_row(row: sqlite3.Row) -> CallRecord:
    return CallRecord(
        id=row["id"],
        provider_call_sid=row["provider_call_sid"],
        direction=row["direction"],
        mode=row["mode"],
        from_number=row["from_number"],
        to_number=row["to_number"],
        status=row["status"],
        end_reason=row["end_reason"],
        started_at=parse_iso(row["started_at"]),
        connected_at=parse_iso(row["connected_at"]) if row["connected_at"] else None,
        ended_at=parse_iso(row["ended_at"]) if row["ended_at"] else None,
        returning_caller=bool(row["returning_caller"]),
        prior_call_count=int(row["prior_call_count"] or 0),
    )


def incident_from_row(row: sqlite3.Row) -> Incident:
    return Incident(
        id=row["id"],
        title=row["title"],
        severity=row["severity"],
        service_name=row["service_name"],
        summary=row["summary"],
        status=row["status"],
        created_at=parse_iso(row["created_at"]),
        updated_at=parse_iso(row["updated_at"]),
        github_issue_url=row["github_issue_url"],
        github_issue_number=(
            int(row["github_issue_number"]) if row["github_issue_number"] is not None else None
        ),
    )


def escalation_from_row(row: sqlite3.Row) -> Escalation:
    return Escalation(
        call_sid=row["call_sid"],
        caller_number=row["caller_number"],
        incident_id=row["incident_id"],
        reason=row["reason"],
        summary=row["summary"],
        created_at=parse_iso(row["created_at"]),
    )


class Database:
    """One SQLite file guarded by an asyncio lock shared across repositories."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.lock = asyncio.Lock()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def initialize(self, *, seed_callback: Any | None = None) -> None:
        if self.db_path.parent and not self.db_path.parent.exists():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = self.connect()
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA)
            from app.db import migrate_schema

            migrate_schema(connection)
            if seed_callback is not None:
                seed_callback(connection)
        finally:
            connection.close()

    @staticmethod
    def rollback_quietly(connection: sqlite3.Connection) -> None:
        if connection.in_transaction:
            connection.execute("ROLLBACK")


def safe_json(value: Any) -> str:
    return json.dumps(jsonable(value), separators=(",", ":"))
