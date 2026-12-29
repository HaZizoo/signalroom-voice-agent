"""SQLite queries for call records."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from app.clock import iso_z, utcnow
from app.db import normalize_caller_number
from app.models import CallRecord
from app.repositories.base import Database, call_from_row


class CallRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(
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
        async with self._db.lock:
            connection = self._db.connect()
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
                self._db.rollback_quietly(connection)
                raise
            finally:
                connection.close()
        return record

    async def get_by_sid(self, provider_call_sid: str) -> CallRecord | None:
        async with self._db.lock:
            connection = self._db.connect()
            try:
                row = connection.execute(
                    "SELECT * FROM calls WHERE provider_call_sid = ?", (provider_call_sid,)
                ).fetchone()
                return call_from_row(row) if row else None
            finally:
                connection.close()

    async def get_by_id(self, call_id: str) -> CallRecord | None:
        async with self._db.lock:
            connection = self._db.connect()
            try:
                row = connection.execute(
                    "SELECT * FROM calls WHERE id = ?", (call_id,)
                ).fetchone()
                return call_from_row(row) if row else None
            finally:
                connection.close()

    async def update(self, provider_call_sid: str, **changes: Any) -> CallRecord | None:
        allowed = {"status", "end_reason", "connected_at", "ended_at"}
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f"Unsupported call fields: {sorted(unknown)}")

        async with self._db.lock:
            connection = self._db.connect()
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
                return call_from_row(updated)
            except BaseException:
                self._db.rollback_quietly(connection)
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

        del session_id
        now = utcnow()
        async with self._db.lock:
            connection = self._db.connect()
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
                        caller_raw = (
                            row["to_number"]
                            if row["direction"] == "outbound"
                            else row["from_number"]
                        )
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
                    record = call_from_row(row)
                connection.execute("COMMIT")
                return record
            except BaseException:
                self._db.rollback_quietly(connection)
                raise
            finally:
                connection.close()

    async def list(self, limit: int = 100) -> list[CallRecord]:
        safe_limit = max(1, min(int(limit), 100))
        async with self._db.lock:
            connection = self._db.connect()
            try:
                rows = connection.execute(
                    "SELECT * FROM calls ORDER BY started_at DESC, rowid DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
                return [call_from_row(row) for row in rows]
            finally:
                connection.close()

    async def count_outbound_since(self, since: str) -> int:
        async with self._db.lock:
            connection = self._db.connect()
            try:
                row = connection.execute(
                    """
                    SELECT COUNT(*) AS total FROM calls
                    WHERE direction = 'outbound' AND started_at >= ?
                    """,
                    (since,),
                ).fetchone()
                return int(row["total"]) if row else 0
            finally:
                connection.close()

    @staticmethod
    def _caller_count(connection: Any, caller_key: str | None) -> int:
        if caller_key is None:
            return 0
        row = connection.execute(
            "SELECT call_count FROM caller_profiles WHERE caller_number = ?", (caller_key,)
        ).fetchone()
        return int(row["call_count"]) if row else 0
