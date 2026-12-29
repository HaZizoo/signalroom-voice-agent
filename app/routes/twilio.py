"""Twilio-facing HTTP routes: ConversationRelay TwiML and inbound SMS webhooks."""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from app.clock import utcnow
from app.config import Settings
from app.db import normalize_caller_number
from app.models import (
    CreateOrUpdateIncidentArgs,
    Incident,
    ServiceState,
    SmsReceivedData,
)
from app.routes import error_detail
from app.state import AppState
from app.twilio_client import build_sms_twiml, build_twiml
from app.twilio_security import (
    is_valid_twilio_signature,
    public_request_url,
    signature_validation_enabled,
)

logger = logging.getLogger(__name__)


async def _form_params(request: Request) -> dict[str, str]:
    """Parse a Twilio webhook body without requiring the optional multipart package."""

    content_type = request.headers.get("content-type", "").lower()
    if "application/x-www-form-urlencoded" in content_type or not content_type:
        raw = (await request.body()).decode("utf-8", errors="replace")
        return {key: value for key, value in parse_qsl(raw, keep_blank_values=True)}
    try:
        form = await request.form()
    except Exception:
        return {}
    return {str(key): str(value) for key, value in form.items()}


async def handle_inbound_sms(
    state: AppState, from_raw: str, body: str
) -> SmsReceivedData:
    """Apply STATUS / RESOLVE commands and broadcast the inbound SMS to dashboards."""

    received_at = utcnow()
    caller_key = normalize_caller_number(from_raw)
    text = " ".join(body.split())
    command_token = text.split(" ", 1)[0].upper() if text else ""
    command = "unknown"
    incident_id: str | None = None
    reply: str

    if caller_key is None:
        reply = "I could not read your phone number, so no incident was changed."
        data = SmsReceivedData(
            from_number=from_raw or "unknown",
            body=body,
            command=command,
            incident_id=None,
            reply=reply,
            received_at=received_at,
        )
        await state.broadcast("sms.received", data)
        return data

    resolve_match = re.fullmatch(
        r"RESOLVE(?:\s+(INC-[0-9]{3,}))?", text, flags=re.IGNORECASE
    )
    if resolve_match is not None:
        command = "resolve"
        requested_id = resolve_match.group(1)
        target: Incident | None
        if requested_id:
            target = await state.get_incident(requested_id.upper())
        else:
            target = await state.latest_open_incident_for_caller(caller_key)

        if target is None:
            if requested_id:
                reply = f"Incident {requested_id.upper()} was not found."
            else:
                reply = "You have no open incidents to resolve."
        elif target.status == "resolved":
            incident_id = target.id
            reply = f"Incident {target.id} is already resolved."
        else:
            resolved_args = CreateOrUpdateIncidentArgs(
                title=target.title,
                severity=target.severity,
                service_name=target.service_name,
                summary=target.summary,
                status="resolved",
            )
            resolved = await state.upsert_incident(resolved_args, caller_number=caller_key)
            if resolved is None:
                reply = f"Incident {target.id} could not be resolved."
            else:
                incident_id = resolved.id
                github = getattr(state, "github", None)
                if (
                    resolved.github_issue_number
                    and github is not None
                    and getattr(github, "configured", False)
                ):
                    issue_number = resolved.github_issue_number
                    try:
                        await github.add_comment(
                            issue_number,
                            f"Resolved via SMS from {caller_key}.",
                        )
                    except Exception as exc:
                        logger.warning(
                            "GitHub comment failed for %s (#%s): %s",
                            resolved.id,
                            issue_number,
                            exc,
                        )
                    try:
                        await github.close_issue(issue_number)
                    except Exception as exc:
                        logger.warning(
                            "GitHub close failed for %s (#%s): %s",
                            resolved.id,
                            issue_number,
                            exc,
                        )
                restored: ServiceState | None = None
                service = await state.get_service(resolved.service_name)
                if service is not None and service.status != "healthy":
                    restored = await state.rollback_service(resolved.service_name)
                    if restored is not None:
                        await state.broadcast("service.updated", restored)
                await state.broadcast("incident.updated", resolved)
                if restored is not None:
                    reply = (
                        f"Incident {resolved.id} on {resolved.service_name} is resolved. "
                        "The service is healthy again."
                    )
                else:
                    reply = f"Incident {resolved.id} on {resolved.service_name} is resolved."
    elif command_token == "STATUS":
        command = "status"
        open_incidents = await state.list_open_incidents_for_caller(caller_key)
        if not open_incidents:
            reply = "You have no open incidents."
        else:
            incident_id = open_incidents[0].id
            reply = " ".join(
                f"{incident.id} on {incident.service_name} is {incident.status}."
                for incident in open_incidents[:3]
            )
    else:
        reply = (
            "Send RESOLVE or RESOLVE INC-001 to close an incident, "
            "or STATUS to check open incidents."
        )

    data = SmsReceivedData(
        from_number=caller_key,
        body=body,
        command=command,
        incident_id=incident_id,
        reply=reply,
        received_at=received_at,
    )
    logger.info(
        "Inbound SMS handled command=%s incident_id=%s",
        command,
        incident_id or "none",
        extra={"incident_id": incident_id} if incident_id else None,
    )
    await state.broadcast("sms.received", data)
    return data


def create_router(*, state: AppState, settings: Settings) -> APIRouter:
    router = APIRouter()

    @router.post("/twiml")
    async def twiml(request: Request) -> Response:
        if signature_validation_enabled(settings):
            params = await _form_params(request)
            if not is_valid_twilio_signature(
                settings,
                public_request_url(settings, request),
                params,
                request.headers.get("x-twilio-signature"),
            ):
                raise HTTPException(
                    status_code=403,
                    detail=error_detail("invalid_signature", "Invalid Twilio request signature."),
                )
        return Response(
            content=build_twiml(settings.public_domain, settings),
            media_type="application/xml",
        )

    @router.post("/sms/inbound")
    async def sms_inbound(request: Request) -> Response:
        content_type = request.headers.get("content-type", "").lower()
        from_raw: Any = None
        body_raw: Any = None
        if "application/json" in content_type:
            if signature_validation_enabled(settings):
                raise HTTPException(
                    status_code=403,
                    detail=error_detail(
                        "invalid_signature",
                        "Twilio SMS webhooks must be form-encoded and signed.",
                    ),
                )
            try:
                payload = await request.json()
            except Exception:
                payload = None
            if isinstance(payload, dict):
                from_raw = payload.get("From", payload.get("from", payload.get("from_number")))
                body_raw = payload.get("Body", payload.get("body"))
        else:
            params = await _form_params(request)
            if signature_validation_enabled(settings):
                if not is_valid_twilio_signature(
                    settings,
                    public_request_url(settings, request),
                    params,
                    request.headers.get("x-twilio-signature"),
                ):
                    raise HTTPException(
                        status_code=403,
                        detail=error_detail(
                            "invalid_signature", "Invalid Twilio request signature."
                        ),
                    )
            from_raw = params.get("From") or params.get("from")
            body_raw = params.get("Body") or params.get("body")
        data = await handle_inbound_sms(state, str(from_raw or ""), str(body_raw or ""))
        return Response(content=build_sms_twiml(data.reply), media_type="application/xml")

    return router
