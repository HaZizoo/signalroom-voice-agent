"""GitHub issue sync tests with mocked httpx transports."""

from __future__ import annotations

import json
import logging
import sqlite3

import httpx
import pytest

from app.config import GuardrailSettings
from app.db import GitHubIssuesClient, normalize_caller_number
from app.state import AppState
from app.tools import ToolRuntime, dispatch_tool
from app.twilio_client import MockTwilioGateway
from conftest import make_settings

ISSUE_URL = "https://github.com/acme/signalroom/issues/12"


class RecordingGateway(MockTwilioGateway):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_sms(self, to_number: str, body: str):
        self.sent.append((to_number, body))
        return await super().send_sms(to_number, body)


def _make_handler(requests: list[httpx.Request], *, fail: bool = False):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if fail:
            raise httpx.ConnectTimeout("timed out", request=request)
        if request.method == "POST" and request.url.path.endswith("/issues"):
            return httpx.Response(201, json={"number": 12, "html_url": ISSUE_URL})
        if request.method == "POST" and request.url.path.endswith("/comments"):
            return httpx.Response(201, json={"id": 101})
        if request.method == "PATCH" and request.url.path.endswith("/issues/12"):
            return httpx.Response(
                200, json={"number": 12, "state": "closed", "html_url": ISSUE_URL}
            )
        return httpx.Response(404, json={"message": "Not Found"})

    return handler


def _runtime(tmp_path, *, github=None, caller_number="+15550100011"):
    gateway = RecordingGateway()
    state = AppState(tmp_path / "gh.db", GuardrailSettings(), github=github)
    runtime = ToolRuntime(
        state=state,
        gateway=gateway,
        call_id="call_gh_1",
        caller_number=caller_number,
    )
    return state, gateway, runtime


def _incident_args(**overrides):
    values = {
        "title": "Payments worker outage",
        "severity": "sev1",
        "service_name": "payments-worker",
        "summary": "Error rate is 81.2% on v5.2.",
        "status": "open",
    }
    values.update(overrides)
    return values


@pytest.mark.asyncio
async def test_github_issue_created_and_stored(tmp_path):
    requests: list[httpx.Request] = []
    github = GitHubIssuesClient(
        token="tok",
        repo="acme/signalroom",
        transport=httpx.MockTransport(_make_handler(requests)),
    )
    state, _, runtime = _runtime(tmp_path, github=github)

    created = await dispatch_tool(
        "create_or_update_incident", _incident_args(), runtime
    )
    assert created.ok and created.result is not None
    assert created.result["id"] == "INC-001"
    assert created.result["github_issue_url"] == ISSUE_URL
    assert created.result["github_issue_number"] == 12

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.github.com/repos/acme/signalroom/issues"
    assert request.headers["authorization"] == "Bearer tok"
    assert request.headers["accept"] == "application/vnd.github+json"
    body = json.loads(request.content)
    assert body["title"] == "[SEV-1] INC-001: Payments worker outage"
    assert body["labels"] == ["sev1", "payments-worker"]
    assert "payments-worker" in body["body"]
    assert "SEV-1" in body["body"]
    assert "open" in body["body"]
    assert "Error rate is 81.2% on v5.2." in body["body"]
    assert "**Timestamp:**" in body["body"]

    stored = await state.get_incident("INC-001")
    assert stored is not None
    assert stored.github_issue_url == ISSUE_URL
    assert stored.github_issue_number == 12


@pytest.mark.asyncio
async def test_github_update_comments_and_closes_on_resolve(tmp_path):
    requests: list[httpx.Request] = []
    github = GitHubIssuesClient(
        token="tok",
        repo="acme/signalroom",
        transport=httpx.MockTransport(_make_handler(requests)),
    )
    state, _, runtime = _runtime(tmp_path, github=github)

    created = await dispatch_tool("create_or_update_incident", _incident_args(), runtime)
    assert created.ok and created.result["github_issue_url"] == ISSUE_URL

    updated = await dispatch_tool(
        "create_or_update_incident",
        _incident_args(status="investigating", summary="Rollback is under review."),
        runtime,
    )
    assert updated.ok and updated.result is not None
    assert updated.result["github_issue_url"] == ISSUE_URL
    assert updated.result["github_issue_number"] == 12
    assert requests[1].method == "POST"
    assert requests[1].url.path == "/repos/acme/signalroom/issues/12/comments"
    comment = json.loads(requests[1].content)["body"]
    assert "investigating" in comment
    assert "Rollback is under review." in comment

    resolved = await dispatch_tool(
        "create_or_update_incident",
        _incident_args(status="resolved", summary="Rollback completed and metrics recovered."),
        runtime,
    )
    assert resolved.ok and resolved.result is not None
    assert resolved.result["status"] == "resolved"
    assert resolved.result["github_issue_url"] == ISSUE_URL
    assert requests[2].method == "POST"
    assert requests[2].url.path == "/repos/acme/signalroom/issues/12/comments"
    assert "resolved" in json.loads(requests[2].content)["body"]
    assert requests[3].method == "PATCH"
    assert requests[3].url.path == "/repos/acme/signalroom/issues/12"
    assert json.loads(requests[3].content) == {"state": "closed"}
    assert len(requests) == 4

    stored = await state.get_incident("INC-001")
    assert stored is not None and stored.status == "resolved"
    assert stored.github_issue_url == ISSUE_URL


