"""SQLite queries for persistent caller memory and caller-linked incidents."""

from __future__ import annotations

from app.clock import iso_z, parse_iso, utcnow
from app.db import CallerMemory, CallerProfile, normalize_caller_number
from app.models import Incident
from app.repositories.base import Database, incident_from_row


class CallerMemoryRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get_memory(self, caller_number: str | None) -> CallerMemory:
        key = normalize_caller_number(caller_number)
        if key is None:
            return CallerMemory()
        async with self._db.lock:
            connection = self._db.connect()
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
        open_incidents = tuple(incident_from_row(row) for row in incident_rows)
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
        async with self._db.lock:
            connection = self._db.connect()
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
                return incident_from_row(row) if row else None
            finally:
                connection.close()

    async def latest_open_incident_for_caller(
        self, caller_number: str | None
    ) -> Incident | None:
        key = normalize_caller_number(caller_number)
        if key is None:
            return None
        async with self._db.lock:
            connection = self._db.connect()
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
                return incident_from_row(row) if row else None
            finally:
                connection.close()

    async def list_open_incidents_for_caller(
        self, caller_number: str | None
    ) -> list[Incident]:
        key = normalize_caller_number(caller_number)
        if key is None:
            return []
        async with self._db.lock:
            connection = self._db.connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM incidents
                    WHERE caller_number = ? AND status <> 'resolved'
                    ORDER BY updated_at DESC, rowid DESC
                    """,
                    (key,),
                ).fetchall()
                return [incident_from_row(row) for row in rows]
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
        async with self._db.lock:
            connection = self._db.connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(upsert_sql, (key, now_text, summary, incident_id))
                row = connection.execute(
                    "SELECT * FROM caller_profiles WHERE caller_number = ?", (key,)
                ).fetchone()
                connection.execute("COMMIT")
            except BaseException:
                self._db.rollback_quietly(connection)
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
