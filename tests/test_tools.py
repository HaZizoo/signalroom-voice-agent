"""Direct tool validation, telemetry, persistence, and SMS tests."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from app.config import GuardrailSettings
from app.models import (
    CreateOrUpdateIncidentArgs,
    RunServiceDiagnosticArgs,
    SendSmsSummaryArgs,
)
from app.state import AppState
from app.tools import KNOWN_SERVICE_NAMES, ToolRuntime, dispatch_tool
from app.twilio_client import MockTwilioGateway
from conftest import FailingGateway, MOCK_SMS_SID_RE

EXPECTED_FIXTURES = {
    "checkout-api": ("healthy", 214, 0.004),
    "payments-api": ("healthy", 128, 0.002),
    "auth-service": ("healthy", 73, 0.001),
    "notifications-worker": ("healthy", 54, 0.002),
    "search-api": ("healthy", 96, 0.003),
    "auth-api": ("healthy", 112, 0.003),
    "payments-worker": ("healthy", 128, 0.002),
    "postgres-primary": ("healthy", 18, 0.002),
    "cdn-edge": ("healthy", 41, 0.004),
    "auth-gateway": ("healthy", 68, 0.001),
}


@pytest.fixture
def tool_env(tmp_path: Path):
    state = AppState(tmp_path / "tools.db", GuardrailSettings())
    gateway = MockTwilioGateway()
    runtime = ToolRuntime(state=state, gateway=gateway, call_id="call_test_001")
    return state, gateway, runtime


@pytest.mark.asyncio
async def test_diagnostic_fixtures_are_deterministic_and_unknown_is_null(tool_env):
    _, _, runtime = tool_env
    assert set(KNOWN_SERVICE_NAMES) == set(EXPECTED_FIXTURES)

    for service_name, (status, latency, error_rate) in EXPECTED_FIXTURES.items():
        envelope = await dispatch_tool(
            "run_service_diagnostic",
            json.dumps({"service_name": service_name, "check_type": "all"}),
            runtime,
        )
        assert envelope.ok is True, envelope.error
        result = envelope.result
        assert result is not None
        assert result["service_name"] == service_name
        assert result["check_type"] == "all"
        assert result["status"] == status
        assert result["latency_ms"] == latency
        assert result["error_rate"] == error_rate
        assert isinstance(result["error_rate"], float)

        deploy = result["recent_deploy"]
        assert deploy is not None
        assert set(deploy) == {"version", "deployed_at", "deployed_by", "commit", "status"}
        assert deploy["status"] in {"succeeded", "failed", "in_progress"}
        assert result["checked_at"].endswith("Z")
        assert deploy["deployed_at"].endswith("Z")

    echo = await dispatch_tool(
        "run_service_diagnostic",
        {"service_name": "cdn-edge", "check_type": "deploy"},
        runtime,
    )
    assert echo.ok and echo.result["check_type"] == "deploy"
    assert echo.result["status"] == "healthy"

    unknown = await dispatch_tool(
        "run_service_diagnostic",
        {"service_name": "billing-api", "check_type": "latency"},
        runtime,
    )
    assert unknown.ok is True
    assert unknown.result is not None
    assert unknown.result["status"] == "unknown"
    assert unknown.result["latency_ms"] is None
    assert unknown.result["error_rate"] is None
    assert unknown.result["recent_deploy"] is None
    assert unknown.result["checked_at"].endswith("Z")


@pytest.mark.asyncio
async def test_diagnostic_and_tool_arguments_fail_validation_safely(tool_env):
    _, _, runtime = tool_env

    bad_check = await dispatch_tool(
        "run_service_diagnostic",
        {"service_name": "auth-api", "check_type": "vibes"},
        runtime,
    )
    assert bad_check.ok is False
    assert bad_check.result is None
    assert bad_check.error is not None
    assert bad_check.error.code == "invalid_arguments"

    extra_field = await dispatch_tool(
        "run_service_diagnostic",
        {"service_name": "auth-api", "check_type": "health", "verbose": True},
        runtime,
    )
    assert extra_field.error is not None
    assert extra_field.error.code == "invalid_arguments"

    bad_service = await dispatch_tool(
        "run_service_diagnostic",
        {"service_name": "Auth-API", "check_type": "health"},
        runtime,
    )
    assert bad_service.error is not None
    assert bad_service.error.code == "invalid_arguments"

    malformed = await dispatch_tool("run_service_diagnostic", '{"service_name": ', runtime)
    assert malformed.error is not None
    assert malformed.error.code == "invalid_arguments"

    unknown_tool = await dispatch_tool("delete_everything", {}, runtime)
    assert unknown_tool.error is not None
    assert unknown_tool.error.code == "unknown_tool"


@pytest.mark.asyncio
async def test_incident_upsert_resolve_ids_and_sqlite_persistence(tool_env):
    state, _, runtime = tool_env
    first_args = CreateOrUpdateIncidentArgs(
        title="Checkout errors rising",
        severity="sev2",
        service_name="checkout-api",
        summary="Error rate is 6.4 percent after a recent deploy.",
        status="open",
    )

    created = await dispatch_tool(
        "create_or_update_incident", first_args.model_dump(mode="json"), runtime
    )
    assert created.ok and created.result is not None
    assert created.result["id"] == "INC-001"
    assert created.result["status"] == "open"
    assert created.result["created_at"] == created.result["updated_at"]
    created_at = created.result["created_at"]

    update_args = CreateOrUpdateIncidentArgs(
        title="Checkout errors after deploy",
        severity="sev1",
        service_name="checkout-api",
        summary="Rollback is under review for checkout API.",
        status="investigating",
    )
    updated = await dispatch_tool(
        "create_or_update_incident", update_args.model_dump(mode="json"), runtime
    )
    assert updated.ok and updated.result is not None
    assert updated.result["id"] == "INC-001"
    assert updated.result["severity"] == "sev1"
    assert updated.result["status"] == "investigating"
    assert updated.result["title"] == "Checkout errors after deploy"
    assert updated.result["created_at"] == created_at
    assert updated.result["updated_at"] >= created_at

    second = await dispatch_tool(
        "create_or_update_incident",
        {
            "title": "Auth tokens failing",
            "severity": "sev3",
            "service_name": "auth-api",
            "summary": "Token validation latency is elevated.",
            "status": "open",
        },
        runtime,
    )
    assert second.ok and second.result["id"] == "INC-002"

    resolved = await dispatch_tool(
        "create_or_update_incident",
        {
            "title": "Checkout errors after deploy",
            "severity": "sev1",
            "service_name": "checkout-api",
            "summary": "Rollback completed and metrics recovered.",
            "status": "resolved",
        },
        runtime,
    )
    assert resolved.ok and resolved.result["id"] == "INC-001"
    assert resolved.result["status"] == "resolved"

    # A resolved incident does not block a new incident for the same service.
    third = await dispatch_tool(
        "create_or_update_incident",
        {
            "title": "Checkout latency spike",
            "severity": "sev2",
            "service_name": "checkout-api",
            "summary": "A new latency spike needs investigation.",
            "status": "open",
        },
        runtime,
    )
    assert third.ok and third.result["id"] == "INC-003"

    missing = await dispatch_tool(
        "create_or_update_incident",
        {
            "title": "CDN errors",
            "severity": "sev3",
            "service_name": "cdn-edge",
            "summary": "Trying to resolve an incident that does not exist.",
            "status": "resolved",
        },
        runtime,
    )
    assert missing.ok is False
    assert missing.error is not None
    assert missing.error.code == "incident_not_found"

    active_checkout = [
        incident
        for incident in await state.list_incidents()
        if incident.service_name == "checkout-api" and incident.status != "resolved"
    ]
    assert [incident.id for incident in active_checkout] == ["INC-003"]

    # A fresh state object on the same SQLite file sees all incidents.
    restarted = AppState(state.db_path, GuardrailSettings())
    persisted = {incident.id: incident for incident in await restarted.list_incidents()}
    assert set(persisted) == {"INC-001", "INC-002", "INC-003"}
    assert persisted["INC-001"].status == "resolved"
    assert persisted["INC-003"].service_name == "checkout-api"

    # IDs are monotonic and never reused after a restart.
    fourth = await dispatch_tool(
        "create_or_update_incident",
        {
            "title": "Search results missing",
            "severity": "sev4",
            "service_name": "search-api",
            "summary": "Search results are missing for one tenant.",
            "status": "open",
        },
        ToolRuntime(state=restarted, gateway=MockTwilioGateway(), call_id="call_test_002"),
    )
    assert fourth.ok and fourth.result["id"] == "INC-004"


@pytest.mark.asyncio
async def test_sms_tool_mock_logging_and_failure_paths(tool_env, caplog):
    state, gateway, runtime = tool_env
    caplog.set_level(logging.INFO, logger="app.tools")

    missing = await dispatch_tool(
        "send_sms_summary",
        {
            "to_number": "+15550100001",
            "incident_id": "INC-999",
            "message": "There is no such incident.",
        },
        runtime,
    )
    assert missing.ok is False
    assert missing.error is not None
    assert missing.error.code == "incident_not_found"

    created = await dispatch_tool(
        "create_or_update_incident",
        {
            "title": "Auth tokens failing",
            "severity": "sev2",
            "service_name": "auth-api",
            "summary": "Token validation latency is elevated.",
            "status": "investigating",
        },
        runtime,
    )
    assert created.ok and created.result["id"] == "INC-001"

    sms_args = SendSmsSummaryArgs(
        to_number="+15550100001",
        incident_id="INC-001",
        message="Auth API is degraded. Incident INC-001 is investigating.",
    )
    sent = await dispatch_tool("send_sms_summary", sms_args.model_dump(mode="json"), runtime)
    assert sent.ok and sent.result is not None
    assert sent.result["mode"] == "mock"
    assert sent.result["status"] == "mock_sent"
    assert sent.result["incident_id"] == "INC-001"
    assert sent.result["to_number"] == "+15550100001"
    assert MOCK_SMS_SID_RE.fullmatch(sent.result["provider_message_sid"])
    assert "Mock SMS summary for INC-001" in caplog.text

    bad_number = await dispatch_tool(
        "send_sms_summary",
        {"to_number": "5550100", "incident_id": "INC-001", "message": "Bad number."},
        runtime,
    )
    assert bad_number.ok is False
    assert bad_number.error is not None
    assert bad_number.error.code == "invalid_arguments"

    failing_gateway = FailingGateway()
    failing_runtime = ToolRuntime(state=state, gateway=failing_gateway, call_id="call_test_003")
    failed = await dispatch_tool("send_sms_summary", sms_args.model_dump(mode="json"), failing_runtime)
    assert failed.ok is False
    assert failed.result is None
    assert failed.error is not None
    assert failed.error.code == "sms_send_failed"
    assert failing_gateway.sms_attempts == 1
    assert gateway.mode == "mock"


@pytest.mark.asyncio
async def test_diagnostic_args_model_is_strict():
    args = RunServiceDiagnosticArgs(service_name="auth-api", check_type="health")
    assert args.model_dump() == {"service_name": "auth-api", "check_type": "health"}
    with pytest.raises(Exception):
        RunServiceDiagnosticArgs(service_name="auth-api", check_type="health", extra="no")
