"""Async-safe application state: SQLite stores, live sessions, rate limits, dashboard fan-out."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import WebSocket
from pydantic import BaseModel

from app.config import GuardrailSettings
from app.db import CallerMemory, CallerProfile, migrate_schema, normalize_caller_number
from app.models import (
    CallRecord,
    CreateOrUpdateIncidentArgs,
    DashboardEvent,
    DashboardEventType,
    Escalation,
    Incident,
    ServiceState,
    SnapshotData,
)

logger = logging.getLogger(__name__)

_SCHEMA = """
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


@dataclass(frozen=True)
class ServiceSeed:
    healthy_version: str
    bad_version: str
    healthy_latency_ms: int
    healthy_error_rate: float
    outage_latency_ms: int
    outage_error_rate: float
    degraded_latency_ms: int
    degraded_error_rate: float
    deployed_by: str
    commit: str
    deploy_age_minutes: int = 720


SERVICE_SEEDS: dict[str, ServiceSeed] = {
    "checkout-api": ServiceSeed(
        "v2.17.4", "v2.18.0", 214, 0.004, 1980, 0.734, 842, 0.064,
        "priya.nair", "9f3c2a1", 14,
    ),
    "payments-api": ServiceSeed(
        "v4.7.3", "v4.8.0", 128, 0.002, 2400, 0.712, 640, 0.052,
        "liam.chen", "c81d4e2", 2880,
    ),
    "auth-service": ServiceSeed(
        "v6.1.2", "v6.2.0", 73, 0.001, 2200, 0.655, 590, 0.041,
        "ana.silva", "4be7f10", 720,
    ),
    "notifications-worker": ServiceSeed(
        "v1.11.4", "v1.12.1", 54, 0.002, 1800, 0.702, 410, 0.031,
        "omar.haddad", "d2a55c9", 36,
    ),
    "search-api": ServiceSeed(
        "v3.4.0", "v3.5.0", 96, 0.003, 2100, 0.678, 520, 0.038,
        "mei.tanaka", "7af091c", 7200,
    ),
    "auth-api": ServiceSeed(
        "v3.8.0", "v3.8.1", 112, 0.003, 2300, 0.691, 615, 0.047,
        "maya.khan", "6c1e9a4", 22,
    ),
    "payments-worker": ServiceSeed(
        "v5.1.9", "v5.2.0", 128, 0.002, 3120, 0.812, 820, 0.061,
        "diego.rossi", "b7f4d20", 9,
    ),
    "postgres-primary": ServiceSeed(
        "16.3", "16.4", 18, 0.002, 950, 0.512, 220, 0.028,
        "platform.team", "pg16.3", 43200,
    ),
    "cdn-edge": ServiceSeed(
        "edge-2026.12.3", "edge-2026.12.4", 41, 0.004, 1400, 0.588, 310, 0.034,
        "nora.ibrahim", "a1b2c3d", 180,
    ),
    "auth-gateway": ServiceSeed(
        "v6.1.2", "v6.2.0", 68, 0.001, 2400, 0.688, 615, 0.047,
        "ana.silva", "5ad0c77", 300,
    ),
}


