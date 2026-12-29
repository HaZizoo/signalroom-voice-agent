"""SQLite queries for human-handoff escalations."""

from __future__ import annotations

from app.clock import iso_z, parse_iso, utcnow
from app.db import normalize_caller_number
from app.models import Escalation
from app.repositories.base import Database, escalation_from_row


class EscalationRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(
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
        async with self._db.lock:
            connection = self._db.connect()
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
                self._db.rollback_quietly(connection)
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

    async def list(self, limit: int = 100) -> list[Escalation]:
        safe_limit = max(1, min(int(limit), 100))
        async with self._db.lock:
            connection = self._db.connect()
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM escalations
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
                return [escalation_from_row(row) for row in rows]
            finally:
                connection.close()
