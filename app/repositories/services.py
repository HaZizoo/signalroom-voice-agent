"""SQLite queries for the live service fault registry."""

from __future__ import annotations

import sqlite3

from app.clock import iso_z, utcnow
from app.models import ServiceState
from app.repositories.base import Database
from app.services_registry import (
    SERVICE_SEEDS,
    fault_values,
    healthy_values,
    service_from_row,
)


def seed_services(connection: sqlite3.Connection) -> None:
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


class ServiceRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def list(self) -> list[ServiceState]:
        async with self._db.lock:
            connection = self._db.connect()
            try:
                rows = connection.execute("SELECT * FROM service_states").fetchall()
            finally:
                connection.close()
        by_name = {row["service_name"]: service_from_row(row) for row in rows}
        return [by_name[name] for name in SERVICE_SEEDS if name in by_name]

    async def get(self, service_name: str) -> ServiceState | None:
        if service_name not in SERVICE_SEEDS:
            return None
        async with self._db.lock:
            connection = self._db.connect()
            try:
                row = connection.execute(
                    "SELECT * FROM service_states WHERE service_name = ?", (service_name,)
                ).fetchone()
                return service_from_row(row) if row else None
            finally:
                connection.close()

    async def trigger_fault(
        self, service_name: str, fault_type: str = "outage"
    ) -> ServiceState | None:
        values = fault_values(service_name, fault_type)
        if values is None:
            return None
        now_text = iso_z(utcnow())
        async with self._db.lock:
            connection = self._db.connect()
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
                        values.status,
                        values.latency_ms,
                        values.error_rate,
                        values.version,
                        values.status,
                        now_text,
                        service_name,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM service_states WHERE service_name = ?", (service_name,)
                ).fetchone()
                connection.execute("COMMIT")
                return service_from_row(row) if row else None
            except BaseException:
                self._db.rollback_quietly(connection)
                raise
            finally:
                connection.close()

    async def rollback(self, service_name: str) -> ServiceState | None:
        values = healthy_values(service_name)
        if values is None:
            return None
        now_text = iso_z(utcnow())
        async with self._db.lock:
            connection = self._db.connect()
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
                        values.latency_ms,
                        values.error_rate,
                        values.version,
                        now_text,
                        service_name,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM service_states WHERE service_name = ?", (service_name,)
                ).fetchone()
                connection.execute("COMMIT")
                return service_from_row(row) if row else None
            except BaseException:
                self._db.rollback_quietly(connection)
                raise
            finally:
                connection.close()
