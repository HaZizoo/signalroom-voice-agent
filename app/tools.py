"""Pydantic-validated tools and deterministic mock telemetry for SignalRoom."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from app.config import E164_PATTERN
from app.models import (
    CreateOrUpdateIncidentArgs,
    DeployInfo,
    EscalateToHumanArgs,
    EscalateToHumanResult,
    Escalation,
    Incident,
    RollbackServiceArgs,
    RollbackServiceResult,
    RunServiceDiagnosticArgs,
    RunServiceDiagnosticResult,
    SendSmsSummaryArgs,
    SendSmsSummaryResult,
    SmsUpdatedData,
    ToolEnvelope,
    ToolError,
    WarmHandoffBrief,
)
from app.pii import mask_phone_for_log, redact_phone_numbers, tokenize_caller_id
from app.state import SERVICE_SEEDS, AppState, iso_z, utcnow
from app.twilio_client import TwilioGateway, TwilioGatewayError

logger = logging.getLogger(__name__)

KNOWN_SERVICE_NAMES: tuple[str, ...] = tuple(SERVICE_SEEDS)
TOOL_NAMES: tuple[str, ...] = (
    "run_service_diagnostic",
    "rollback_service",
    "create_or_update_incident",
    "send_sms_summary",
    "escalate_to_human",
)

_ARG_MODELS: dict[str, type[BaseModel]] = {
    "run_service_diagnostic": RunServiceDiagnosticArgs,
    "rollback_service": RollbackServiceArgs,
    "create_or_update_incident": CreateOrUpdateIncidentArgs,
    "send_sms_summary": SendSmsSummaryArgs,
    "escalate_to_human": EscalateToHumanArgs,
}

TOOL_DESCRIPTIONS: dict[str, str] = {
    "run_service_diagnostic": "Live status, latency, error rate, and deploy for one service.",
    "rollback_service": (
        "Faulted services only. Call confirmed=false, ask caller to press 1 to confirm or 2 "
        "to cancel, then call confirmed=true. Resolves the incident and updates GitHub."
    ),
    "create_or_update_incident": (
        "Open or update the active incident for a service (upsert by service_name)."
    ),
    "send_sms_summary": (
        "Plain-text SMS to the caller on this call for an existing incident_id. "
        "The destination is resolved server-side; never accept a phone number from the model."
    ),
    "escalate_to_human": (
        "Hand off to a human: records the brief, notifies the dashboard, comments on the "
        "linked GitHub issue. Never hangs up."
    ),
}

# Compact parameter schemas keep the five tool definitions small in every request.
# Pydantic models in _ARG_MODELS still enforce every constraint server-side.
TOOL_PARAMETERS: dict[str, dict[str, Any]] = {
    "run_service_diagnostic": {
        "type": "object",
        "properties": {
            "service_name": {"type": "string"},
            "check_type": {
                "type": "string",
                "enum": ["health", "latency", "errors", "deploy", "all"],
            },
        },
        "required": ["service_name", "check_type"],
    },
    "rollback_service": {
        "type": "object",
        "properties": {
            "service_name": {"type": "string"},
            "confirmed": {"type": "boolean", "default": False},
        },
        "required": ["service_name"],
    },
    "create_or_update_incident": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "severity": {"type": "string", "enum": ["sev1", "sev2", "sev3", "sev4"]},
            "service_name": {"type": "string"},
            "summary": {"type": "string"},
            "status": {
                "type": "string",
                "enum": ["open", "investigating", "identified", "monitoring", "resolved"],
            },
        },
        "required": ["title", "severity", "service_name", "summary", "status"],
    },
    "send_sms_summary": {
        "type": "object",
        "properties": {
            "incident_id": {"type": "string", "description": "e.g. INC-001"},
            "message": {
                "type": "string",
                "description": "Plain text; include github_issue_url when present",
            },
        },
        "required": ["incident_id", "message"],
    },
    "escalate_to_human": {
        "type": "object",
        "properties": {
            "reason": {"type": "string"},
            "incident_id": {"type": "string", "description": "Optional, e.g. INC-001"},
            "summary": {"type": "string"},
        },
        "required": ["reason"],
    },
}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": TOOL_DESCRIPTIONS[name],
            "parameters": TOOL_PARAMETERS[name],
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
    call_sid: str | None = None
    caller_hash_salt: str = ""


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
    service = await runtime.state.get_service(args.service_name)
    if service is None:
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
        seed = SERVICE_SEEDS[args.service_name]
        faulted = service.status in {"outage", "degraded"}
        result = RunServiceDiagnosticResult(
            service_name=args.service_name,
            check_type=args.check_type,
            status=service.status,
            latency_ms=service.latency_ms,
            error_rate=service.error_rate,
            recent_deploy=DeployInfo(
                version=service.version,
                deployed_at=checked_at - timedelta(minutes=seed.deploy_age_minutes),
                deployed_by=seed.deployed_by,
                commit=seed.commit,
                status="failed" if faulted else "succeeded",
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


async def _rollback_service(args: RollbackServiceArgs, runtime: ToolRuntime) -> ToolEnvelope:
    service = await runtime.state.get_service(args.service_name)
    if service is None:
        return _error(
            "service_not_found",
            f"Service {args.service_name} is not in the service registry.",
        )
    checked_at = utcnow()
    if not args.confirmed:
        runtime.state.set_pending_rollback(runtime.call_id, args.service_name)
        pending = RollbackServiceResult(
            service_name=args.service_name,
            status=service.status,
            version=service.version,
            confirmation_required=True,
            rolled_back=False,
            checked_at=checked_at,
        )
        return ToolEnvelope(ok=True, result=pending.model_dump(mode="json"))

    runtime.state.clear_pending_rollback(runtime.call_id)
    previous_status = service.status
    previous_version = service.version
    if service.status == "healthy":
        already = RollbackServiceResult(
            service_name=args.service_name,
            status=service.status,
            version=service.version,
            previous_status=previous_status,
            previous_version=previous_version,
            rolled_back=False,
            checked_at=checked_at,
        )
        return ToolEnvelope(ok=True, result=already.model_dump(mode="json"))

    restored = await runtime.state.rollback_service(args.service_name)
    if restored is None:
        return _error("rollback_failed", f"Could not roll back {args.service_name}.")
    await runtime.state.broadcast("service.updated", restored)

    incident_id: str | None = None
    github_issue_url: str | None = None
    existing = await runtime.state.get_active_incident(args.service_name)
    if existing is not None:
        note = (
            f"Rolled back from {previous_version} to {restored.version}; "
            "service is healthy."
        )
        base = existing.summary.strip()
        if len(base) + len(note) + 1 > 1000:
            base = base[: max(0, 1000 - len(note) - 1)].rstrip()
        summary = f"{base} {note}".strip()
        resolved = await _create_or_update_incident(
            CreateOrUpdateIncidentArgs(
                title=existing.title,
                severity=existing.severity,
                service_name=existing.service_name,
                summary=summary,
                status="resolved",
            ),
            runtime,
        )
        if resolved.ok and resolved.result is not None:
            incident_id = resolved.result.get("id")
            github_issue_url = resolved.result.get("github_issue_url")

    result = RollbackServiceResult(
        service_name=args.service_name,
        status=restored.status,
        version=restored.version,
        previous_status=previous_status,
        previous_version=previous_version,
        rolled_back=True,
        incident_id=incident_id,
        github_issue_url=github_issue_url,
        checked_at=checked_at,
    )
    return ToolEnvelope(ok=True, result=result.model_dump(mode="json"))


async def _send_sms_summary(args: SendSmsSummaryArgs, runtime: ToolRuntime) -> ToolEnvelope:
    incident = await runtime.state.get_incident(args.incident_id)
    if incident is None:
        return _error("incident_not_found", f"Incident {args.incident_id} does not exist.")

    # The verified session caller always wins over any model-supplied destination.
    destination = runtime.caller_number or args.to_number
    if not destination:
        return _error(
            "invalid_arguments",
            "Invalid to_number: no verified caller destination is available for this call.",
        )
    is_browser_caller = destination.startswith("client:")
    if not is_browser_caller and not E164_PATTERN.fullmatch(destination):
        return _error(
            "invalid_arguments",
            "Invalid to_number: destination must be E.164 when no session caller exists.",
        )

    message = _sms_message_with_issue_link(args.message, incident.github_issue_url)
    mode: Literal["twilio", "mock"]
    status: Literal["accepted", "mock_sent"]
    if is_browser_caller:
        # Browser Voice SDK callers have no PSTN number: never call the SMS API.
        # Surface the summary in the dashboard SMS log instead.
        provider_message_sid = f"BROWSER-{uuid.uuid4().hex[:12].upper()}"
        mode = "mock"
        status = "mock_sent"
        logger.info(
            "Skipping PSTN SMS for browser caller; summary for %s surfaced in dashboard (sid=%s)",
            args.incident_id,
            provider_message_sid,
        )
    else:
        try:
            provider_message = await runtime.gateway.send_sms(destination, message)
        except TwilioGatewayError as exc:
            safe_error = redact_phone_numbers(str(exc))
            logger.warning("SMS send failed for %s: %s", args.incident_id, safe_error)
            return _error("sms_send_failed", safe_error or "The SMS could not be sent.")
        provider_message_sid = provider_message.sid
        mode = "mock" if runtime.gateway.mode == "mock" else "twilio"
        status = "mock_sent" if mode == "mock" else "accepted"
        if mode == "mock":
            logger.info(
                "Mock SMS summary for %s to %s (sid=%s)",
                args.incident_id,
                mask_phone_for_log(destination),
                provider_message_sid,
            )

    result = SendSmsSummaryResult(
        to_number=destination,
        incident_id=args.incident_id,
        mode=mode,
        provider_message_sid=provider_message_sid,
        status=status,
    )
    await runtime.state.broadcast(
        "sms.updated",
        SmsUpdatedData(
            call_id=runtime.call_id,
            incident_id=args.incident_id,
            to_number=destination,
            message=message,
            mode=result.mode,
            provider_message_sid=result.provider_message_sid,
            status=result.status,
        ),
    )
    return ToolEnvelope(ok=True, result=result.model_dump(mode="json"))


def _github_escalation_comment(
    escalation: Escalation,
    handoff_phone_number: str | None = None,
    brief: WarmHandoffBrief | None = None,
) -> str:
    phone_line = (
        f"- **Handoff number:** {handoff_phone_number}\n"
        if handoff_phone_number
        else ""
    )
    brief_lines = ""
    if brief is not None:
        actions = "; ".join(brief.actions_taken) if brief.actions_taken else "None recorded."
        brief_lines = (
            "### Warm handoff brief\n\n"
            f"- **Incident:** {brief.incident_id or 'none'}\n"
            f"- **Service:** {brief.service_name or 'unknown'}\n"
            f"- **Caller handle:** {brief.caller_handle}\n"
            f"- **Escalation target:** {brief.escalation_target}\n"
            f"- **Actions taken:** {actions}\n\n"
        )
    return (
        "### Human handoff requested\n\n"
        f"- **Reason:** {escalation.reason}\n"
        f"- **Caller:** {escalation.caller_number or 'unknown'}\n"
        f"- **Call SID:** {escalation.call_sid}\n"
        f"{phone_line}"
        f"- **Timestamp:** {iso_z(escalation.created_at)}\n\n"
        "**Handoff summary:**\n\n"
        f"{escalation.summary}\n\n"
        f"{brief_lines}"
    )


def _clip_brief_text(value: object, limit: int) -> str:
    text = "" if value is None else redact_phone_numbers(str(value)).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _describe_handoff_action(
    name: str, args: dict[str, Any], result: dict[str, Any]
) -> str | None:
    service = _clip_brief_text(result.get("service_name") or args.get("service_name"), 64)
    incident_id = _clip_brief_text(result.get("id") or result.get("incident_id"), 32)
    status = _clip_brief_text(result.get("status"), 32)
    if name == "run_service_diagnostic" and service:
        return f"Ran live diagnostic on {service}" + (f" ({status})" if status else "")
    if name == "create_or_update_incident" and incident_id:
        return (
            f"Recorded incident {incident_id}"
            + (f" for {service}" if service else "")
            + (f" ({status})" if status else "")
        )
    if name == "send_sms_summary" and incident_id:
        return f"Sent SMS summary for incident {incident_id}"
    if name == "rollback_service" and service:
        if result.get("rolled_back"):
            return f"Rolled back {service}"
        return f"Queued rollback confirmation for {service}"
    return None


def _history_handoff_actions(history: list[dict[str, Any]]) -> list[str]:
    tool_calls: dict[str, tuple[str, dict[str, Any]]] = {}
    actions: list[str] = []
    for message in history:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "assistant":
            raw_calls = message.get("tool_calls")
            if not isinstance(raw_calls, list):
                continue
            for call in raw_calls:
                if not isinstance(call, dict):
                    continue
                call_id = call.get("id")
                function = call.get("function")
                if not isinstance(call_id, str) or not isinstance(function, dict):
                    continue
                name = function.get("name")
                raw_args = function.get("arguments")
                parsed_args: dict[str, Any] = {}
                if isinstance(raw_args, str):
                    try:
                        loaded = json.loads(raw_args)
                    except json.JSONDecodeError:
                        loaded = None
                    if isinstance(loaded, dict):
                        parsed_args = loaded
                if isinstance(name, str):
                    tool_calls[call_id] = (name, parsed_args)
            continue
        if message.get("role") != "tool":
            continue
        call_id = message.get("tool_call_id")
        if not isinstance(call_id, str):
            continue
        name, args = tool_calls.get(call_id, ("", {}))
        try:
            envelope = json.loads(str(message.get("content") or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(envelope, dict) or not envelope.get("ok"):
            continue
        result = envelope.get("result")
        if not isinstance(result, dict):
            continue
        action = _describe_handoff_action(name, args, result)
        if action:
            actions.append(action)
    return actions


async def _resolve_handoff_service(
    runtime: ToolRuntime, incident: Incident | None, reason: str, summary: str
) -> str | None:
    if incident is not None:
        return incident.service_name
    text = f"{reason} {summary}".lower()
    mentioned = [name for name in KNOWN_SERVICE_NAMES if name in text]
    if mentioned:
        return mentioned[0]
    services = await runtime.state.list_services()
    faulted = [service.service_name for service in services if service.status != "healthy"]
    return faulted[0] if faulted else None


async def _build_warm_handoff_brief(
    *,
    runtime: ToolRuntime,
    incident: Incident | None,
    escalation: Escalation,
    handoff_phone_number: str | None,
    github_issue_number: int | None,
) -> WarmHandoffBrief:
    service_name = await _resolve_handoff_service(
        runtime, incident, escalation.reason, escalation.summary
    )
    actions: list[str] = []
    if runtime.call_sid:
        live = await runtime.state.sessions.get(runtime.call_sid)
        if live is not None:
            actions.extend(_history_handoff_actions(live.history))
    actions.append("Recorded warm handoff brief and notified the live dashboard")
    if incident is not None:
        actions.append(f"Linked incident {incident.id} for {incident.service_name}")
    pending = runtime.state.get_pending_rollback(runtime.call_id)
    if pending:
        actions.append(f"Pending rollback awaiting confirmation on {pending}")
    if github_issue_number is not None:
        actions.append(f"Queued handoff note on GitHub issue #{github_issue_number}")
    if handoff_phone_number:
        actions.append("Routed escalation to the configured on-call handoff line")
    deduped = list(dict.fromkeys(redact_phone_numbers(action) for action in actions))[:12]
    target = (
        "human on-call engineer via configured handoff line"
        if handoff_phone_number
        else "human on-call engineer"
    )
    return WarmHandoffBrief(
        incident_id=escalation.incident_id,
        service_name=service_name,
        caller_handle=tokenize_caller_id(runtime.caller_number or "", runtime.caller_hash_salt),
        summary=_clip_brief_text(escalation.summary or escalation.reason, 1000),
        actions_taken=deduped,
        escalation_target=target,
    )


async def _post_escalation_comment(
    github: Any,
    incident_id: str,
    issue_number: int,
    body: str,
) -> None:
    try:
        await github.add_comment(issue_number, body)
    except Exception as exc:
        logger.warning(
            "GitHub escalation comment failed for %s (#%s): %s",
            incident_id,
            issue_number,
            exc,
        )


async def _escalate_to_human(args: EscalateToHumanArgs, runtime: ToolRuntime) -> ToolEnvelope:
    incident: Incident | None = None
    incident_id = args.incident_id
    if incident_id is not None:
        incident = await runtime.state.get_incident(incident_id)
        if incident is None:
            return _error("incident_not_found", f"Incident {incident_id} does not exist.")
    else:
        incident = await runtime.state.latest_open_incident_for_caller(runtime.caller_number)
        if incident is not None:
            incident_id = incident.id

    call_sid = runtime.call_sid
    if not call_sid:
        record = await runtime.state.get_call_by_id(runtime.call_id)
        call_sid = record.provider_call_sid if record is not None else runtime.call_id

    reason = args.reason.strip()
    summary = args.summary.strip() or reason
    escalation = await runtime.state.create_escalation(
        call_sid=call_sid,
        caller_number=runtime.caller_number,
        incident_id=incident_id,
        reason=reason,
        summary=summary,
    )
    await runtime.state.broadcast("escalation.created", escalation)

    handoff_phone_number = getattr(runtime.state, "escalation_phone_number", None)
    github = getattr(runtime.state, "github", None)
    issue_number: int | None = None
    if (
        incident is not None
        and incident.github_issue_number
        and github is not None
        and getattr(github, "configured", False)
    ):
        issue_number = incident.github_issue_number

    brief = await _build_warm_handoff_brief(
        runtime=runtime,
        incident=incident,
        escalation=escalation,
        handoff_phone_number=handoff_phone_number,
        github_issue_number=issue_number,
    )

    if incident is not None and issue_number is not None and github is not None:
        comment = _github_escalation_comment(escalation, handoff_phone_number, brief)
        task = asyncio.create_task(
            _post_escalation_comment(github, incident.id, issue_number, comment),
            name=f"escalation-comment-{incident.id}-{issue_number}",
        )
        runtime.state.track_task(task)

    result = EscalateToHumanResult(
        status="escalated",
        call_sid=escalation.call_sid,
        caller_number=escalation.caller_number,
        incident_id=escalation.incident_id,
        reason=escalation.reason,
        summary=escalation.summary,
        handoff_phone_number=handoff_phone_number,
        handoff_brief=brief,
        created_at=escalation.created_at,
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
        if name == "rollback_service":
            return await _rollback_service(validated, runtime)  # type: ignore[arg-type]
        if name == "create_or_update_incident":
            return await _create_or_update_incident(validated, runtime)  # type: ignore[arg-type]
        if name == "send_sms_summary":
            return await _send_sms_summary(validated, runtime)  # type: ignore[arg-type]
        if name == "escalate_to_human":
            return await _escalate_to_human(validated, runtime)  # type: ignore[arg-type]
    except Exception:
        logger.exception("Unexpected failure in tool %s", name)
        return _error("tool_error", "The tool failed unexpectedly.")

    return _error("unknown_tool", f"Unknown tool: {str(name)[:80]}.")
