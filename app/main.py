"""SignalRoom FastAPI application: HTTP routes, voice WebSocket, dashboard WebSocket."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response

from app.config import GuardrailSettings, Settings
from app.db import GitHubIssuesClient, normalize_caller_number
from app.models import (
    MAX_DURATION_MESSAGE,
    CallListResponse,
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
    TranscriptChunkData,
)
from app.state import AppState, LiveCall, utcnow
from app.tools import ToolRuntime  # re-exported for tests and future adapters
from app.twilio_client import (
    RelaySink,
    SimulatedRelaySink,
    TwilioGateway,
    TwilioGatewayError,
    WebSocketRelaySink,
    build_twiml,
    make_gateway,
    parse_relay_event,
)
from app.voice_agent import OpenAILLMClient, VoiceAgent

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "signalroom.db"

def mock_prompt_for(to_number: str | None) -> str:
    recipient = to_number or "me"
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
    await state.record_call_memory(
        live.caller_number,
        summary=summary,
        incident_id=latest.id if latest is not None else None,
    )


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
    state = AppState(db_path or _default_db_path(), guardrails, github=github_client)
    gateway = twilio if twilio is not None else make_gateway(settings, guardrails)
    llm_client = llm if llm is not None else OpenAILLMClient(settings, guardrails)
    agent = VoiceAgent(state=state, gateway=gateway, llm=llm_client, guardrails=guardrails)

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

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            twilio_mock_mode=settings.twilio_mock_mode,
            llm_model=settings.llm_model,
        )

    @app.post("/twiml")
    async def twiml() -> Response:
        return Response(content=build_twiml(settings.public_domain), media_type="application/xml")

    @app.get("/api/incidents", response_model=IncidentListResponse)
    async def list_incidents() -> IncidentListResponse:
        return IncidentListResponse(incidents=await state.list_incidents())

    @app.get("/api/calls", response_model=CallListResponse)
    async def list_calls() -> CallListResponse:
        return CallListResponse(calls=await state.list_calls(100))

    @app.post("/api/calls/outbound", response_model=OutboundCallResponse, status_code=202)
    async def create_outbound_call(request: OutboundCallRequest) -> OutboundCallResponse:
        allowed, retry_after = await state.check_outbound_rate_limit(request.to_number)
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
            provider_call = await gateway.place_call(request.to_number)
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
        memory = await state.get_caller_memory(request.to_number)
        call = await state.create_call(
            provider_call_sid=provider_call.sid,
            direction="outbound",
            mode="mock" if is_mock else "twilio",
            from_number=None if is_mock else (settings.twilio_phone_number or None),
            to_number=request.to_number,
            status="queued",
            started_at=utcnow(),
            returning_caller=memory.returning,
            prior_call_count=memory.prior_call_count,
        )
        await state.broadcast("call.updated", call)

        if is_mock:
            task = asyncio.create_task(
                _run_mock_call(call.provider_call_sid),
                name=f"mock-call-{call.provider_call_sid[-6:]}",
            )
            state.track_task(task)

        return OutboundCallResponse(call=call)

    # -------------------------------------------------------- mock simulation

    async def _run_mock_call(provider_call_sid: str) -> None:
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
            prompt = mock_prompt_for(connected.to_number)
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

        try:
            record = await state.setup_voice_call(
                call_sid=first_event.call_sid,
                session_id=first_event.session_id,
                from_number=first_event.from_number,
                to_number=first_event.to_number,
                direction=first_event.direction,
            )
            live = await state.sessions.create_or_get(record)
            live.session_id = first_event.session_id
            live.caller_memory = await state.get_caller_memory(live.caller_number)
            await state.broadcast("call.updated", record)
        except Exception:
            logger.exception("Voice setup failed for %s", first_event.call_sid)
            try:
                await websocket.close(code=1011)
            except Exception:
                pass
            return

        async def _duration_timer() -> None:
            try:
                await asyncio.sleep(guardrails.max_call_seconds)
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
                await state.sessions.remove(live.provider_call_sid)

        live.timer_task = asyncio.create_task(
            _duration_timer(),
            name=f"call-timer-{live.provider_call_sid[-6:]}",
        )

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
                    logger.info("Ignoring DTMF digit for %s", live.provider_call_sid)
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
            await _finalize_voice(live, server_error)

    async def _finalize_voice(live: LiveCall, server_error: BaseException | None) -> None:
        if not live.ended:
            timer = live.timer_task
            if timer is not None and not timer.done() and timer is not asyncio.current_task():
                timer.cancel()
                try:
                    await timer
                except (asyncio.CancelledError, Exception):
                    pass

        async with live.close_lock:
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

        await state.sessions.remove(live.provider_call_sid)

    return app


app = create_app()
