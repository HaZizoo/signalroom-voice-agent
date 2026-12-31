"""Hardened voice guardrails: silence timer lifecycle and warm handoff briefs."""

from __future__ import annotations

import json
import time

import pytest
from conftest import (
    FakeLLM,
    content_script,
    make_guardrails,
    make_settings,
    prompt_frame,
    receive_voice_reply,
    recv_json_until,
    setup_frame,
    tool_call_script,
)
from fastapi.testclient import TestClient

from app.config import GuardrailSettings
from app.main import create_app
from app.models import SILENCE_CHECK_IN
from app.pii import tokenize_caller_id
from app.spoken import sanitize_spoken
from app.state import AppState
from app.tools import ToolRuntime, dispatch_tool
from app.twilio_client import MockTwilioGateway


def test_settings_silence_prompt_seconds_drives_silence_timer(tmp_path):
    settings = make_settings(call_silence_prompt_seconds=0.05)
    app = create_app(
        settings,
        db_path=tmp_path / "settings-silence.db",
        llm=FakeLLM(),
        twilio=MockTwilioGateway(),
    )
    with TestClient(app) as client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            frame = voice.receive_json()
            assert frame == {"type": "text", "token": SILENCE_CHECK_IN, "last": True}


def test_silence_timer_disabled_when_prompt_seconds_non_positive(client_factory):
    client, _ = client_factory(
        llm=FakeLLM(),
        guardrails=make_guardrails(
            silence_prompt_seconds=0.0,
            silence_hangup_seconds=0.05,
            max_call_seconds=5.0,
        ),
    )
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            # Past the hangup deadline: with the timer disabled the call stays open.
            time.sleep(0.15)
            voice.send_json(prompt_frame("Are services healthy?"))
            frames = receive_voice_reply(voice)
            assert frames[-1]["last"] is True
            assert all(frame.get("token") != SILENCE_CHECK_IN for frame in frames)


def test_silence_check_in_fires_once_per_silent_stretch_and_rearms_after_turn(client_factory):
    client, _ = client_factory(
        llm=FakeLLM(),
        guardrails=make_guardrails(
            silence_prompt_seconds=0.05,
            silence_hangup_seconds=5.0,
            max_call_seconds=10.0,
        ),
    )
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            check_in = voice.receive_json()
            assert check_in == {"type": "text", "token": SILENCE_CHECK_IN, "last": True}

            # Wait for several prompt intervals: still only one check-in queued.
            time.sleep(0.15)
            voice.send_json(prompt_frame("Are services healthy?"))
            frames = receive_voice_reply(voice)
            assert all(frame.get("token") != SILENCE_CHECK_IN for frame in frames)

            # After the agent finishes speaking, a fresh silent stretch re-arms once.
            rearmed = voice.receive_json()
            assert rearmed == {"type": "text", "token": SILENCE_CHECK_IN, "last": True}


def test_silence_timer_reset_when_prompt_arrives_before_deadline(client_factory):
    client, _ = client_factory(
        llm=FakeLLM(),
        guardrails=make_guardrails(
            silence_prompt_seconds=0.3,
            silence_hangup_seconds=5.0,
            max_call_seconds=10.0,
        ),
    )
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            time.sleep(0.18)
            voice.send_json(prompt_frame("Are services healthy?"))
            first = receive_voice_reply(voice)
            assert all(frame.get("token") != SILENCE_CHECK_IN for frame in first)

            # Past the original deadline but before the restarted one.
            time.sleep(0.18)
            voice.send_json(prompt_frame("Check again please."))
            second = receive_voice_reply(voice)
            assert all(frame.get("token") != SILENCE_CHECK_IN for frame in second)


