"""SQLite migrations, caller memory types, and the async GitHub issues client."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from app.config import E164_PATTERN, GITHUB_REPO_PATTERN
from app.models import Incident

GITHUB_API_BASE = "https://api.github.com"
GITHUB_TIMEOUT_SECONDS = 5.0


def normalize_caller_number(value: str | None) -> str | None:
    """Normalize a phone number to E.164, or return None when it is not valid."""

    if not value:
        return None
    cleaned = re.sub(r"[\s().\-]", "", value.strip())
    if not cleaned:
        return None
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    if not cleaned.startswith("+"):
        if not cleaned.isdigit():
            return None
        cleaned = "+" + cleaned
    elif not cleaned[1:].isdigit():
        return None
    return cleaned if E164_PATTERN.fullmatch(cleaned) else None


@dataclass(frozen=True)
class CallerProfile:
    caller_number: str
    call_count: int = 0
    last_call_at: datetime | None = None
    last_summary: str | None = None
    last_incident_id: str | None = None


@dataclass(frozen=True)
class CallerMemory:
    caller_number: str | None = None
    prior_call_count: int = 0
    last_call_at: datetime | None = None
    last_summary: str | None = None
    last_incident_id: str | None = None
    open_incidents: tuple[Incident, ...] = ()

    @property
    def returning(self) -> bool:
        return self.caller_number is not None and self.prior_call_count > 0


_CALLER_PROFILES_SCHEMA = """
CREATE TABLE IF NOT EXISTS caller_profiles (
    caller_number TEXT PRIMARY KEY,
    last_call_at TEXT,
    call_count INTEGER NOT NULL DEFAULT 0,
    last_summary TEXT,
    last_incident_id TEXT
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


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def _ensure_column(
    connection: sqlite3.Connection, table: str, column: str, definition: str
) -> None:
    if column not in _table_columns(connection, table):
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def migrate_schema(connection: sqlite3.Connection) -> None:
    """Add Week 1 and Week 3 columns and tables to new and existing SQLite databases."""

    connection.executescript(_CALLER_PROFILES_SCHEMA)
    _ensure_column(connection, "incidents", "github_issue_url", "TEXT")
    _ensure_column(connection, "incidents", "github_issue_number", "INTEGER")
    _ensure_column(connection, "incidents", "caller_number", "TEXT")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_incidents_caller ON incidents(caller_number)"
    )
    _ensure_column(connection, "calls", "returning_caller", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(connection, "calls", "prior_call_count", "INTEGER NOT NULL DEFAULT 0")


class GitHubError(RuntimeError):
    """Raised when a GitHub REST call fails or is not configured."""


class GitHubIssuesClient:
    """Small async GitHub REST client for incident issues."""

    def __init__(
        self,
        *,
        token: str,
        repo: str,
        timeout: float = GITHUB_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token = (token or "").strip()
        self._repo = (repo or "").strip()
        self._timeout = timeout
        self._transport = transport
        self._client = client
        self._owns_client = client is None

    @property
    def configured(self) -> bool:
        return bool(self._token) and bool(GITHUB_REPO_PATTERN.fullmatch(self._repo))

    @property
    def repo(self) -> str:
        return self._repo

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "SignalRoom",
        }

    @property
    def _issues_url(self) -> str:
        return f"/repos/{self._repo}/issues"

    def _get_client(self) -> httpx.AsyncClient:
        """Lazily create one shared AsyncClient so connections are reused across calls."""

        if self._client is None or (self._client.is_closed and self._owns_client):
            self._client = httpx.AsyncClient(
                base_url=GITHUB_API_BASE,
                timeout=self._timeout,
                headers=self._headers(),
                transport=self._transport,
            )
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        """Close the shared client. Injected clients belong to their caller."""

        client = self._client
        if client is not None and self._owns_client and not client.is_closed:
            await client.aclose()
        self._client = None if self._owns_client else self._client

    async def _request(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        if not self.configured:
            raise GitHubError("GitHub integration is not configured.")
        try:
            client = self._get_client()
            response = await client.request(
                method,
                url,
                json=json_body,
                headers=self._headers(),
            )
            response.raise_for_status()
            return response
        except httpx.TimeoutException as exc:
            raise GitHubError("GitHub request timed out.") from exc
        except httpx.HTTPStatusError as exc:
            raise GitHubError(f"GitHub API returned status {exc.response.status_code}.") from exc
        except httpx.HTTPError as exc:
            raise GitHubError("GitHub request failed.") from exc

    async def create_issue(self, *, title: str, body: str, labels: list[str]) -> tuple[int, str]:
        response = await self._request(
            "POST",
            self._issues_url,
            json_body={"title": title, "body": body, "labels": labels},
        )
        try:
            payload = response.json()
            number = int(payload["number"])
            url = str(payload["html_url"])
        except (ValueError, KeyError, TypeError) as exc:
            raise GitHubError("GitHub returned an unexpected issue payload.") from exc
        return number, url

    async def add_comment(self, issue_number: int, body: str) -> None:
        await self._request(
            "POST",
            f"{self._issues_url}/{issue_number}/comments",
            json_body={"body": body},
        )

    async def close_issue(self, issue_number: int) -> None:
        await self._request(
            "PATCH",
            f"{self._issues_url}/{issue_number}",
            json_body={"state": "closed"},
        )
