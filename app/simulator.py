"""Mock call simulation and shared call-summary helpers."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any

from app.clock import utcnow
from app.db import normalize_caller_number
from app.models import Incident, ServiceState, TranscriptChunkData
from app.state import AppState, LiveCall
from app.twilio_client import SimulatedRelaySink
from app.voice_agent import VoiceAgent

logger = logging.getLogger(__name__)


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


def shorten_sentence(text: str, limit: int = 240) -> str:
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


def build_call_summary(live: LiveCall, latest_incident: Incident | None) -> str:
    if latest_incident is not None and latest_incident.updated_at >= live.call.started_at:
        return shorten_sentence(
            f"Handled {latest_incident.id} on {latest_incident.service_name}: "
            f"{latest_incident.title} ({latest_incident.status})."
        )
    for message in reversed(live.history):
        if message.get("role") == "user":
            content = str(message.get("content", "")).strip()
            if content:
                summary = shorten_sentence(f"Caller asked: {content}")
                if summary:
                    return summary
    return "Call ended with no caller request recorded."


async def record_caller_memory(state: AppState, live: LiveCall) -> None:
    if normalize_caller_number(live.caller_number) is None:
        return
    latest = await state.latest_incident_for_caller(live.caller_number)
    summary = build_call_summary(live, latest)
    already_recorded = live.memory_recorded
    await state.record_call_memory(
        live.caller_number,
        summary=summary,
        incident_id=latest.id if latest is not None else None,
        increment=not already_recorded,
    )
    live.memory_recorded = True


async def run_mock_call(
    state: AppState,
    agent: VoiceAgent,
    provider_call_sid: str,
    *,
    alert_service: ServiceState | None = None,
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
            await record_caller_memory(state, live)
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
                await record_caller_memory(state, live)
            if failed is not None:
                await state.broadcast("call.updated", failed)
        except Exception:
            logger.exception("Could not record mock call failure")
    finally:
        if live is not None:
            await state.sessions.remove(provider_call_sid)
