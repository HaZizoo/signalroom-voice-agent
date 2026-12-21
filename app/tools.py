"""Pydantic-validated tools and deterministic mock telemetry for SignalRoom."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pydantic import BaseModel, ValidationError

from app.models import (
    CreateOrUpdateIncidentArgs,
    DeployInfo,
    Incident,
    RunServiceDiagnosticArgs,
    RunServiceDiagnosticResult,
    SendSmsSummaryArgs,
    SendSmsSummaryResult,
    SmsUpdatedData,
    ToolEnvelope,
    ToolError,
)
from app.state import AppState, iso_z, utcnow
from app.twilio_client import TwilioGateway, TwilioGatewayError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ServiceFixture:
    status: str
    latency_ms: int
    error_rate: float
    version: str
    deploy_age_minutes: int
    deployed_by: str
    commit: str
    deploy_status: str = "succeeded"


# Deterministic demo telemetry. The first five match SPEC.md; the next four are
# live-demo services with the same realistic shape.
_SERVICE_FIXTURES: dict[str, _ServiceFixture] = {
    "checkout-api": _ServiceFixture(
        status="degraded", latency_ms=842, error_rate=0.064, version="v2.18.0",
        deploy_age_minutes=14, deployed_by="priya.nair", commit="9f3c2a1",
    ),
    "payments-api": _ServiceFixture(
        status="healthy", latency_ms=128, error_rate=0.002, version="v4.7.3",
        deploy_age_minutes=2880, deployed_by="liam.chen", commit="c81d4e2",
    ),
    "auth-service": _ServiceFixture(
        status="healthy", latency_ms=73, error_rate=0.001, version="v6.1.2",
        deploy_age_minutes=720, deployed_by="ana.silva", commit="4be7f10",
    ),
    "notifications-worker": _ServiceFixture(
        status="degraded", latency_ms=410, error_rate=0.031, version="v1.12.1",
        deploy_age_minutes=36, deployed_by="omar.haddad", commit="d2a55c9",
    ),
    "search-api": _ServiceFixture(
        status="healthy", latency_ms=96, error_rate=0.003, version="v3.4.0",
        deploy_age_minutes=7200, deployed_by="mei.tanaka", commit="7af091c",
    ),
    "auth-api": _ServiceFixture(
        status="degraded", latency_ms=615, error_rate=0.047, version="v3.8.1",
        deploy_age_minutes=22, deployed_by="maya.khan", commit="6c1e9a4",
    ),
    "payments-worker": _ServiceFixture(
        status="outage", latency_ms=3120, error_rate=0.812, version="v5.2.0",
        deploy_age_minutes=9, deployed_by="diego.rossi", commit="b7f4d20",
        deploy_status="failed",
    ),
    "postgres-primary": _ServiceFixture(
        status="degraded", latency_ms=18, error_rate=0.021, version="16.3",
        deploy_age_minutes=43200, deployed_by="platform.team", commit="pg16.3",
    ),
    "cdn-edge": _ServiceFixture(
        status="healthy", latency_ms=41, error_rate=0.004, version="edge-2026.12.3",
        deploy_age_minutes=180, deployed_by="nora.ibrahim", commit="a1b2c3d",
    ),
}

KNOWN_SERVICE_NAMES: tuple[str, ...] = tuple(_SERVICE_FIXTURES)
TOOL_NAMES: tuple[str, ...] = (
    "run_service_diagnostic",
    "create_or_update_incident",
    "send_sms_summary",
)

_ARG_MODELS: dict[str, type[BaseModel]] = {
    "run_service_diagnostic": RunServiceDiagnosticArgs,
    "create_or_update_incident": CreateOrUpdateIncidentArgs,
    "send_sms_summary": SendSmsSummaryArgs,
}

TOOL_DESCRIPTIONS: dict[str, str] = {
    "run_service_diagnostic": (
        "Get simulated health telemetry for one service: status, latency, error rate, "
        "and recent deploy information. Use check_type to say what the caller asked about; "
        "the result always includes all fields."
    ),
    "create_or_update_incident": (
        "Create a new active incident for a service, or update the service's existing "
        "active incident. Upsert key is service_name."
    ),
    "send_sms_summary": (
        "Send a plain-text SMS summary for an existing incident. Requires an incident_id "
        "returned by create_or_update_incident or shown in system context."
    ),
}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": TOOL_DESCRIPTIONS[name],
            "parameters": _ARG_MODELS[name].model_json_schema(),
        },
    }
    for name in TOOL_NAMES
]


@dataclass(frozen=True)
class ToolRuntime:
    state: AppState
    gateway: TwilioGateway
    call_id: str
    caller_number: str | None = None


def _error(code: str, message: str) -> ToolEnvelope:
    return ToolEnvelope(ok=False, error=ToolError(code=code, message=message))


def _validation_message(exc: ValidationError) -> str:
    first = exc.errors()[0]
    location = ".".join(str(part) for part in first.get("loc", ())) or "arguments"
    message = str(first.get("msg", "invalid value"))
    return f"Invalid {location}: {message}"


def _parse_arguments(raw: str | dict[str, Any] | Any) -> tuple[dict[str, Any] | None, ToolEnvelope | None]:
    if isinstance(raw, dict):
        return raw, None
    if not isinstance(raw, str):
        return None, _error("invalid_arguments", "Tool arguments must be a JSON object string.")
    if not raw.strip():
        return {}, None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None, _error("invalid_arguments", "Tool arguments are not valid JSON.")
    if not isinstance(parsed, dict):
        return None, _error("invalid_arguments", "Tool arguments must be a JSON object.")
    return parsed, None


async def _run_service_diagnostic(
    args: RunServiceDiagnosticArgs, runtime: ToolRuntime
) -> ToolEnvelope:
    checked_at = utcnow()
    fixture = _SERVICE_FIXTURES.get(args.service_name)
    if fixture is None:
        result = RunServiceDiagnosticResult(
            service_name=args.service_name,
            check_type=args.check_type,
            status="unknown",
            latency_ms=None,
            error_rate=None,
            recent_deploy=None,
            checked_at=checked_at,
        )
    else:
        result = RunServiceDiagnosticResult(
            service_name=args.service_name,
            check_type=args.check_type,
            status=fixture.status,  # type: ignore[arg-type]
            latency_ms=fixture.latency_ms,
            error_rate=fixture.error_rate,
            recent_deploy=DeployInfo(
                version=fixture.version,
                deployed_at=checked_at - timedelta(minutes=fixture.deploy_age_minutes),
                deployed_by=fixture.deployed_by,
                commit=fixture.commit,
                status=fixture.deploy_status,  # type: ignore[arg-type]
            ),
            checked_at=checked_at,
        )
    return ToolEnvelope(ok=True, result=result.model_dump(mode="json"))


def _severity_label(severity: str) -> str:
    if severity.startswith("sev") and len(severity) == 4:
        return f"SEV-{severity[-1]}"
    return severity.upper()


def _github_issue_title(incident: Incident) -> str:
    return f"[{_severity_label(incident.severity)}] {incident.id}: {incident.title}"


def _github_issue_body(incident: Incident) -> str:
    return (
        "## Incident summary\n\n"
        f"- **Service:** {incident.service_name}\n"
        f"- **Severity:** {_severity_label(incident.severity)}\n"
        f"- **Status:** {incident.status}\n"
        f"- **Timestamp:** {iso_z(incident.updated_at)}\n\n"
        "## Summary\n\n"
        f"{incident.summary}\n"
    )


def _github_update_comment(incident: Incident) -> str:
    resolved_note = (
        "Closing this issue because the incident is resolved.\n\n"
        if incident.status == "resolved"
        else ""
    )
    return (
        f"{resolved_note}### Update for {incident.id}\n\n"
        f"- **Title:** {incident.title}\n"
        f"- **Severity:** {_severity_label(incident.severity)}\n"
        f"- **Status:** {incident.status}\n"
        f"- **Updated:** {iso_z(incident.updated_at)}\n\n"
        f"{incident.summary}\n"
    )


def _sms_message_with_issue_link(message: str, issue_url: str | None) -> str:
    if not issue_url or issue_url in message:
        return message
    suffix = f" Issue: {issue_url}"
    limit = 320
    if len(suffix) >= limit:
        return message
    room = limit - len(suffix)
    if len(message) <= room:
        base = message
    else:
        base = message[: max(0, room - 3)].rstrip() + "..."
    return f"{base}{suffix}"


async def _create_or_update_incident(
    args: CreateOrUpdateIncidentArgs, runtime: ToolRuntime
) -> ToolEnvelope:
    existing = await runtime.state.get_active_incident(args.service_name)
    incident: Incident | None = await runtime.state.upsert_incident(
        args, caller_number=runtime.caller_number
    )
    if incident is None:
        return _error(
            "incident_not_found",
            f"No active incident exists for {args.service_name} to resolve.",
        )

    github = getattr(runtime.state, "github", None)
    if github is not None and getattr(github, "configured", False):
        if existing is None:
            try:
                number, url = await github.create_issue(
                    title=_github_issue_title(incident),
                    body=_github_issue_body(incident),
                    labels=[args.severity, args.service_name],
                )
                stored = await runtime.state.set_incident_github(
                    incident.id, url=url, number=number
                )
                if stored is not None:
                    incident = stored
            except Exception as exc:
                logger.warning(
                    "GitHub issue creation failed for %s: %s", incident.id, exc
                )
        elif incident.github_issue_number:
            issue_number = incident.github_issue_number
            try:
                await github.add_comment(issue_number, _github_update_comment(incident))
            except Exception as exc:
                logger.warning(
                    "GitHub comment failed for %s (#%s): %s",
                    incident.id,
                    issue_number,
                    exc,
                )
            if incident.status == "resolved":
                try:
                    await github.close_issue(issue_number)
                except Exception as exc:
                    logger.warning(
                        "GitHub close failed for %s (#%s): %s",
                        incident.id,
                        issue_number,
                        exc,
                    )

    # Commit already happened inside upsert_incident; broadcast only after commit.
    await runtime.state.broadcast("incident.updated", incident)
    return ToolEnvelope(ok=True, result=incident.model_dump(mode="json"))


async def _send_sms_summary(args: SendSmsSummaryArgs, runtime: ToolRuntime) -> ToolEnvelope:
    incident = await runtime.state.get_incident(args.incident_id)
    if incident is None:
        return _error("incident_not_found", f"Incident {args.incident_id} does not exist.")

    message = _sms_message_with_issue_link(args.message, incident.github_issue_url)
    try:
        provider_message = await runtime.gateway.send_sms(args.to_number, message)
    except TwilioGatewayError as exc:
        logger.warning("SMS send failed for %s: %s", args.incident_id, exc)
        return _error("sms_send_failed", str(exc) or "The SMS could not be sent.")

    mode: str = "mock" if runtime.gateway.mode == "mock" else "twilio"
    status = "mock_sent" if mode == "mock" else "accepted"
    if mode == "mock":
        logger.info(
            "Mock SMS summary for %s to %s (sid=%s)",
            args.incident_id,
            args.to_number,
            provider_message.sid,
        )

    result = SendSmsSummaryResult(
        to_number=args.to_number,
        incident_id=args.incident_id,
        mode=mode,  # type: ignore[arg-type]
        provider_message_sid=provider_message.sid,
        status=status,  # type: ignore[arg-type]
    )
    await runtime.state.broadcast(
        "sms.updated",
        SmsUpdatedData(
            call_id=runtime.call_id,
            incident_id=args.incident_id,
            to_number=args.to_number,
            message=message,
            mode=result.mode,
            provider_message_sid=result.provider_message_sid,
            status=result.status,
        ),
    )
    return ToolEnvelope(ok=True, result=result.model_dump(mode="json"))


async def dispatch_tool(
    name: str,
    arguments: str | dict[str, Any] | Any,
    runtime: ToolRuntime,
) -> ToolEnvelope:
    """Validate and execute one tool call. Always returns a safe envelope."""

    if name not in _ARG_MODELS:
        safe_name = str(name)[:80]
        return _error("unknown_tool", f"Unknown tool: {safe_name}.")

    parsed, parse_error = _parse_arguments(arguments)
    if parse_error is not None or parsed is None:
        return parse_error or _error("invalid_arguments", "Tool arguments are invalid.")

    model = _ARG_MODELS[name]
    try:
        validated = model.model_validate(parsed)
    except ValidationError as exc:
        return _error("invalid_arguments", _validation_message(exc))

    try:
        if name == "run_service_diagnostic":
            return await _run_service_diagnostic(validated, runtime)  # type: ignore[arg-type]
        if name == "create_or_update_incident":
            return await _create_or_update_incident(validated, runtime)  # type: ignore[arg-type]
        if name == "send_sms_summary":
            return await _send_sms_summary(validated, runtime)  # type: ignore[arg-type]
    except Exception:
        logger.exception("Unexpected failure in tool %s", name)
        return _error("tool_error", "The tool failed unexpectedly.")

    return _error("unknown_tool", f"Unknown tool: {str(name)[:80]}.")
