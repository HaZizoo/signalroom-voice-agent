"""Dashboard JSON API: read models, outbound calls, and Chaos Switch."""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from twilio.jwt.access_token import AccessToken
from twilio.jwt.access_token.grants import VoiceGrant

from app.clock import utcnow
from app.config import GuardrailSettings, Settings
from app.models import (
    CallListResponse,
    ChaosTriggerRequest,
    ChaosTriggerResponse,
    IncidentListResponse,
    OutboundCallRequest,
    OutboundCallResponse,
    ServiceListResponse,
    ServiceState,
    VoiceTokenResponse,
)
from app.routes import error_detail
from app.simulator import run_mock_call
from app.state import AppState
from app.twilio_client import TwilioGateway, TwilioGatewayError
from app.voice_agent import VoiceAgent

logger = logging.getLogger(__name__)


def create_router(
    *,
    state: AppState,
    settings: Settings,
    gateway: TwilioGateway,
    agent: VoiceAgent,
    guardrails: GuardrailSettings,
) -> APIRouter:
    router = APIRouter()
    browser_call_reason = (
        "Browser calling activates once Twilio API Key & TwiML App SID are "
        "configured in live mode."
    )

    def _provided_demo_token(request: Request) -> str:
        provided = request.headers.get("x-demo-token", "").strip()
        if not provided:
            authorization = request.headers.get("authorization", "").strip()
            if authorization.lower().startswith("bearer "):
                provided = authorization[7:].strip()
        return provided

    def _enforce_demo_token(request: Request, *, message: str) -> None:
        if not settings.demo_token_enabled:
            return
        expected = settings.demo_access_token.get_secret_value().strip()
        provided = _provided_demo_token(request)
        if not provided or not secrets.compare_digest(provided, expected):
            raise HTTPException(
                status_code=401,
                detail=error_detail("demo_token_required", message),
                headers={"WWW-Authenticate": "Bearer"},
            )

    def _enforce_outbound_guards(request: Request, to_number: str) -> None:
        _enforce_demo_token(
            request,
            message=(
                "A valid X-Demo-Token or Bearer token is required for outbound actions."
            ),
        )
        prefixes = settings.allowed_phone_prefix_list
        if prefixes and not any(to_number.startswith(prefix) for prefix in prefixes):
            raise HTTPException(
                status_code=403,
                detail=error_detail(
                    "phone_prefix_not_allowed",
                    "This destination country prefix is not allowed for outbound calls.",
                ),
            )

    async def _reserve_outbound(to_number: str) -> None:
        """Enforce daily, global, and per-number pacing before anything else happens."""

        if await state.outbound_calls_today() >= guardrails.outbound_daily_cap:
            raise HTTPException(
                status_code=429,
                detail=error_detail(
                    "outbound_daily_cap_reached",
                    "The daily outbound call cap has been reached. Try again tomorrow.",
                ),
                headers={"Retry-After": "3600"},
            )
        global_ok, global_retry = await state.check_outbound_global_rate_limit(record=False)
        if not global_ok:
            raise HTTPException(
                status_code=429,
                detail=error_detail(
                    "outbound_global_rate_limited",
                    "Too many outbound calls right now. Try again shortly.",
                ),
                headers={"Retry-After": str(global_retry)},
            )
        allowed, retry_after = await state.check_outbound_rate_limit(to_number)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=error_detail(
                    "outbound_rate_limited",
                    "Too many outbound calls to this number. Try again later.",
                ),
                headers={"Retry-After": str(retry_after)},
            )
        await state.check_outbound_global_rate_limit()

    async def _place_outbound_call(
        to_number: str, *, alert_service: ServiceState | None = None
    ) -> Any:
        try:
            provider_call = await gateway.place_call(to_number)
        except TwilioGatewayError as exc:
            raise HTTPException(
                status_code=502,
                detail=error_detail(
                    "twilio_error",
                    str(exc) or "The call provider rejected the request.",
                ),
            ) from exc
        except Exception as exc:
            logger.exception("Unexpected outbound call gateway error")
            raise HTTPException(
                status_code=502,
                detail=error_detail("twilio_error", "The call provider rejected the request."),
            ) from exc

        is_mock = settings.twilio_mock_mode
        memory = await state.get_caller_memory(to_number)
        call = await state.create_call(
            provider_call_sid=provider_call.sid,
            direction="outbound",
            mode="mock" if is_mock else "twilio",
            from_number=None if is_mock else (settings.twilio_phone_number or None),
            to_number=to_number,
            status="queued",
            started_at=utcnow(),
            returning_caller=memory.returning,
            prior_call_count=memory.prior_call_count,
        )
        await state.broadcast("call.updated", call)

        if is_mock:
            task = asyncio.create_task(
                run_mock_call(
                    state,
                    agent,
                    call.provider_call_sid,
                    alert_service=alert_service,
                ),
                name=f"mock-call-{call.provider_call_sid[-6:]}",
            )
            state.track_task(task)

        return call

    @router.post("/api/voice/token")
    async def create_voice_token(request: Request) -> dict[str, Any]:
        """Mint a short-lived browser Voice SDK token, or explain why it is unavailable."""

        _enforce_demo_token(
            request,
            message="A valid X-Demo-Token or Bearer token is required for browser calling.",
        )
        client_ip = request.client.host if request.client is not None else "unknown"
        allowed, retry_after = await state.check_voice_token_rate_limit(client_ip)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=error_detail(
                    "voice_token_rate_limited",
                    "Too many browser call requests. Try again shortly.",
                ),
                headers={"Retry-After": str(retry_after)},
            )

        identity = f"judge_{uuid.uuid4().hex[:12]}"
        mode = settings.voice_token_mode
        if mode == "live":
            try:
                token = AccessToken(
                    settings.twilio_account_sid,
                    settings.twilio_api_key_sid,
                    settings.twilio_api_key_secret_value,
                    identity=identity,
                    ttl=settings.voice_token_ttl_seconds,
                )
                token.add_grant(
                    VoiceGrant(
                        outgoing_application_sid=settings.twilio_twiml_app_sid,
                        incoming_allow=False,
                    )
                )
                jwt_token = token.to_jwt()
                if isinstance(jwt_token, bytes):
                    jwt_token = jwt_token.decode("utf-8")
            except Exception:
                logger.exception("Failed to mint browser voice token")
                fallback = VoiceTokenResponse(
                    enabled=False,
                    mode="unconfigured",
                    token=None,
                    identity=identity,
                    reason=browser_call_reason,
                )
                return fallback.model_dump(exclude={"expires_in"})
            live_response = VoiceTokenResponse(
                enabled=True,
                mode="live",
                token=jwt_token,
                identity=identity,
                expires_in=settings.voice_token_ttl_seconds,
            )
            return live_response.model_dump(exclude_none=True)

        fallback = VoiceTokenResponse(
            enabled=False,
            mode=mode,
            token=None,
            identity=identity,
            reason=browser_call_reason,
        )
        return fallback.model_dump(exclude={"expires_in"})

    @router.get("/api/incidents", response_model=IncidentListResponse)
    async def list_incidents() -> IncidentListResponse:
        return IncidentListResponse(incidents=await state.list_incidents())

    @router.get("/api/calls", response_model=CallListResponse)
    async def list_calls() -> CallListResponse:
        return CallListResponse(calls=await state.list_calls(100))

    @router.get("/api/services", response_model=ServiceListResponse)
    async def list_services() -> ServiceListResponse:
        return ServiceListResponse(services=await state.list_services())

    @router.post("/api/calls/outbound", response_model=OutboundCallResponse, status_code=202)
    async def create_outbound_call(
        request: Request, payload: OutboundCallRequest
    ) -> OutboundCallResponse:
        _enforce_outbound_guards(request, payload.to_number)
        await _reserve_outbound(payload.to_number)
        call = await _place_outbound_call(payload.to_number)
        return OutboundCallResponse(call=call)

    @router.post("/api/chaos/trigger", response_model=ChaosTriggerResponse, status_code=202)
    async def trigger_chaos(
        request: Request, payload: ChaosTriggerRequest
    ) -> ChaosTriggerResponse:
        _enforce_outbound_guards(request, payload.to_number)
        if await state.get_service(payload.service_name) is None:
            raise HTTPException(
                status_code=404,
                detail=error_detail(
                    "service_not_found",
                    f"Service {payload.service_name} is not in the service registry.",
                ),
            )
        # Reserve pacing before mutating the service so blocked requests change nothing.
        await _reserve_outbound(payload.to_number)
        service = await state.trigger_service_fault(payload.service_name, payload.fault_type)
        if service is None:
            raise HTTPException(
                status_code=404,
                detail=error_detail(
                    "service_not_found",
                    f"Service {payload.service_name} is not in the service registry.",
                ),
            )
        await state.broadcast("service.updated", service)
        call = await _place_outbound_call(payload.to_number, alert_service=service)
        return ChaosTriggerResponse(service=service, call=call)

    return router
