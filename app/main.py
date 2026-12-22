"""SignalRoom FastAPI application: HTTP routes, voice WebSocket, dashboard WebSocket."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response

from app.config import GuardrailSettings, Settings
from app.db import GitHubIssuesClient, normalize_caller_number
from app.models import (
    MAX_DURATION_MESSAGE,
    SILENCE_CHECK_IN,
    SILENCE_HANGUP_MESSAGE,
    CallListResponse,
    CallReconnectedData,
    ChaosTriggerRequest,
    ChaosTriggerResponse,
    CreateOrUpdateIncidentArgs,
    ErrorDetail,
    HealthResponse,
    Incident,
    IncidentListResponse,
    OutboundCallRequest,
    OutboundCallResponse,
    RelayDtmf,
    RelayIgnored,
    RelayInterrupt,
    RelayPrompt,
    RelaySetup,
    ServiceListResponse,
    ServiceState,
    SmsReceivedData,
    ToolCompletedData,
    ToolEnvelope,
    ToolError,
    ToolStartedData,
    TranscriptChunkData,
)
from app.state import AppState, LiveCall, utcnow
from app.tools import ToolRuntime, dispatch_tool  # re-exported for tests and future adapters
from app.twilio_client import (
    RelaySink,
    SimulatedRelaySink,
    TwilioGateway,
    TwilioGatewayError,
    WebSocketRelaySink,
    build_sms_twiml,
    build_twiml,
    make_gateway,
    parse_relay_event,
    voice_ws_url,
)
from app.twilio_security import (
    is_valid_twilio_signature,
    public_request_url,
    signature_validation_enabled,
)
from app.voice_agent import OpenAILLMClient, VoiceAgent

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "signalroom.db"

def mock_prompt_for(to_number: str | None, *, alert_service: ServiceState | None = None) -> str:
    recipient = to_number or "me"
    if alert_service is not None:
        return (
            f"Live outage alert: {alert_service.service_name} is {alert_service.status} on "
            f"version {alert_service.version} with {alert_service.latency_ms} ms latency and "
            f"{alert_service.error_rate * 100:.1f}% errors. Diagnose it, open a SEV-1 "
            f"incident for it, and send an SMS summary to {recipient}."
        )
    return (
        "Diagnose payments-worker, open a SEV-1 incident for it, "
        f"and send an SMS summary to {recipient}."
    )

__all__ = ["app", "create_app", "ToolRuntime"]


def _error_detail(code: str, message: str) -> dict[str, str]:
    return ErrorDetail(code=code, message=message).model_dump(mode="json")


def _default_db_path() -> Path:
    override = os.environ.get("SIGNALROOM_DB_PATH", "").strip()
    return Path(override) if override else DEFAULT_DB_PATH


def _shorten_sentence(text: str, limit: int = 240) -> str:
    flat = " ".join(text.split())
    if not flat:
        return ""
    match = re.search(r"(.+?[.!?])(?:\s|$)", flat)
    sentence = match.group(1) if match else flat
    if len(sentence) > limit:
        sentence = sentence[: limit - 1].rstrip() + "…"
    if sentence[-1] not in ".!?":
        sentence += "."
    return sentence


def _build_call_summary(live: LiveCall, latest_incident: Incident | None) -> str:
    if latest_incident is not None and latest_incident.updated_at >= live.call.started_at:
        return _shorten_sentence(
            f"Handled {latest_incident.id} on {latest_incident.service_name}: "
            f"{latest_incident.title} ({latest_incident.status})."
        )
    for message in reversed(live.history):
        if message.get("role") == "user":
            content = str(message.get("content", "")).strip()
            if content:
                summary = _shorten_sentence(f"Caller asked: {content}")
                if summary:
                    return summary
    return "Call ended with no caller request recorded."


async def _record_caller_memory(state: AppState, live: LiveCall) -> None:
    if normalize_caller_number(live.caller_number) is None:
        return
    latest = await state.latest_incident_for_caller(live.caller_number)
    summary = _build_call_summary(live, latest)
    already_recorded = live.memory_recorded
    await state.record_call_memory(
        live.caller_number,
        summary=summary,
        incident_id=latest.id if latest is not None else None,
        increment=not already_recorded,
    )
    live.memory_recorded = True


def create_app(
    settings: Settings | None = None,
    *,
    db_path: Path | str | None = None,
    llm: Any | None = None,
    twilio: TwilioGateway | None = None,
    guardrails: GuardrailSettings | None = None,
    github: Any | None = None,
) -> FastAPI:
    settings = settings or Settings()
    guardrails = guardrails or GuardrailSettings()
    if github is None and settings.github_configured:
        github_client: Any = GitHubIssuesClient(
            token=settings.github_token.get_secret_value(),
            repo=settings.github_repo,
        )
    else:
        github_client = github
    state = AppState(
        db_path or _default_db_path(),
        guardrails,
        github=github_client,
        escalation_phone_number=settings.escalation_phone_number or None,
    )
    gateway = twilio if twilio is not None else make_gateway(settings, guardrails)
    llm_client = llm if llm is not None else OpenAILLMClient(settings, guardrails)
    agent = VoiceAgent(
        state=state,
        gateway=gateway,
        llm=llm_client,
        guardrails=guardrails,
        fallback_model=settings.llm_fallback_model or None,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            await state.shutdown()
            aclose = getattr(llm_client, "aclose", None)
            if callable(aclose):
                try:
                    result = aclose()
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    logger.exception("Failed to close LLM client")

    app = FastAPI(title="SignalRoom", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.guardrails = guardrails
    app.state.app_state = state
    app.state.store = state
    app.state.gateway = gateway
    app.state.llm = llm_client
    app.state.agent = agent
    app.state.github = github_client

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ------------------------------------------------------------------ HTTP

    async def _start_outbound_call(
        to_number: str, *, alert_service: ServiceState | None = None
    ) -> Any:
        allowed, retry_after = await state.check_outbound_rate_limit(to_number)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=_error_detail(
                    "outbound_rate_limited",
                    "Too many outbound calls to this number. Try again later.",
                ),
                headers={"Retry-After": str(retry_after)},
            )

        try:
            provider_call = await gateway.place_call(to_number)
        except TwilioGatewayError as exc:
            raise HTTPException(
                status_code=502,
                detail=_error_detail(
                    "twilio_error",
                    str(exc) or "The call provider rejected the request.",
                ),
            ) from exc
        except Exception as exc:
            logger.exception("Unexpected outbound call gateway error")
            raise HTTPException(
                status_code=502,
                detail=_error_detail("twilio_error", "The call provider rejected the request."),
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
                _run_mock_call(call.provider_call_sid, alert_service=alert_service),
                name=f"mock-call-{call.provider_call_sid[-6:]}",
            )
            state.track_task(task)

        return call

    async def _handle_inbound_sms(from_raw: str, body: str) -> SmsReceivedData:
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
                resolved = await state.upsert_incident(
                    resolved_args, caller_number=caller_key
                )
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
                        reply = (
                            f"Incident {resolved.id} on {resolved.service_name} is resolved."
                        )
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
        await state.broadcast("sms.received", data)
        return data

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            twilio_mock_mode=settings.twilio_mock_mode,
            service="signalroom",
        )

    @app.post("/twiml")
    async def twiml(request: Request) -> Response:
        if signature_validation_enabled(settings):
            try:
                form = await request.form()
            except Exception:
                form = {}
            params = {str(key): str(value) for key, value in form.items()}
            if not is_valid_twilio_signature(
                settings,
                public_request_url(settings, request),
                params,
                request.headers.get("x-twilio-signature"),
            ):
                raise HTTPException(
                    status_code=403,
                    detail=_error_detail(
                        "invalid_signature", "Invalid Twilio request signature."
                    ),
                )
        return Response(
            content=build_twiml(settings.public_domain, settings),
            media_type="application/xml",
        )

    @app.get("/api/incidents", response_model=IncidentListResponse)
    async def list_incidents() -> IncidentListResponse:
        return IncidentListResponse(incidents=await state.list_incidents())

    @app.get("/api/calls", response_model=CallListResponse)
    async def list_calls() -> CallListResponse:
        return CallListResponse(calls=await state.list_calls(100))

    @app.get("/api/services", response_model=ServiceListResponse)
    async def list_services() -> ServiceListResponse:
        return ServiceListResponse(services=await state.list_services())

    @app.post("/api/calls/outbound", response_model=OutboundCallResponse, status_code=202)
    async def create_outbound_call(request: OutboundCallRequest) -> OutboundCallResponse:
        call = await _start_outbound_call(request.to_number)
        return OutboundCallResponse(call=call)

    @app.post("/api/chaos/trigger", response_model=ChaosTriggerResponse, status_code=202)
    async def trigger_chaos(request: ChaosTriggerRequest) -> ChaosTriggerResponse:
        service = await state.trigger_service_fault(request.service_name, request.fault_type)
        if service is None:
            raise HTTPException(
                status_code=404,
                detail=_error_detail(
                    "service_not_found",
                    f"Service {request.service_name} is not in the service registry.",
                ),
            )
        await state.broadcast("service.updated", service)
        call = await _start_outbound_call(
            request.to_number, alert_service=service
        )
        return ChaosTriggerResponse(service=service, call=call)

    @app.post("/sms/inbound")
    async def sms_inbound(request: Request) -> Response:
        content_type = request.headers.get("content-type", "").lower()
        from_raw: Any = None
        body_raw: Any = None
        if "application/json" in content_type:
            if signature_validation_enabled(settings):
                raise HTTPException(
                    status_code=403,
                    detail=_error_detail(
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
            try:
                form = await request.form()
            except Exception:
                form = {}
            if signature_validation_enabled(settings):
                params = {str(key): str(value) for key, value in form.items()}
                if not is_valid_twilio_signature(
                    settings,
                    public_request_url(settings, request),
                    params,
                    request.headers.get("x-twilio-signature"),
                ):
                    raise HTTPException(
                        status_code=403,
                        detail=_error_detail(
                            "invalid_signature", "Invalid Twilio request signature."
                        ),
                    )
            from_raw = form.get("From") or form.get("from")
            body_raw = form.get("Body") or form.get("body")
        data = await _handle_inbound_sms(str(from_raw or ""), str(body_raw or ""))
        return Response(content=build_sms_twiml(data.reply), media_type="application/xml")

    # -------------------------------------------------------- mock simulation

    async def _run_mock_call(
        provider_call_sid: str, *, alert_service: ServiceState | None = None
    ) -> None:
        live: LiveCall | None = None
        try:
            record = await state.get_call_by_sid(provider_call_sid)
            if record is None:
                return
            connected = await state.update_call(
                provider_call_sid,
                status="in_progress",
                connected_at=utcnow(),
            )
            if connected is None:
                return
            live = await state.sessions.create_or_get(connected)
            live.caller_memory = await state.get_caller_memory(live.caller_number)
            await state.broadcast("call.updated", connected)

            turn_id = str(uuid.uuid4())
            prompt = mock_prompt_for(connected.to_number, alert_service=alert_service)
            await state.broadcast(
                "transcript.chunk",
                TranscriptChunkData(
                    call_id=live.call_id,
                    turn_id=turn_id,
                    role="caller",
                    text=prompt,
                    final=True,
                    interrupted=False,
                ),
            )
            sink = SimulatedRelaySink()
            turn = agent.start_turn(live, prompt, sink, turn_id=turn_id)
            if turn.task is not None:
                try:
                    await turn.task
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Mock call turn failed for %s", provider_call_sid)

            ended = await state.update_call(
                provider_call_sid,
                status="completed",
                end_reason="mock_complete",
                ended_at=utcnow(),
            )
            if ended is not None:
                live.call = ended
            try:
                await _record_caller_memory(state, live)
            except Exception:
                logger.exception("Could not persist caller memory for %s", provider_call_sid)
            if ended is not None:
                await state.broadcast("call.updated", ended)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Mock call simulation failed for %s", provider_call_sid)
            try:
                failed = await state.update_call(
                    provider_call_sid,
                    status="failed",
                    end_reason="ws_error",
                    ended_at=utcnow(),
                )
                if failed is not None and live is not None:
                    live.call = failed
                if live is not None:
                    await _record_caller_memory(state, live)
                if failed is not None:
                    await state.broadcast("call.updated", failed)
            except Exception:
                logger.exception("Could not record mock call failure")
        finally:
            if live is not None:
                await state.sessions.remove(provider_call_sid)

    # ------------------------------------------------------------- dashboard

    @app.websocket("/ws/dashboard")
    async def dashboard_socket(websocket: WebSocket) -> None:
        await websocket.accept()
        await state.dashboard.connect(websocket)
        try:
            await state.dashboard.send_event(
                websocket,
                "snapshot",
                await state.snapshot(twilio_mock_mode=settings.twilio_mock_mode),
            )
            while True:
                await websocket.receive_text()  # Inbound messages are ignored.
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.info("Dashboard socket disconnected unexpectedly", exc_info=True)
        finally:
            await state.dashboard.disconnect(websocket)

    # ------------------------------------------------------------ voice socket

    @app.websocket("/ws/voice")
    async def voice_socket(websocket: WebSocket) -> None:
        await websocket.accept()
        if signature_validation_enabled(settings):
            if not is_valid_twilio_signature(
                settings,
                voice_ws_url(settings.public_domain),
                {},
                websocket.headers.get("x-twilio-signature"),
            ):
                logger.warning("Rejected voice WebSocket with invalid Twilio signature")
                try:
                    await websocket.close(code=1008, reason="Invalid signature")
                except Exception:
                    pass
                return
        sink: RelaySink = WebSocketRelaySink(websocket)
        live: LiveCall | None = None
        server_error: BaseException | None = None

        try:
            raw_first = await websocket.receive_text()
        except WebSocketDisconnect:
            return
        except Exception:
            logger.exception("Voice socket failed before setup")
            try:
                await websocket.close(code=1011)
            except Exception:
                pass
            return

        first_event = parse_relay_event(raw_first)
        if not isinstance(first_event, RelaySetup):
            try:
                await websocket.close(code=1008, reason="Expected setup")
            except Exception:
                pass
            return

        connection_type = (first_event.connection_type or "").strip().lower()
        wants_reconnect = connection_type == "reconnect"
        restored = False
        try:
            existing_live = await state.sessions.get(first_event.call_sid)
            can_restore = wants_reconnect and existing_live is not None
            record = await state.setup_voice_call(
                call_sid=first_event.call_sid,
                session_id=first_event.session_id,
                from_number=first_event.from_number,
                to_number=first_event.to_number,
                direction=first_event.direction,
                preserve_connected_at=can_restore,
                preserve_caller_history=can_restore,
            )
            if can_restore and existing_live is not None:
                async with existing_live.close_lock:
                    state.cancel_reconnect_grace(first_event.call_sid)
                    for stale_task in (existing_live.timer_task, existing_live.silence_task):
                        if stale_task is not None and not stale_task.done():
                            stale_task.cancel()
                    if existing_live.active_turn is not None:
                        await agent.cancel(existing_live, "reconnect")
                    live = existing_live
                    live.call = record
                    live.ended = False
                    live.silence_closing = False
                    live.active_turn = None
                    live.session_id = first_event.session_id
                    live.caller_memory = await state.get_caller_memory(live.caller_number)
                    live.silence_started_at = time.monotonic()
                    live.silence_prompted = False
                    live.connection_generation += 1
                    socket_generation = live.connection_generation
                restored = True
            else:
                if existing_live is not None:
                    state.cancel_reconnect_grace(first_event.call_sid)
                    state.clear_pending_rollback(existing_live.call_id)
                    await state.sessions.remove(first_event.call_sid)
                live = await state.sessions.create_or_get(record)
                live.session_id = first_event.session_id
                live.caller_memory = await state.get_caller_memory(live.caller_number)
                live.silence_started_at = time.monotonic()
                live.silence_prompted = False
                live.ended = False
                live.silence_closing = False
                live.connection_generation += 1
                socket_generation = live.connection_generation
            await state.broadcast("call.updated", record)
            if restored:
                pending = state.get_pending_rollback(live.call_id)
                logger.info(
                    "Voice call %s reconnected with %d history messages (pending rollback=%s)",
                    first_event.call_sid,
                    len(live.history),
                    pending or "none",
                )
                await state.broadcast(
                    "call.reconnected",
                    CallReconnectedData(
                        call_id=live.call_id,
                        provider_call_sid=live.provider_call_sid,
                        session_id=live.session_id,
                        restored_history_messages=len(live.history),
                        pending_rollback=pending,
                        reconnected_at=utcnow(),
                    ),
                )
            elif wants_reconnect:
                logger.info(
                    "Voice call %s asked to reconnect but no live session was kept",
                    first_event.call_sid,
                )
        except Exception:
            logger.exception("Voice setup failed for %s", first_event.call_sid)
            try:
                await websocket.close(code=1011)
            except Exception:
                pass
            return

        async def _speak_app_message(text: str) -> None:
            try:
                await sink.send_text(text, last=True)
            except Exception:
                logger.info("Could not send app speech for %s", live.provider_call_sid)
            live.history.append({"role": "assistant", "content": text})
            try:
                await state.broadcast(
                    "transcript.chunk",
                    TranscriptChunkData(
                        call_id=live.call_id,
                        turn_id=str(uuid.uuid4()),
                        role="agent",
                        text=text,
                        final=True,
                        interrupted=False,
                    ),
                )
            except Exception:
                logger.exception("Could not broadcast app transcript for %s", live.provider_call_sid)

        async def _handle_dtmf(digit: str) -> None:
            live.silence_started_at = time.monotonic()
            live.silence_prompted = False
            pending = state.get_pending_rollback(live.call_id)
            if pending is None:
                logger.info(
                    "Ignoring DTMF digit %s with no pending confirmation on %s",
                    digit,
                    live.provider_call_sid,
                )
                return
            if digit not in {"1", "2"}:
                logger.info("Ignoring DTMF digit %s for rollback on %s", digit, live.provider_call_sid)
                return

            active = live.active_turn
            if (
                active is not None
                and not active.finished
                and active.task is not None
                and not active.task.done()
            ):
                await agent.interrupt(live, None)

            if digit == "2":
                state.clear_pending_rollback(live.call_id)
                await _speak_app_message("Rollback cancelled. The service is not changed.")
                return

            tool_call_id = f"dtmf-{uuid.uuid4().hex[:12]}"
            turn_id = str(uuid.uuid4())
            runtime = ToolRuntime(
                state=state,
                gateway=gateway,
                call_id=live.call_id,
                caller_number=live.caller_number,
                call_sid=live.provider_call_sid,
            )
            arguments = {"service_name": pending, "confirmed": True}
            await state.broadcast(
                "tool.started",
                ToolStartedData(
                    call_id=live.call_id,
                    turn_id=turn_id,
                    tool_call_id=tool_call_id,
                    name="rollback_service",
                    arguments=arguments,
                ),
            )
            started = time.perf_counter()
            try:
                envelope = await dispatch_tool("rollback_service", arguments, runtime)
            except Exception:
                logger.exception("DTMF rollback failed for %s", live.provider_call_sid)
                envelope = ToolEnvelope(
                    ok=False,
                    error=ToolError(code="tool_error", message="The rollback failed."),
                )
            duration_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
            state.clear_pending_rollback(live.call_id)
            await state.broadcast(
                "tool.completed",
                ToolCompletedData(
                    call_id=live.call_id,
                    turn_id=turn_id,
                    tool_call_id=tool_call_id,
                    name="rollback_service",
                    ok=envelope.ok,
                    result=envelope.result,
                    error=envelope.error,
                    duration_ms=duration_ms,
                ),
            )
            spoken_service = pending.replace("-", " ")
            spoken_service = spoken_service[:1].upper() + spoken_service[1:]
            if envelope.ok and envelope.result is not None:
                if envelope.result.get("rolled_back"):
                    text = f"Rollback confirmed. {spoken_service} is healthy again."
                else:
                    text = f"Rollback confirmed. {spoken_service} is already healthy."
            else:
                text = "Sorry, the rollback failed, so please try again."
            await _speak_app_message(text)

        async def _silence_timer() -> None:
            try:
                while not live.ended:
                    await asyncio.sleep(0.02)
                    if live.ended:
                        return
                    active = live.active_turn
                    if (
                        active is not None
                        and not active.finished
                        and active.task is not None
                        and not active.task.done()
                    ):
                        live.silence_started_at = None
                        live.silence_prompted = False
                        continue
                    now = time.monotonic()
                    if live.silence_started_at is None:
                        live.silence_started_at = now
                        live.silence_prompted = False
                        continue
                    silent_for = now - live.silence_started_at
                    if (
                        not live.silence_prompted
                        and silent_for >= guardrails.silence_prompt_seconds
                    ):
                        live.silence_prompted = True
                        await _speak_app_message(SILENCE_CHECK_IN)
                    if silent_for >= guardrails.silence_hangup_seconds:
                        await _close_for_silence()
                        return
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Silence timer failed for %s", live.provider_call_sid)

        async def _close_for_silence() -> None:
            async with live.close_lock:
                if live.ended:
                    return
                live.silence_closing = True
                live.ended = True
                await agent.cancel(live, "silence_timeout")
                await _speak_app_message(SILENCE_HANGUP_MESSAGE)
                try:
                    await sink.send_end()
                except Exception:
                    logger.info("Could not send end frame for %s", live.provider_call_sid)
                try:
                    await websocket.close(code=1000)
                except Exception:
                    pass
                try:
                    ended = await state.update_call(
                        live.provider_call_sid,
                        status="completed",
                        end_reason="silence_timeout",
                        ended_at=utcnow(),
                    )
                    if ended is not None:
                        live.call = ended
                    try:
                        await _record_caller_memory(state, live)
                    except Exception:
                        logger.exception(
                            "Could not persist caller memory for %s", live.provider_call_sid
                        )
                    if ended is not None:
                        await state.broadcast("call.updated", ended)
                except Exception:
                    logger.exception(
                        "Could not persist silence close for %s", live.provider_call_sid
                    )
                state.clear_pending_rollback(live.call_id)
                await state.sessions.remove(live.provider_call_sid)

        async def _duration_timer() -> None:
            try:
                started_at = live.call.connected_at or live.call.started_at
                elapsed = max(0.0, (utcnow() - started_at).total_seconds())
                remaining = max(0.0, guardrails.max_call_seconds - elapsed)
                if remaining > 0:
                    await asyncio.sleep(remaining)
                await _close_for_max_duration()
            except asyncio.CancelledError:
                return

        async def _close_for_max_duration() -> None:
            assert live is not None
            async with live.close_lock:
                if live.ended:
                    return
                current_turn = live.active_turn
                closing_turn_id = (
                    getattr(current_turn, "turn_id", None) if current_turn is not None else None
                ) or str(uuid.uuid4())
                live.ended = True

                await agent.cancel(live, "max_duration")
                try:
                    await sink.send_text(MAX_DURATION_MESSAGE, last=True)
                except Exception:
                    logger.info("Could not send max-duration speech for %s", live.provider_call_sid)
                try:
                    await state.broadcast(
                        "transcript.chunk",
                        TranscriptChunkData(
                            call_id=live.call_id,
                            turn_id=closing_turn_id,
                            role="agent",
                            text=MAX_DURATION_MESSAGE,
                            final=True,
                            interrupted=False,
                        ),
                    )
                except Exception:
                    logger.exception("Could not broadcast max-duration transcript")
                try:
                    await sink.send_end()
                except Exception:
                    logger.info("Could not send end frame for %s", live.provider_call_sid)
                try:
                    await websocket.close(code=1000)
                except Exception:
                    pass

                try:
                    ended = await state.update_call(
                        live.provider_call_sid,
                        status="completed",
                        end_reason="max_duration",
                        ended_at=utcnow(),
                    )
                    if ended is not None:
                        live.call = ended
                    try:
                        await _record_caller_memory(state, live)
                    except Exception:
                        logger.exception("Could not persist caller memory for %s", live.provider_call_sid)
                    if ended is not None:
                        await state.broadcast("call.updated", ended)
                except Exception:
                    logger.exception("Could not persist max-duration close for %s", live.provider_call_sid)
                state.clear_pending_rollback(live.call_id)
                await state.sessions.remove(live.provider_call_sid)

        timer_task = asyncio.create_task(
            _duration_timer(),
            name=f"call-timer-{live.provider_call_sid[-6:]}",
        )
        live.timer_task = timer_task
        silence_task = asyncio.create_task(
            _silence_timer(),
            name=f"silence-timer-{live.provider_call_sid[-6:]}",
        )
        live.silence_task = silence_task

        try:
            while True:
                raw = await websocket.receive_text()
                event = parse_relay_event(raw)

                if isinstance(event, RelayIgnored):
                    logger.info("Ignoring ConversationRelay frame: %s", event.reason)
                    continue
                if isinstance(event, RelaySetup):
                    continue
                if isinstance(event, RelayDtmf):
                    await _handle_dtmf(event.digit)
                    continue
                if isinstance(event, RelayInterrupt):
                    active = live.active_turn
                    if active is not None and not active.finished and not active.last_sent:
                        await agent.interrupt(live, event.utterance_until_interrupt)
                    else:
                        logger.info("Ignoring interrupt with no active response on %s", live.provider_call_sid)
                    continue
                if isinstance(event, RelayPrompt):
                    if not event.last:
                        continue
                    text = event.voice_prompt.strip()
                    if not text:
                        continue

                    previous = live.active_turn
                    if previous is not None and previous.task is not None and not previous.task.done():
                        if not previous.finished and not previous.last_sent:
                            await agent.interrupt(live, None)
                        else:
                            await agent.wait_for_idle(live)

                    live.silence_started_at = None
                    live.silence_prompted = False
                    turn_id = str(uuid.uuid4())
                    await state.broadcast(
                        "transcript.chunk",
                        TranscriptChunkData(
                            call_id=live.call_id,
                            turn_id=turn_id,
                            role="caller",
                            text=text,
                            final=True,
                            interrupted=False,
                        ),
                    )
                    agent.start_turn(live, text, sink, turn_id=turn_id)
                    continue
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            server_error = exc
            logger.exception("Voice socket failed for %s", live.provider_call_sid)
        finally:
            await _finalize_voice(
                live, server_error, socket_generation, timer_task, silence_task
            )

    async def _finalize_voice(
        live: LiveCall,
        server_error: BaseException | None,
        socket_generation: int,
        timer_task: asyncio.Task[Any],
        silence_task: asyncio.Task[Any],
    ) -> None:
        if live.connection_generation != socket_generation:
            logger.info(
                "Skipping finalize for %s because a newer socket owns the call",
                live.provider_call_sid,
            )
            return
        ended_before_disconnect = live.ended
        silence = silence_task
        if silence is not None and not silence.done() and silence is not asyncio.current_task():
            if live.silence_closing:
                try:
                    await silence
                except (asyncio.CancelledError, Exception):
                    pass
            else:
                silence.cancel()
                try:
                    await silence
                except (asyncio.CancelledError, Exception):
                    pass
        if not live.ended:
            timer = timer_task
            if timer is not None and not timer.done() and timer is not asyncio.current_task():
                timer.cancel()
                try:
                    await timer
                except (asyncio.CancelledError, Exception):
                    pass

        async with live.close_lock:
            if live.connection_generation != socket_generation:
                return
            if not live.ended:
                live.ended = True
                try:
                    if server_error is None:
                        await agent.cancel(live, "hangup")
                        updated = await state.update_call(
                            live.provider_call_sid,
                            status="completed",
                            end_reason="hangup",
                            ended_at=utcnow(),
                        )
                    else:
                        await agent.cancel(live, "ws_error")
                        updated = await state.update_call(
                            live.provider_call_sid,
                            status="failed",
                            end_reason="ws_error",
                            ended_at=utcnow(),
                        )
                    if updated is not None:
                        live.call = updated
                        if updated.status == "completed":
                            try:
                                await _record_caller_memory(state, live)
                            except Exception:
                                logger.exception("Could not persist caller memory for %s", live.provider_call_sid)
                        await state.broadcast("call.updated", updated)
                except Exception:
                    logger.exception("Could not finalize call %s", live.provider_call_sid)
                if server_error is not None:
                    try:
                        await websocket.close(code=1011)
                    except Exception:
                        pass

        if live.connection_generation != socket_generation:
            return
        if ended_before_disconnect:
            state.clear_pending_rollback(live.call_id)
            await state.sessions.remove(live.provider_call_sid)
        else:
            logger.info(
                "Voice socket dropped for %s; keeping session for reconnect grace window",
                live.provider_call_sid,
            )
            state.park_session_for_reconnect(live)

    return app


app = create_app()