def _service_from_row(row: sqlite3.Row) -> ServiceState:
    seed = SERVICE_SEEDS.get(row["service_name"])
    return ServiceState(
        service_name=row["service_name"],
        status=row["status"],
        latency_ms=int(row["latency_ms"]),
        error_rate=float(row["error_rate"]),
        version=row["version"],
        healthy_version=seed.healthy_version if seed is not None else row["version"],
        fault_type=row["fault_type"],
        updated_at=parse_iso(row["updated_at"]),
    )


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso_z(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _call_from_row(row: sqlite3.Row) -> CallRecord:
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


def _incident_from_row(row: sqlite3.Row) -> Incident:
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


def _escalation_from_row(row: sqlite3.Row) -> Escalation:
    return Escalation(
        call_sid=row["call_sid"],
        caller_number=row["caller_number"],
        incident_id=row["incident_id"],
        reason=row["reason"],
        summary=row["summary"],
        created_at=parse_iso(row["created_at"]),
    )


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


# ---------------------------------------------------------------------------
# Live call sessions (in-memory, keyed by Twilio callSid)
# ---------------------------------------------------------------------------


@dataclass
class LiveCall:
    call: CallRecord
    history: list[dict[str, Any]] = field(default_factory=list)
    active_turn: Any | None = None
    timer_task: asyncio.Task[Any] | None = None
    close_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    ended: bool = False
    session_id: str | None = None
    caller_memory: CallerMemory | None = None
    silence_task: asyncio.Task[Any] | None = None
    silence_started_at: float | None = None
    silence_prompted: bool = False
    silence_closing: bool = False
    connection_generation: int = 0
    memory_recorded: bool = False

    @property
    def call_id(self) -> str:
        return self.call.id

    @property
    def provider_call_sid(self) -> str:
        return self.call.provider_call_sid

    @property
    def direction(self) -> str:
        return self.call.direction

    @property
    def caller_number(self) -> str | None:
        if self.call.direction == "inbound":
            return self.call.from_number
        return self.call.to_number


class SessionStore:
    """Lock-protected store of live calls, keyed by provider `callSid`."""

    def __init__(self) -> None:
        self._sessions: dict[str, LiveCall] = {}
        self._lock = asyncio.Lock()

    async def create_or_get(self, call: CallRecord) -> LiveCall:
        async with self._lock:
            live = self._sessions.get(call.provider_call_sid)
            if live is None:
                live = LiveCall(call=call)
                self._sessions[call.provider_call_sid] = live
            else:
                live.call = call
            return live

    async def get(self, call_sid: str) -> LiveCall | None:
        async with self._lock:
            return self._sessions.get(call_sid)

    async def remove(self, call_sid: str) -> LiveCall | None:
        async with self._lock:
            return self._sessions.pop(call_sid, None)

    async def remove_if(self, call_sid: str, live: LiveCall) -> LiveCall | None:
        """Remove a session only when it is still the same live call object."""

        async with self._lock:
            current = self._sessions.get(call_sid)
            if current is live:
                return self._sessions.pop(call_sid, None)
            return None

    async def all(self) -> list[LiveCall]:
        async with self._lock:
            return list(self._sessions.values())


# ---------------------------------------------------------------------------
# Dashboard WebSocket fan-out
# ---------------------------------------------------------------------------


@dataclass
class _DashboardClient:
    websocket: WebSocket
    queue: asyncio.Queue[str]
    task: asyncio.Task[Any] | None = None
    closed: bool = False


class ConnectionManager:
    """One bounded outbound queue and sender task per dashboard client."""

    def __init__(self, *, max_queue: int = 256) -> None:
        self._clients: dict[WebSocket, _DashboardClient] = {}
        self._lock = asyncio.Lock()
        self._max_queue = max_queue

    @property
    def client_count(self) -> int:
        return len(self._clients)

    @staticmethod
    def _encode(event_type: str, data: Any) -> str:
        event = DashboardEvent(type=event_type, data=jsonable(data))  # type: ignore[arg-type]
        return event.model_dump_json()

    async def connect(self, websocket: WebSocket) -> None:
        client = _DashboardClient(websocket=websocket, queue=asyncio.Queue(maxsize=self._max_queue))
        async with self._lock:
            self._clients[websocket] = client
        client.task = asyncio.create_task(self._sender(client), name="dashboard-sender")

    async def send_event(self, websocket: WebSocket, event_type: DashboardEventType, data: Any) -> None:
        client = self._clients.get(websocket)
        if client is None:
            return
        self._enqueue(client, self._encode(event_type, data))

    async def broadcast(self, event_type: DashboardEventType, data: Any) -> None:
        if not self._clients:
            return
        payload = self._encode(event_type, data)
        for client in list(self._clients.values()):
            self._enqueue(client, payload)

    def _enqueue(self, client: _DashboardClient, payload: str) -> None:
        if client.closed:
            return
        try:
            client.queue.put_nowait(payload)
        except asyncio.QueueFull:
            logger.warning("Dropping slow dashboard client")
            self._remove_client(client)
            asyncio.create_task(self._safe_close(client.websocket, 1013))

    def _remove_client(self, client: _DashboardClient) -> None:
        if self._clients.get(client.websocket) is client:
            self._clients.pop(client.websocket, None)
        if client.closed:
            return
        client.closed = True
        task = client.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    @staticmethod
    async def _safe_close(websocket: WebSocket, code: int) -> None:
        try:
            await websocket.close(code=code)
        except Exception:
            pass

    async def _sender(self, client: _DashboardClient) -> None:
        try:
            while not client.closed:
                payload = await client.queue.get()
                if client.closed:
                    break
                await client.websocket.send_text(payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("Dashboard client send failed: %s", type(exc).__name__)
        finally:
            client.closed = True
            if self._clients.get(client.websocket) is client:
                self._clients.pop(client.websocket, None)

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            client = self._clients.pop(websocket, None)
        if client is None:
            return
        client.closed = True
        task = client.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def close_all(self) -> None:
        for websocket in list(self._clients):
            await self.disconnect(websocket)


# ---------------------------------------------------------------------------
# Application state
# ---------------------------------------------------------------------------


class AppState:
    def __init__(
        self,
        db_path: Path | str,
        guardrails: GuardrailSettings,
        *,
        github: Any | None = None,
        reconnect_grace_seconds: float = 300.0,
        escalation_phone_number: str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.guardrails = guardrails
        self.github = github
        self.escalation_phone_number = escalation_phone_number or None
        self.sessions = SessionStore()
        self.dashboard = ConnectionManager()
        self.reconnect_grace_seconds = max(0.0, float(reconnect_grace_seconds))
        self._db_lock = asyncio.Lock()
        self._rate_lock = asyncio.Lock()
        self._rate_buckets: dict[str, deque[float]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._pending_rollbacks: dict[str, str] = {}
        self._reconnect_grace_tasks: dict[str, asyncio.Task[Any]] = {}
        self._init_db()

    # ----- database plumbing -------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _init_db(self) -> None:
        if self.db_path.parent and not self.db_path.parent.exists():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(_SCHEMA)
            migrate_schema(connection)
            self._seed_services(connection)
        finally:
            connection.close()

    @staticmethod
    def _seed_services(connection: sqlite3.Connection) -> None:
        now_text = iso_z(utcnow())
        for service_name, seed in SERVICE_SEEDS.items():
            connection.execute(
                """
                INSERT OR IGNORE INTO service_states (
                    service_name, status, latency_ms, error_rate, version, fault_type, updated_at
                ) VALUES (?, 'healthy', ?, ?, ?, NULL, ?)
                """,
                (
                    service_name,
                    seed.healthy_latency_ms,
                    seed.healthy_error_rate,
                    seed.healthy_version,
                    now_text,
                ),
            )

    # ----- live service fault registry --------------------------------------

    async def list_services(self) -> list[ServiceState]:
        async with self._db_lock:
            connection = self._connect()
            try:
                rows = connection.execute("SELECT * FROM service_states").fetchall()
            finally:
                connection.close()
        by_name = {row["service_name"]: _service_from_row(row) for row in rows}
        return [by_name[name] for name in SERVICE_SEEDS if name in by_name]

    async def get_service(self, service_name: str) -> ServiceState | None:
        if service_name not in SERVICE_SEEDS:
            return None
        async with self._db_lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    "SELECT * FROM service_states WHERE service_name = ?", (service_name,)
                ).fetchone()
                return _service_from_row(row) if row else None
            finally:
                connection.close()

    async def trigger_service_fault(
        self, service_name: str, fault_type: str = "outage"
    ) -> ServiceState | None:
        seed = SERVICE_SEEDS.get(service_name)
        if seed is None:
            return None
        if fault_type == "degraded":
            status = "degraded"
            latency_ms = seed.degraded_latency_ms
            error_rate = seed.degraded_error_rate
        else:
            status = "outage"
            latency_ms = seed.outage_latency_ms
            error_rate = seed.outage_error_rate
        now_text = iso_z(utcnow())
        async with self._db_lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    UPDATE service_states
                    SET status = ?, latency_ms = ?, error_rate = ?, version = ?,
                        fault_type = ?, updated_at = ?
                    WHERE service_name = ?
                    """,
                    (
                        status,
                        latency_ms,
                        error_rate,
                        seed.bad_version,
                        status,
                        now_text,
                        service_name,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM service_states WHERE service_name = ?", (service_name,)
                ).fetchone()
                connection.execute("COMMIT")
                return _service_from_row(row) if row else None
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()

    async def rollback_service(self, service_name: str) -> ServiceState | None:
        seed = SERVICE_SEEDS.get(service_name)
        if seed is None:
            return None
        now_text = iso_z(utcnow())
        async with self._db_lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    UPDATE service_states
                    SET status = 'healthy', latency_ms = ?, error_rate = ?, version = ?,
                        fault_type = NULL, updated_at = ?
                    WHERE service_name = ?
                    """,
                    (
                        seed.healthy_latency_ms,
                        seed.healthy_error_rate,
                        seed.healthy_version,
                        now_text,
                        service_name,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM service_states WHERE service_name = ?", (service_name,)
                ).fetchone()
                connection.execute("COMMIT")
                return _service_from_row(row) if row else None
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()

    def set_pending_rollback(self, call_id: str, service_name: str) -> None:
        self._pending_rollbacks[call_id] = service_name

    def get_pending_rollback(self, call_id: str) -> str | None:
        return self._pending_rollbacks.get(call_id)

    def clear_pending_rollback(self, call_id: str) -> None:
        self._pending_rollbacks.pop(call_id, None)

    # ----- reconnect grace window -------------------------------------------

    def park_session_for_reconnect(self, live: LiveCall) -> None:
        """Keep a dropped call's session and pending rollback for a grace window."""

        call_sid = live.provider_call_sid
        previous = self._reconnect_grace_tasks.pop(call_sid, None)
        if previous is not None and not previous.done() and previous is not asyncio.current_task():
            previous.cancel()

        async def _expire() -> None:
            try:
                await asyncio.sleep(self.reconnect_grace_seconds)
            except asyncio.CancelledError:
                return
            removed = await self.sessions.remove_if(call_sid, live)
            if removed is not None:
                self.clear_pending_rollback(live.call_id)
                logger.info("Reconnect grace expired for call %s", call_sid)

        task = asyncio.create_task(_expire(), name=f"reconnect-grace-{call_sid[-6:]}")
        self._reconnect_grace_tasks[call_sid] = task
        self.track_task(task)

    def cancel_reconnect_grace(self, call_sid: str) -> bool:
        """Cancel a scheduled grace expiry. Returns True when one was pending."""

        task = self._reconnect_grace_tasks.pop(call_sid, None)
        if task is None:
            return False
        if not task.done() and task is not asyncio.current_task():
            task.cancel()
        return True

    # ----- calls -------------------------------------------------------------

    async def create_call(
        self,
        *,
        provider_call_sid: str,
        direction: str,
        mode: str,
        from_number: str | None,
        to_number: str | None,
        status: str = "queued",
        started_at: datetime | None = None,
        connected_at: datetime | None = None,
        returning_caller: bool = False,
        prior_call_count: int = 0,
    ) -> CallRecord:
        now = started_at or utcnow()
        record = CallRecord(
            id=str(uuid.uuid4()),
            provider_call_sid=provider_call_sid,
            direction=direction,  # type: ignore[arg-type]
            mode=mode,  # type: ignore[arg-type]
            from_number=from_number,
            to_number=to_number,
            status=status,  # type: ignore[arg-type]
            end_reason=None,
            started_at=now,
            connected_at=connected_at,
            ended_at=None,
            returning_caller=returning_caller,
            prior_call_count=prior_call_count,
        )
        async with self._db_lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    INSERT INTO calls (
                        id, provider_call_sid, direction, mode, from_number, to_number,
                        status, end_reason, started_at, connected_at, ended_at,
                        returning_caller, prior_call_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.id,
                        record.provider_call_sid,
                        record.direction,
                        record.mode,
                        record.from_number,
                        record.to_number,
                        record.status,
                        record.end_reason,
                        iso_z(record.started_at),
                        iso_z(record.connected_at) if record.connected_at else None,
                        None,
                        int(record.returning_caller),
                        record.prior_call_count,
                    ),
                )
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()
        return record

    async def get_call_by_sid(self, provider_call_sid: str) -> CallRecord | None:
        async with self._db_lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    "SELECT * FROM calls WHERE provider_call_sid = ?", (provider_call_sid,)
                ).fetchone()
                return _call_from_row(row) if row else None
            finally:
                connection.close()

    async def get_call_by_id(self, call_id: str) -> CallRecord | None:
        async with self._db_lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    "SELECT * FROM calls WHERE id = ?", (call_id,)
                ).fetchone()
                return _call_from_row(row) if row else None
            finally:
                connection.close()

    async def update_call(self, provider_call_sid: str, **changes: Any) -> CallRecord | None:
        allowed = {"status", "end_reason", "connected_at", "ended_at"}
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f"Unsupported call fields: {sorted(unknown)}")

        async with self._db_lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM calls WHERE provider_call_sid = ?", (provider_call_sid,)
                ).fetchone()
                if row is None:
                    connection.execute("ROLLBACK")
                    return None
                if changes:
                    assignments: list[str] = []
                    values: list[Any] = []
                    for key, value in changes.items():
                        assignments.append(f"{key} = ?")
                        if isinstance(value, datetime):
                            values.append(iso_z(value))
                        else:
                            values.append(value)
                    values.append(row["id"])
                    connection.execute(
                        f"UPDATE calls SET {', '.join(assignments)} WHERE id = ?", values
                    )
                updated = connection.execute(
                    "SELECT * FROM calls WHERE id = ?", (row["id"],)
                ).fetchone()
                connection.execute("COMMIT")
                return _call_from_row(updated)
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()

    async def setup_voice_call(
        self,
        *,
        call_sid: str,
        session_id: str | None,
        from_number: str | None,
        to_number: str | None,
        direction: str | None,
        preserve_connected_at: bool = False,
        preserve_caller_history: bool = False,
    ) -> CallRecord:
        """Create or reopen a call when ConversationRelay sends `setup`."""

        now = utcnow()
        async with self._db_lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM calls WHERE provider_call_sid = ?", (call_sid,)
                ).fetchone()
                is_outbound = (direction or "").startswith("outbound")
                if row is None:
                    caller_raw = to_number if is_outbound else from_number
                else:
                    caller_raw = to_number if row["direction"] == "outbound" else from_number
                    if not caller_raw:
                        caller_raw = row["to_number"] if row["direction"] == "outbound" else row["from_number"]
                caller_key = normalize_caller_number(caller_raw)
                prior_count = self._caller_count(connection, caller_key)
                returning = caller_key is not None and prior_count > 0
                if row is None:
                    record = CallRecord(
                        id=str(uuid.uuid4()),
                        provider_call_sid=call_sid,
                        direction="outbound" if is_outbound else "inbound",
                        mode="twilio",
                        from_number=from_number,
                        to_number=to_number,
                        status="in_progress",
                        end_reason=None,
                        started_at=now,
                        connected_at=now,
                        ended_at=None,
                        returning_caller=returning,
                        prior_call_count=prior_count,
                    )
                    connection.execute(
                        """
                        INSERT INTO calls (
                            id, provider_call_sid, direction, mode, from_number, to_number,
                            status, end_reason, started_at, connected_at, ended_at,
                            returning_caller, prior_call_count
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            record.id,
                            record.provider_call_sid,
                            record.direction,
                            record.mode,
                            record.from_number,
                            record.to_number,
                            record.status,
                            None,
                            iso_z(record.started_at),
                            iso_z(now),
                            None,
                            int(returning),
                            prior_count,
                        ),
                    )
                else:
                    if preserve_caller_history:
                        connection.execute(
                            """
                            UPDATE calls
                            SET status = 'in_progress',
                                connected_at = CASE WHEN ? THEN COALESCE(connected_at, ?) ELSE ? END,
                                end_reason = NULL, ended_at = NULL
                            WHERE id = ?
                            """,
                            (
                                int(preserve_connected_at),
                                iso_z(now),
                                iso_z(now),
                                row["id"],
                            ),
                        )
                    else:
                        connection.execute(
                            """
                            UPDATE calls
                            SET status = 'in_progress',
                                connected_at = CASE WHEN ? THEN COALESCE(connected_at, ?) ELSE ? END,
                                end_reason = NULL, ended_at = NULL,
                                returning_caller = ?, prior_call_count = ?
                            WHERE id = ?
                            """,
                            (
                                int(preserve_connected_at),
                                iso_z(now),
                                iso_z(now),
                                int(returning),
                                prior_count,
                                row["id"],
                            ),
                        )
                    row = connection.execute(
                        "SELECT * FROM calls WHERE id = ?", (row["id"],)
                    ).fetchone()
                    record = _call_from_row(row)
                connection.execute("COMMIT")
                return record
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()

    async def list_calls(self, limit: int = 100) -> list[CallRecord]:
        safe_limit = max(1, min(int(limit), 100))
        async with self._db_lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    "SELECT * FROM calls ORDER BY started_at DESC, rowid DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
                return [_call_from_row(row) for row in rows]
            finally:
                connection.close()

    # ----- incidents ---------------------------------------------------------

    async def get_incident(self, incident_id: str) -> Incident | None:
        async with self._db_lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    "SELECT * FROM incidents WHERE id = ?", (incident_id,)
                ).fetchone()
                return _incident_from_row(row) if row else None
            finally:
                connection.close()

    async def list_incidents(self) -> list[Incident]:
        async with self._db_lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    "SELECT * FROM incidents ORDER BY updated_at DESC, rowid DESC"
                ).fetchall()
                return [_incident_from_row(row) for row in rows]
            finally:
                connection.close()

    async def get_active_incident(self, service_name: str) -> Incident | None:
        async with self._db_lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    """
                    SELECT * FROM incidents
                    WHERE service_name = ? AND status <> 'resolved'
                    LIMIT 1
                    """,
                    (service_name,),
                ).fetchone()
                return _incident_from_row(row) if row else None
            finally:
                connection.close()

    async def upsert_incident(
        self,
        args: CreateOrUpdateIncidentArgs,
        *,
        caller_number: str | None = None,
    ) -> Incident | None:
        """Upsert the one active incident for a service. Returns None when resolving nothing."""

        now = utcnow()
        now_text = iso_z(now)
        caller_key = normalize_caller_number(caller_number)
        github_url: str | None
        github_number: int | None
        async with self._db_lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """
                    SELECT * FROM incidents
                    WHERE service_name = ? AND status <> 'resolved'
                    LIMIT 1
                    """,
                    (args.service_name,),
                ).fetchone()
                if row is not None:
                    connection.execute(
                        """
                        UPDATE incidents
                        SET title = ?, severity = ?, summary = ?, status = ?, updated_at = ?,
                            caller_number = COALESCE(?, caller_number)
                        WHERE id = ?
                        """,
                        (
                            args.title,
                            args.severity,
                            args.summary,
                            args.status,
                            now_text,
                            caller_key,
                            row["id"],
                        ),
                    )
                    incident_id = row["id"]
                    created_text = row["created_at"]
                    github_url = row["github_issue_url"]
                    github_number = (
                        int(row["github_issue_number"])
                        if row["github_issue_number"] is not None
                        else None
                    )
                else:
                    if args.status == "resolved":
                        connection.execute("ROLLBACK")
                        return None
                    counter = connection.execute(
                        "SELECT value FROM counters WHERE name = 'incidents'"
                    ).fetchone()
                    next_value = (int(counter["value"]) if counter else 0) + 1
                    connection.execute(
                        """
                        INSERT INTO counters (name, value) VALUES ('incidents', ?)
                        ON CONFLICT(name) DO UPDATE SET value = excluded.value
                        """,
                        (next_value,),
                    )
                    incident_id = f"INC-{next_value:03d}"
                    created_text = now_text
                    github_url = None
                    github_number = None
                    connection.execute(
                        """
                        INSERT INTO incidents (
                            id, title, severity, service_name, summary, status, created_at,
                            updated_at, github_issue_url, github_issue_number, caller_number
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            incident_id,
                            args.title,
                            args.severity,
                            args.service_name,
                            args.summary,
                            args.status,
                            created_text,
                            now_text,
                            github_url,
                            github_number,
                            caller_key,
                        ),
                    )
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()

        return Incident(
            id=incident_id,
            title=args.title,
            severity=args.severity,
            service_name=args.service_name,
            summary=args.summary,
            status=args.status,
            created_at=parse_iso(created_text),
            updated_at=parse_iso(now_text),
            github_issue_url=github_url,
            github_issue_number=github_number,
        )

    # ----- escalations -------------------------------------------------------

    async def create_escalation(
        self,
        *,
        call_sid: str,
        caller_number: str | None,
        incident_id: str | None,
        reason: str,
        summary: str,
    ) -> Escalation:
        created_at = utcnow()
        created_text = iso_z(created_at)
        created_at = parse_iso(created_text)
        caller_key = normalize_caller_number(caller_number)
        if caller_key is None and caller_number:
            caller_key = caller_number.strip()[:64] or None
        async with self._db_lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    INSERT INTO escalations (
                        call_sid, caller_number, incident_id, reason, summary, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (call_sid, caller_key, incident_id, reason, summary, created_text),
                )
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()
        return Escalation(
            call_sid=call_sid,
            caller_number=caller_key,
            incident_id=incident_id,
            reason=reason,
            summary=summary,
            created_at=created_at,
        )

    async def list_escalations(self, limit: int = 100) -> list[Escalation]:
        safe_limit = max(1, min(int(limit), 100))
        async with self._db_lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM escalations
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
                return [_escalation_from_row(row) for row in rows]
            finally:
                connection.close()

    async def set_incident_github(
        self,
        incident_id: str,
        *,
        url: str | None,
        number: int | None,
    ) -> Incident | None:
        async with self._db_lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE incidents SET github_issue_url = ?, github_issue_number = ? WHERE id = ?",
                    (url, number, incident_id),
                )
                row = connection.execute(
                    "SELECT * FROM incidents WHERE id = ?", (incident_id,)
                ).fetchone()
                connection.execute("COMMIT")
                return _incident_from_row(row) if row else None
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()

    # ----- caller memory -----------------------------------------------------

    @staticmethod
    def _caller_count(connection: sqlite3.Connection, caller_key: str | None) -> int:
        if caller_key is None:
            return 0
        row = connection.execute(
            "SELECT call_count FROM caller_profiles WHERE caller_number = ?", (caller_key,)
        ).fetchone()
        return int(row["call_count"]) if row else 0

    async def get_caller_memory(self, caller_number: str | None) -> CallerMemory:
        key = normalize_caller_number(caller_number)
        if key is None:
            return CallerMemory()
        async with self._db_lock:
            connection = self._connect()
            try:
                profile_row = connection.execute(
                    "SELECT * FROM caller_profiles WHERE caller_number = ?", (key,)
                ).fetchone()
                incident_rows = connection.execute(
                    """
                    SELECT * FROM incidents
                    WHERE caller_number = ? AND status <> 'resolved'
                    ORDER BY updated_at DESC, rowid DESC
                    """,
                    (key,),
                ).fetchall()
            finally:
                connection.close()
        open_incidents = tuple(_incident_from_row(row) for row in incident_rows)
        if profile_row is None:
            return CallerMemory(caller_number=key, open_incidents=open_incidents)
        return CallerMemory(
            caller_number=key,
            prior_call_count=int(profile_row["call_count"]),
            last_call_at=(
                parse_iso(profile_row["last_call_at"]) if profile_row["last_call_at"] else None
            ),
            last_summary=profile_row["last_summary"],
            last_incident_id=profile_row["last_incident_id"],
            open_incidents=open_incidents,
        )

    async def latest_incident_for_caller(self, caller_number: str | None) -> Incident | None:
        key = normalize_caller_number(caller_number)
        if key is None:
            return None
        async with self._db_lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    """
                    SELECT * FROM incidents
                    WHERE caller_number = ?
                    ORDER BY updated_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (key,),
                ).fetchone()
                return _incident_from_row(row) if row else None
            finally:
                connection.close()

    async def latest_open_incident_for_caller(self, caller_number: str | None) -> Incident | None:
        key = normalize_caller_number(caller_number)
        if key is None:
            return None
        async with self._db_lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    """
                    SELECT * FROM incidents
                    WHERE caller_number = ? AND status <> 'resolved'
                    ORDER BY updated_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (key,),
                ).fetchone()
                return _incident_from_row(row) if row else None
            finally:
                connection.close()

    async def list_open_incidents_for_caller(self, caller_number: str | None) -> list[Incident]:
        key = normalize_caller_number(caller_number)
        if key is None:
            return []
        async with self._db_lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM incidents
                    WHERE caller_number = ? AND status <> 'resolved'
                    ORDER BY updated_at DESC, rowid DESC
                    """,
                    (key,),
                ).fetchall()
                return [_incident_from_row(row) for row in rows]
            finally:
                connection.close()

    async def record_call_memory(
        self,
        caller_number: str | None,
        *,
        summary: str,
        incident_id: str | None = None,
        increment: bool = True,
    ) -> CallerProfile | None:
        key = normalize_caller_number(caller_number)
        if key is None:
            return None
        now_text = iso_z(utcnow())
        if increment:
            upsert_sql = """
                INSERT INTO caller_profiles (
                    caller_number, last_call_at, call_count, last_summary, last_incident_id
                ) VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(caller_number) DO UPDATE SET
                    last_call_at = excluded.last_call_at,
                    call_count = caller_profiles.call_count + 1,
                    last_summary = excluded.last_summary,
                    last_incident_id = COALESCE(excluded.last_incident_id, caller_profiles.last_incident_id)
            """
        else:
            upsert_sql = """
                INSERT INTO caller_profiles (
                    caller_number, last_call_at, call_count, last_summary, last_incident_id
                ) VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(caller_number) DO UPDATE SET
                    last_call_at = excluded.last_call_at,
                    last_summary = excluded.last_summary,
                    last_incident_id = COALESCE(excluded.last_incident_id, caller_profiles.last_incident_id)
            """
        async with self._db_lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(upsert_sql, (key, now_text, summary, incident_id))
                row = connection.execute(
                    "SELECT * FROM caller_profiles WHERE caller_number = ?", (key,)
                ).fetchone()
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()
        return CallerProfile(
            caller_number=key,
            call_count=int(row["call_count"]),
            last_call_at=parse_iso(row["last_call_at"]) if row["last_call_at"] else None,
            last_summary=row["last_summary"],
            last_incident_id=row["last_incident_id"],
        )

    # ----- outbound rate limit ----------------------------------------------

    async def check_outbound_rate_limit(self, to_number: str) -> tuple[bool, int]:
        """Record an accepted attempt. Returns (allowed, retry_after_seconds)."""

        now = time.monotonic()
        window = self.guardrails.outbound_rate_window_seconds
        limit = self.guardrails.outbound_rate_limit
        async with self._rate_lock:
            bucket = self._rate_buckets.setdefault(to_number, deque())
            cutoff = now - window
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, math.ceil(bucket[0] + window - now))
                return False, retry_after
            bucket.append(now)
            return True, 0

    # ----- dashboard helpers -------------------------------------------------

    async def broadcast(self, event_type: DashboardEventType, data: Any) -> None:
        await self.dashboard.broadcast(event_type, data)

    async def snapshot(self, *, twilio_mock_mode: bool) -> SnapshotData:
        calls = await self.list_calls(100)
        incidents = await self.list_incidents()
        services = await self.list_services()
        escalations = await self.list_escalations(100)
        return SnapshotData(
            calls=calls,
            incidents=incidents,
            services=services,
            twilio_mock_mode=twilio_mock_mode,
            escalations=escalations,
        )

    # ----- background tasks and shutdown ------------------------------------

    def track_task(self, task: asyncio.Task[Any]) -> None:
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def shutdown(self) -> None:
        tasks: set[asyncio.Task[Any]] = {task for task in self._background_tasks if not task.done()}
        for live in await self.sessions.all():
            if live.timer_task is not None and not live.timer_task.done():
                live.timer_task.cancel()
                tasks.add(live.timer_task)
            if live.silence_task is not None and not live.silence_task.done():
                live.silence_task.cancel()
                tasks.add(live.silence_task)
            turn = live.active_turn
            turn_task = getattr(turn, "task", None) if turn is not None else None
            if turn_task is not None and not turn_task.done():
                turn_task.cancel()
                tasks.add(turn_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.dashboard.close_all()