@pytest.mark.asyncio
async def test_sms_includes_github_issue_link(tmp_path):
    requests: list[httpx.Request] = []
    github = GitHubIssuesClient(
        token="tok",
        repo="acme/signalroom",
        transport=httpx.MockTransport(_make_handler(requests)),
    )
    _, gateway, runtime = _runtime(tmp_path, github=github)

    created = await dispatch_tool("create_or_update_incident", _incident_args(), runtime)
    assert created.ok

    sent = await dispatch_tool(
        "send_sms_summary",
        {
            "to_number": "+15550100011",
            "incident_id": "INC-001",
            "message": "A" * 300,
        },
        runtime,
    )
    assert sent.ok and sent.result["status"] == "mock_sent"
    body = gateway.sent[0][1]
    assert f"Issue: {ISSUE_URL}" in body
    assert len(body) <= 320


@pytest.mark.asyncio
async def test_github_failures_and_missing_credentials_never_fail_tools(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="app.tools")

    failing_requests: list[httpx.Request] = []
    failing = GitHubIssuesClient(
        token="tok",
        repo="acme/signalroom",
        transport=httpx.MockTransport(_make_handler(failing_requests, fail=True)),
    )
    _, _, failing_runtime = _runtime(tmp_path / "fail", github=failing)
    created = await dispatch_tool(
        "create_or_update_incident", _incident_args(), failing_runtime
    )
    assert created.ok and created.result is not None
    assert created.result["github_issue_url"] is None
    assert created.result["github_issue_number"] is None
    assert len(failing_requests) == 1
    assert "GitHub issue creation failed for INC-001" in caplog.text

    unconfigured_requests: list[httpx.Request] = []
    unconfigured = GitHubIssuesClient(
        token="",
        repo="",
        transport=httpx.MockTransport(_make_handler(unconfigured_requests)),
    )
    _, _, unconfigured_runtime = _runtime(tmp_path / "off", github=unconfigured)
    created_off = await dispatch_tool(
        "create_or_update_incident",
        _incident_args(service_name="auth-api", title="Auth API token failures"),
        unconfigured_runtime,
    )
    assert created_off.ok and created_off.result["github_issue_url"] is None
    assert unconfigured_requests == []

    partial_requests: list[httpx.Request] = []

    def partial_handler(request: httpx.Request) -> httpx.Response:
        partial_requests.append(request)
        if request.method == "POST" and request.url.path.endswith("/issues"):
            return httpx.Response(201, json={"number": 12, "html_url": ISSUE_URL})
        return httpx.Response(500, json={"message": "boom"})

    partial = GitHubIssuesClient(
        token="tok",
        repo="acme/signalroom",
        transport=httpx.MockTransport(partial_handler),
    )
    _, _, partial_runtime = _runtime(tmp_path / "partial", github=partial)
    created_partial = await dispatch_tool(
        "create_or_update_incident", _incident_args(), partial_runtime
    )
    assert created_partial.ok and created_partial.result["github_issue_url"] == ISSUE_URL
    resolved = await dispatch_tool(
        "create_or_update_incident",
        _incident_args(status="resolved", summary="Rollback completed."),
        partial_runtime,
    )
    assert resolved.ok and resolved.result["status"] == "resolved"
    assert "GitHub comment failed for INC-001 (#12)" in caplog.text
    assert "GitHub close failed for INC-001 (#12)" in caplog.text


def test_github_settings_validation_and_app_wiring(client_factory):
    assert make_settings(github_token="tok", github_repo="acme/signalroom").github_configured is True
    assert make_settings(github_token="tok", github_repo="").github_configured is False
    assert make_settings(github_token="", github_repo="acme/signalroom").github_configured is False
    with pytest.raises(Exception):
        make_settings(github_token="tok", github_repo="acme")

    client, app = client_factory(
        settings=make_settings(github_token="tok", github_repo="acme/signalroom")
    )
    with client:
        assert app.state.github.configured is True
        assert app.state.github.repo == "acme/signalroom"


def test_normalize_caller_number():
    assert normalize_caller_number(" +1 (555) 010-0011 ") == "+15550100011"
    assert normalize_caller_number("0015550100011") == "+15550100011"
    assert normalize_caller_number("not-a-number") is None
    assert normalize_caller_number("") is None
    assert normalize_caller_number(None) is None


@pytest.mark.asyncio
async def test_existing_database_is_migrated_with_new_columns(tmp_path):
    db_path = tmp_path / "legacy.db"
    connection = sqlite3.connect(db_path)
    connection.executescript(
        """
        CREATE TABLE calls (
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
        CREATE TABLE incidents (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            severity TEXT NOT NULL,
            service_name TEXT NOT NULL,
            summary TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
        INSERT INTO incidents VALUES (
            'INC-001', 'Legacy incident', 'sev2', 'checkout-api', 'Legacy summary text.',
            'open', '2026-12-19T12:00:00.000Z', '2026-12-19T12:00:00.000Z'
        );
        """
    )
    connection.commit()
    connection.close()

    state = AppState(db_path, GuardrailSettings())
    incidents = await state.list_incidents()
    assert len(incidents) == 1
    assert incidents[0].id == "INC-001"
    assert incidents[0].github_issue_url is None
    assert incidents[0].github_issue_number is None

    memory = await state.get_caller_memory("+15550100011")
    assert memory.prior_call_count == 0
    profile = await state.record_call_memory("+15550100011", summary="First call.")
    assert profile is not None and profile.call_count == 1
