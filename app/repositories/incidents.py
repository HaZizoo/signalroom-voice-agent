"""SQLite queries for incidents."""

from __future__ import annotations

from sqlite3 import Connection

from app.clock import iso_z, parse_iso, utcnow
from app.db import normalize_caller_number
from app.models import CreateOrUpdateIncidentArgs, Incident
from app.repositories.base import Database, incident_from_row


class IncidentRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, incident_id: str) -> Incident | None:
        async with self._db.lock:
            connection = self._db.connect()
            try:
                row = connection.execute(
                    "SELECT * FROM incidents WHERE id = ?", (incident_id,)
                ).fetchone()
                return incident_from_row(row) if row else None
            finally:
                connection.close()

    async def list(self) -> list[Incident]:
        async with self._db.lock:
            connection = self._db.connect()
            try:
                rows = connection.execute(
                    "SELECT * FROM incidents ORDER BY updated_at DESC, rowid DESC"
                ).fetchall()
                return [incident_from_row(row) for row in rows]
            finally:
                connection.close()

    async def get_active(self, service_name: str) -> Incident | None:
        async with self._db.lock:
            connection = self._db.connect()
            try:
                row = connection.execute(
                    """
                    SELECT * FROM incidents
                    WHERE service_name = ? AND status <> 'resolved'
                    LIMIT 1
                    """,
                    (service_name,),
                ).fetchone()
                return incident_from_row(row) if row else None
            finally:
                connection.close()

    async def upsert(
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
        async with self._db.lock:
            connection = self._db.connect()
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
                self._db.rollback_quietly(connection)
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

    async def set_github(
        self,
        incident_id: str,
        *,
        url: str | None,
        number: int | None,
    ) -> Incident | None:
        async with self._db.lock:
            connection = self._db.connect()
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
                return incident_from_row(row) if row else None
            except BaseException:
                self._db.rollback_quietly(connection)
                raise
            finally:
                connection.close()

    @staticmethod
    def caller_count(connection: Connection, caller_key: str | None) -> int:
        if caller_key is None:
            return 0
        row = connection.execute(
            "SELECT call_count FROM caller_profiles WHERE caller_number = ?", (caller_key,)
        ).fetchone()
        return int(row["call_count"]) if row else 0