def test_silence_timer_reset_when_dtmf_arrives_before_deadline(client_factory):
    client, _ = client_factory(
        llm=FakeLLM(),
        guardrails=make_guardrails(
            silence_prompt_seconds=0.3,
            silence_hangup_seconds=5.0,
            max_call_seconds=10.0,
        ),
    )
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            time.sleep(0.18)
            voice.send_json({"type": "dtmf", "digit": "9"})
            # Past the original deadline, before the DTMF-reset deadline.
            time.sleep(0.18)
            voice.send_json(prompt_frame("Are services healthy?"))
            frames = receive_voice_reply(voice)
            assert all(frame.get("token") != SILENCE_CHECK_IN for frame in frames)


@pytest.mark.asyncio
async def test_escalate_to_human_returns_pii_free_warm_handoff_brief(tmp_path):
    state = AppState(
        tmp_path / "handoff-brief.db",
        GuardrailSettings(),
        escalation_phone_number="+15550107777",
    )
    runtime = ToolRuntime(
        state=state,
        gateway=MockTwilioGateway(),
        call_id="call_brief_1",
        caller_number="+15550100077",
        call_sid="CAbrief0001",
        caller_hash_salt="test-salt",
    )
    created = await dispatch_tool(
        "create_or_update_incident",
        {
            "title": "Checkout failures",
            "severity": "sev2",
            "service_name": "checkout-api",
            "summary": "Checkout requests are failing.",
            "status": "open",
        },
        runtime,
    )
    assert created.ok

    envelope = await dispatch_tool(
        "escalate_to_human",
        {
            "reason": "Caller at +15550100077 asked for a human engineer",
            "summary": "Caller +15550100077 reports checkout failing.",
        },
        runtime,
    )
    assert envelope.ok and envelope.result is not None
    brief = envelope.result["handoff_brief"]
    assert set(brief) == {
        "incident_id",
        "service_name",
        "caller_handle",
        "summary",
        "actions_taken",
        "escalation_target",
    }
    assert brief["incident_id"] == "INC-001"
    assert brief["service_name"] == "checkout-api"
    assert brief["caller_handle"] == tokenize_caller_id("+15550100077", "test-salt")
    assert brief["caller_handle"].startswith("caller_")
    assert brief["escalation_target"] == "human on-call engineer via configured handoff line"
    assert any("checkout-api" in action for action in brief["actions_taken"])

    serialized_brief = json.dumps(brief)
    for raw_number in ("+15550100077", "15550100077", "+15550107777", "15550107777"):
        assert raw_number not in serialized_brief
    spoken_summary = sanitize_spoken(brief["summary"])
    assert "15550100077" not in spoken_summary
    assert "+" not in spoken_summary


def test_voice_warm_handoff_surfaces_brief_and_redacts_spoken_phone(client_factory):
    caller_number = "+15550100091"
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_esc",
                        "name": "escalate_to_human",
                        "arguments": {
                            "reason": "Caller requested a human engineer",
                            "summary": f"Caller at {caller_number} needs help with payments-worker.",
                        },
                    }
                ]
            ),
            content_script(
                "I am handing this to a human engineer now. "
                f"I will stay on the line at {caller_number}."
            ),
        ]
    )
    client, _ = client_factory(
        llm=llm,
        settings=make_settings(escalation_phone_number="+15550107777"),
    )
    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"
            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(from_number=caller_number))
                assert dashboard.receive_json()["type"] == "call.updated"
                voice.send_json(prompt_frame("Please get me a human engineer."))
                frames = receive_voice_reply(voice)
                spoken = " ".join(str(frame.get("token", "")) for frame in frames)
                assert "handing this to a human engineer" in spoken
                assert caller_number not in spoken
                assert "15550100091" not in spoken
                assert "+15550107777" not in spoken

                events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "tool.completed"
                    and frame["data"].get("name") == "escalate_to_human",
                    limit=200,
                )
                completed = events[-1]["data"]
                assert completed["ok"] is True
                brief = completed["result"]["handoff_brief"]
                assert brief["caller_handle"].startswith("caller_")
                dumped = json.dumps(brief)
                assert caller_number not in dumped
                assert "+15550107777" not in dumped
