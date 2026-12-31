"""WebSocket routers: read-only judge dashboard telemetry and the Twilio voice socket."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.clock import utcnow
from app.config import GuardrailSettings, Settings
from app.languages import normalize_language_tag
from app.logging_config import call_sid_context
from app.models import (
    MAX_DURATION_MESSAGE,
    SILENCE_CHECK_IN,
    SILENCE_HANGUP_MESSAGE,
    CallLanguageChangedData,
    CallReconnectedData,
    CallRecord,
    RelayDtmf,
    RelayIgnored,
    RelayInterrupt,
    RelayPrompt,
    RelaySetup,
    ToolCompletedData,
    ToolEnvelope,
    ToolError,
    ToolStartedData,
    TranscriptChunkData,
)
from app.simulator import record_caller_memory
from app.spoken import sanitize_spoken, service_spoken_form
from app.state import AppState, LiveCall
from app.tools import ToolRuntime, dispatch_tool
from app.twilio_client import (
    RelaySink,
    TwilioGateway,
    WebSocketRelaySink,
    configured_session_languages,
    parse_relay_event,
    voice_ws_url,
)
from app.twilio_security import is_valid_twilio_signature, signature_validation_enabled
from app.voice_agent import VoiceAgent

logger = logging.getLogger(__name__)


def _with_live_language(record: CallRecord, live: LiveCall) -> CallRecord:
    return record.model_copy(update={"language": live.active_language})


def create_router(
    *,
    state: AppState,
    settings: Settings,
    guardrails: GuardrailSettings,
    gateway: TwilioGateway,
    agent: VoiceAgent,
) -> APIRouter:
    router = APIRouter()
    session_languages = configured_session_languages(settings)

    @router.websocket("/ws/dashboard")
    async def dashboard_socket(websocket: WebSocket) -> None:
        await websocket.accept()
        await state.dashboard.connect(websocket)
        try:
            await state.dashboard.send_event(
                websocket,
                "snapshot",
                await state.snapshot(
                    twilio_mock_mode=settings.twilio_mock_mode,
                    browser_call_enabled=settings.browser_call_enabled,
                    browser_call_reason=settings.browser_call_reason,
                ),
            )
            while True:
                await websocket.receive_text()  # Inbound messages are ignored.
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.info("Dashboard socket disconnected unexpectedly", exc_info=True)
        finally:
            await state.dashboard.disconnect(websocket)

    @router.websocket("/ws/voice")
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
        silence_prompt_seconds = guardrails.silence_prompt_seconds
        silence_hangup_seconds = guardrails.silence_hangup_seconds
        silence_enabled = silence_prompt_seconds > 0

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

        call_sid_token = call_sid_context.set(first_event.call_sid)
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
            await state.broadcast("call.updated", _with_live_language(record, live))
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
            call_sid_context.reset(call_sid_token)
            try:
                await websocket.close(code=1011)
            except Exception:
                pass
            return

        async def _speak_app_message(text: str) -> None:
            assert live is not None
            text = sanitize_spoken(text)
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
            assert live is not None
            # Any caller input (DTMF) cancels the pending silence timer and
            # restarts the silent stretch from now.
            _reset_silence_timer()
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
            spoken_service = service_spoken_form(pending, capitalize=True)
            if envelope.ok and envelope.result is not None:
                if envelope.result.get("rolled_back"):
                    text = f"Rollback confirmed. {spoken_service} is healthy again."
                else:
                    text = f"Rollback confirmed. {spoken_service} is already healthy."
            else:
                text = "Sorry, the rollback failed, so please try again."
            await _speak_app_message(text)

        async def _silence_timer_for_stretch() -> None:
            """One silent stretch: at most one check-in, then hang up if still silent."""

            assert live is not None
            try:
                await asyncio.sleep(silence_prompt_seconds)
                if live.ended or live.connection_generation != socket_generation:
                    return
                active = live.active_turn
                if (
                    active is not None
                    and not active.finished
                    and active.task is not None
                    and not active.task.done()
                ):
                    return
                live.silence_prompted = True
                logger.info(
                    "Silence check-in for %s after %.2fs of silence",
                    live.provider_call_sid,
                    silence_prompt_seconds,
                )
                await _speak_app_message(SILENCE_CHECK_IN)
                hangup_delay = max(0.0, silence_hangup_seconds - silence_prompt_seconds)
                if hangup_delay > 0:
                    await asyncio.sleep(hangup_delay)
                if live.ended or live.connection_generation != socket_generation:
                    return
                active = live.active_turn
                if (
                    active is not None
                    and not active.finished
                    and active.task is not None
                    and not active.task.done()
                ):
                    return
                await _close_for_silence()
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Silence timer failed for %s", live.provider_call_sid)

        def _cancel_silence_timer() -> None:
            assert live is not None
            task = live.silence_task
            if task is None or task is asyncio.current_task():
                return
            # Never interrupt an in-progress silence hangup.
            if live.silence_closing:
                return
            if not task.done():
                task.cancel()
            if live.silence_task is task:
                live.silence_task = None

        def _reset_silence_timer() -> None:
            """Cancel any pending silence timer and start a fresh silent stretch."""

            assert live is not None
            _cancel_silence_timer()
            live.silence_started_at = None
            live.silence_prompted = False
            if not silence_enabled:
                return
            if live.ended or live.connection_generation != socket_generation:
                return
            live.silence_started_at = time.monotonic()
            live.silence_task = asyncio.create_task(
                _silence_timer_for_stretch(),
                name=f"silence-timer-{live.provider_call_sid[-6:]}",
            )

        async def _close_for_silence() -> None:
            assert live is not None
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
                        await record_caller_memory(state, live)
                    except Exception:
                        logger.exception(
                            "Could not persist caller memory for %s", live.provider_call_sid
                        )
                    if ended is not None:
                        await state.broadcast(
                            "call.updated", _with_live_language(ended, live)
                        )
                except Exception:
                    logger.exception(
                        "Could not persist silence close for %s", live.provider_call_sid
                    )
                state.clear_pending_rollback(live.call_id)
                await state.sessions.remove(live.provider_call_sid)

        async def _duration_timer() -> None:
            assert live is not None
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
                    duration_message = sanitize_spoken(MAX_DURATION_MESSAGE)
                    await sink.send_text(duration_message, last=True)
                except Exception:
                    logger.info("Could not send max-duration speech for %s", live.provider_call_sid)
                try:
                    await state.broadcast(
                        "transcript.chunk",
                        TranscriptChunkData(
                            call_id=live.call_id,
                            turn_id=closing_turn_id,
                            role="agent",
                            text=duration_message,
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
                        await record_caller_memory(state, live)
                    except Exception:
                        logger.exception("Could not persist caller memory for %s", live.provider_call_sid)
                    if ended is not None:
                        await state.broadcast(
                            "call.updated", _with_live_language(ended, live)
                        )
                except Exception:
                    logger.exception("Could not persist max-duration close for %s", live.provider_call_sid)
                state.clear_pending_rollback(live.call_id)
                await state.sessions.remove(live.provider_call_sid)

        timer_task = asyncio.create_task(
            _duration_timer(),
            name=f"call-timer-{live.provider_call_sid[-6:]}",
        )
        live.timer_task = timer_task
        # Start the first silent stretch after setup / welcome greeting.
        _reset_silence_timer()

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
                    _reset_silence_timer()
                    active = live.active_turn
                    if active is not None and not active.finished and not active.last_sent:
                        await agent.interrupt(live, event.utterance_until_interrupt)
                    else:
                        logger.info(
                            "Ignoring interrupt with no active response on %s",
                            live.provider_call_sid,
                        )
                    continue
                if isinstance(event, RelayPrompt):
                    # Caller speech cancels any pending silence check-in immediately.
                    _reset_silence_timer()
                    requested_language = normalize_language_tag(event.lang)
                    if requested_language != live.active_language:
                        previous_language = live.active_language
                        live.active_language = requested_language
                        if requested_language in session_languages:
                            try:
                                await sink.send_language(requested_language)
                            except Exception:
                                logger.info(
                                    "Could not send language switch frame for %s",
                                    live.provider_call_sid,
                                )
                        await state.broadcast(
                            "call.language_changed",
                            CallLanguageChangedData(
                                call_sid=live.provider_call_sid,
                                language=requested_language,
                                previous_language=previous_language,
                            ),
                        )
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

                    _cancel_silence_timer()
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
                    started_turn = agent.start_turn(live, text, sink, turn_id=turn_id)
                    started_task = started_turn.task
                    if started_task is not None:

                        def _arm_after_agent_turn(_done: asyncio.Task[Any]) -> None:
                            current_live = live
                            if current_live is None or current_live.ended:
                                return
                            if current_live.connection_generation != socket_generation:
                                return
                            if not silence_enabled:
                                return
                            current = current_live.active_turn
                            if (
                                current is not None
                                and not current.finished
                                and current.task is not None
                                and not current.task.done()
                            ):
                                return
                            _reset_silence_timer()

                        started_task.add_done_callback(_arm_after_agent_turn)
                    continue
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            server_error = exc
            logger.exception("Voice socket failed for %s", live.provider_call_sid)
        finally:
            try:
                await _finalize_voice(
                    websocket,
                    live,
                    server_error,
                    socket_generation,
                    timer_task,
                )
            finally:
                call_sid_context.reset(call_sid_token)

    async def _finalize_voice(
        websocket: WebSocket,
        live: LiveCall,
        server_error: BaseException | None,
        socket_generation: int,
        timer_task: asyncio.Task[Any],
    ) -> None:
        if live.connection_generation != socket_generation:
            logger.info(
                "Skipping finalize for %s because a newer socket owns the call",
                live.provider_call_sid,
            )
            return
        ended_before_disconnect = live.ended
        silence = live.silence_task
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
                                await record_caller_memory(state, live)
                            except Exception:
                                logger.exception("Could not persist caller memory for %s", live.provider_call_sid)
                        await state.broadcast(
                            "call.updated", _with_live_language(updated, live)
                        )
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

    return router
