"""Telephony integration tests: ConversationRelay tuning, Twilio signatures, reconnect, escalation."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import xml.etree.ElementTree as ET
from datetime import datetime

import httpx
import pytest
from conftest import (
    FakeLLM,
    content_script,
    make_guardrails,
    make_real_settings,
    make_settings,
    prompt_frame,
    receive_voice_reply,
    recv_json_until,
    setup_frame,
    tool_call_script,
)
from twilio.request_validator import RequestValidator

from app.config import GuardrailSettings
from app.db import GitHubIssuesClient
from app.models import ACK_MIXED, WELCOME_GREETING
from app.state import AppState
from app.tools import ToolRuntime, dispatch_tool
from app.twilio_client import MockTwilioGateway

AUTH_TOKEN = "test-auth-token"
ISSUE_URL = "https://github.com/acme/signalroom/issues/12"


def _twiml_relay(response) -> dict[str, str]:
    root = ET.fromstring(response.text)
    connect = root.find("Connect")
    assert connect is not None
    relay = connect.find("ConversationRelay")
    assert relay is not None
    return dict(relay.attrib)


def test_settings_tuning_defaults_and_signature_toggle():
    mock = make_settings()
    assert mock.twilio_validate_signatures is False
    assert mock.twilio_transcription_provider == "Deepgram"
    assert mock.twilio_speech_model == "flux"
    assert mock.twilio_eot_threshold == "0.8"
    assert mock.twilio_speech_timeout == "3000"
    assert mock.twilio_tts_provider == "ElevenLabs"
    assert mock.twilio_tts_voice == "UgBBYS2sOqTuMpoF3BR0-v4_turbo"
    assert mock.twilio_interrupt_sensitivity == "medium"
    assert mock.twilio_ignore_backchannel is True
    assert mock.twilio_speech_hints == (
        "payments-worker,checkout-api,auth-gateway,SEV-1,SEV-2,SignalRoom,rollback,INC-001"
    )
    assert mock.escalation_phone_number == ""

    live = make_real_settings()
    assert live.twilio_validate_signatures is True
    assert live.public_http_base == "https://test.example.com"

    disabled = make_real_settings(twilio_validate_signatures=False)
    assert disabled.twilio_validate_signatures is False

    custom = make_settings(
        escalation_phone_number="+15550107777",
        public_base_url="https://voice.example.com/",
        twilio_tts_voice="customVoice-v4_turbo",
    )
    assert custom.escalation_phone_number == "+15550107777"
    assert custom.public_http_base == "https://voice.example.com"
    assert custom.twilio_tts_voice == "customVoice-v4_turbo"

    with pytest.raises(Exception):
        make_settings(escalation_phone_number="555-0100")
    with pytest.raises(Exception):
        make_settings(twilio_eot_threshold="nope")


def test_twiml_renders_deepgram_flux_and_elevenlabs_v4_turbo(client_factory):
    client, _ = client_factory()
    with client:
        response = client.post(
            "/twiml",
            data={"CallSid": "CA123", "From": "+15550100001", "To": "+15550100002"},
        )
        assert response.status_code == 200
        attrs = _twiml_relay(response)
        assert attrs["url"] == "wss://test.example.com/ws/voice"
        assert attrs["welcomeGreeting"] == WELCOME_GREETING
        assert attrs["transcriptionProvider"] == "Deepgram"
        assert attrs["speechModel"] == "flux"
        assert attrs["eotThreshold"] == "0.8"
        assert attrs["speechTimeout"] == "3000"
        assert attrs["ttsProvider"] == "ElevenLabs"
        assert attrs["voice"] == "UgBBYS2sOqTuMpoF3BR0-v4_turbo"
        assert "speed" not in attrs["voice"].lower()
        assert attrs["interruptSensitivity"] == "medium"
        assert attrs["ignoreBackchannel"] == "true"
        assert attrs["hints"] == (
            "payments-worker,checkout-api,auth-gateway,SEV-1,SEV-2,"
            "SignalRoom,rollback,INC-001"
        )
        assert attrs["dtmfDetection"] == "true"
        assert attrs["reportInputDuringAgentSpeech"] == "dtmf"
        assert attrs["echoPromptFiltering"] == "true"
        assert attrs["applicationReconnect"] == "true"


def test_twiml_uses_configured_tuning_overrides(client_factory):
    client, _ = client_factory(
        settings=make_settings(
            twilio_speech_timeout="4500",
            twilio_interrupt_sensitivity="high",
            twilio_ignore_backchannel=False,
            twilio_speech_hints="payments-worker,SEV-1",
        )
    )
    with client:
        response = client.post("/twiml")
        assert response.status_code == 200
        attrs = _twiml_relay(response)
        assert attrs["speechTimeout"] == "4500"
        assert attrs["interruptSensitivity"] == "high"
        assert attrs["ignoreBackchannel"] == "false"
        assert attrs["hints"] == "payments-worker,SEV-1"


def test_twiml_signature_validation_accepts_valid_and_rejects_missing_or_invalid(client_factory):
    client, app = client_factory(settings=make_real_settings(), llm=FakeLLM())
    assert app.state.settings.twilio_validate_signatures is True
    validator = RequestValidator(AUTH_TOKEN)
    params = {"CallSid": "CA123", "From": "+15550100001", "To": "+15550100002"}
    url = "https://test.example.com/twiml"
    valid_signature = validator.compute_signature(url, params)

    with client:
        missing = client.post("/twiml", data=params)
        assert missing.status_code == 403
        assert missing.json()["detail"]["code"] == "invalid_signature"

        invalid = client.post(
            "/twiml",
            data=params,
            headers={"X-Twilio-Signature": "invalid-signature"},
        )
        assert invalid.status_code == 403
        assert invalid.json()["detail"]["code"] == "invalid_signature"

        accepted = client.post(
            "/twiml",
            data=params,
            headers={"X-Twilio-Signature": valid_signature},
        )
        assert accepted.status_code == 200
        assert _twiml_relay(accepted)["speechModel"] == "flux"

        query_url = "https://test.example.com/twiml?source=voice"
        query_signature = validator.compute_signature(query_url, params)
        query_ok = client.post(
            "/twiml?source=voice",
            data=params,
            headers={"X-Twilio-Signature": query_signature},
        )
        assert query_ok.status_code == 200


def test_signature_validation_bypasses_mock_mode_and_explicit_disable(client_factory):
    mock_client, _ = client_factory()
    with mock_client:
        assert mock_client.post("/twiml", data={"CallSid": "CA1"}).status_code == 200

    disabled_client, _ = client_factory(
        settings=make_real_settings(twilio_validate_signatures=False),
        llm=FakeLLM(),
    )
    with disabled_client:
        assert disabled_client.post("/twiml").status_code == 200
        assert disabled_client.post(
            "/sms/inbound", data={"From": "+15550100095", "Body": "STATUS"}
        ).status_code == 200


def test_sms_inbound_signature_validation_live_mode(client_factory):
    client, _ = client_factory(settings=make_real_settings(), llm=FakeLLM())
    validator = RequestValidator(AUTH_TOKEN)
    url = "https://test.example.com/sms/inbound"
    params = {"From": "+15550100095", "Body": "STATUS"}
    valid_signature = validator.compute_signature(url, params)

    with client:
        missing = client.post("/sms/inbound", data=params)
        assert missing.status_code == 403
        assert missing.json()["detail"]["code"] == "invalid_signature"

        invalid = client.post(
            "/sms/inbound",
            data=params,
            headers={"X-Twilio-Signature": "bad"},
        )
        assert invalid.status_code == 403

        accepted = client.post(
            "/sms/inbound",
            data=params,
            headers={"X-Twilio-Signature": valid_signature},
        )
        assert accepted.status_code == 200
        assert "You have no open incidents." in accepted.text

        # Unsigned JSON cannot bypass Twilio validation in live mode.
        json_blocked = client.post(
            "/sms/inbound", json={"From": "+15550100095", "Body": "RESOLVE"}
        )
        assert json_blocked.status_code == 403
        assert json_blocked.json()["detail"]["code"] == "invalid_signature"


def test_voice_websocket_signature_validation_live_mode(client_factory):
    llm = FakeLLM(default_content="All systems are clear.")
    client, _ = client_factory(settings=make_real_settings(), llm=llm)
    validator = RequestValidator(AUTH_TOKEN)
    valid_signature = validator.compute_signature("wss://test.example.com/ws/voice", {})

    with client:
        with client.websocket_connect("/ws/voice") as voice:
            closed = voice.receive()
            assert closed["type"] == "websocket.close"
            assert closed["code"] == 1008

        with client.websocket_connect(
            "/ws/voice", headers={"X-Twilio-Signature": "invalid"}
        ) as voice:
            closed = voice.receive()
            assert closed["type"] == "websocket.close"
            assert closed["code"] == 1008

        with client.websocket_connect(
            "/ws/voice", headers={"X-Twilio-Signature": valid_signature}
        ) as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Check everything."))
            frames = receive_voice_reply(voice)
            assert frames == [
                {"type": "text", "token": "All systems are clear.", "last": True}
            ]

    assert len(llm.calls) == 1


def test_voice_reconnect_restores_history_and_pending_rollback(client_factory):
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_rb",
                        "name": "rollback_service",
                        "arguments": {"service_name": "payments-worker", "confirmed": False},
                    }
                ]
            ),
            content_script(
                "Payments worker is in outage. Press 1 to confirm the rollback or 2 to cancel."
            ),
            "All systems are within normal limits.",
        ]
    )
    client, app = client_factory(
        llm=llm,
        guardrails=make_guardrails(max_call_seconds=30.0),
    )
    call_sid = "CAreconnect0001"
    number = "+15550100099"

    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"

            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(call_sid=call_sid, from_number=number))
                assert dashboard.receive_json()["type"] == "call.updated"
                voice.send_json(prompt_frame("Roll back payments-worker."))
                frames = receive_voice_reply(voice)
                assert frames[-1] == {
                    "type": "text",
                    "token": "Payments worker is in outage.",
                    "last": True,
                }
                recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "transcript.chunk"
                    and frame["data"].get("role") == "agent"
                    and frame["data"].get("final") is True,
                    limit=40,
                )

            # The dropped socket is finalized, but session state stays in the grace window.
            deadline = time.monotonic() + 3.0
            call_id: str | None = None
            while time.monotonic() < deadline:
                calls = client.get("/api/calls").json()["calls"]
                if calls and calls[0]["status"] == "completed":
                    call_id = calls[0]["id"]
                    break
                time.sleep(0.02)
            assert call_id is not None
            first_call = client.get("/api/calls").json()["calls"][0]
            assert first_call["id"] == call_id
            assert first_call["returning_caller"] is False
            assert first_call["prior_call_count"] == 0
            state = app.state.app_state
            assert state.get_pending_rollback(call_id) == "payments-worker"

            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(
                    setup_frame(
                        call_sid=call_sid,
                        from_number=number,
                        connection_type="reconnect",
                    )
                )
                events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "call.reconnected",
                    limit=200,
                )
                reconnected = events[-1]["data"]
                assert reconnected["provider_call_sid"] == call_sid
                assert reconnected["call_id"] == call_id
                assert reconnected["restored_history_messages"] >= 3
                assert reconnected["pending_rollback"] == "payments-worker"
                assert reconnected["reconnected_at"].endswith("Z")

                call_event = next(
                    frame
                    for frame in events
                    if frame.get("type") == "call.updated"
                    and frame["data"].get("status") == "in_progress"
                )
                assert call_event["data"]["id"] == call_id
                assert call_event["data"]["returning_caller"] is False
                assert call_event["data"]["prior_call_count"] == 0

                # The restored pending rollback still responds to DTMF 1.
                assert state.get_pending_rollback(call_id) == "payments-worker"
                voice.send_json({"type": "dtmf", "digit": "1"})
                confirm = voice.receive_json()
                assert confirm == {
                    "type": "text",
                    "token": "Rollback confirmed. Payments worker is already healthy.",
                    "last": True,
                }

                # The next turn continues from the restored conversation history.
                voice.send_json(prompt_frame("What is the status now?"))
                frames = receive_voice_reply(voice)
                assert frames == [
                    {
                        "type": "text",
                        "token": "All systems are within normal limits.",
                        "last": True,
                    }
                ]
                assert all(frame.get("token") != WELCOME_GREETING for frame in frames)

        # The reconnected call still counts as one call for caller memory.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            calls = client.get("/api/calls").json()["calls"]
            if calls and calls[0]["status"] == "completed":
                break
            time.sleep(0.02)
        final_call = client.get("/api/calls").json()["calls"][0]
        assert final_call["id"] == call_id
        assert final_call["returning_caller"] is False
        assert final_call["prior_call_count"] == 0
        connection = sqlite3.connect(app.state.app_state.db_path)
        try:
            profile = connection.execute(
                "SELECT call_count FROM caller_profiles WHERE caller_number = ?",
                (number,),
            ).fetchone()
        finally:
            connection.close()
        assert profile is not None and int(profile[0]) == 1

    last_messages = llm.calls[-1]["messages"]
    user_messages = [
        message.get("content")
        for message in last_messages
        if message.get("role") == "user"
    ]
    assert "Roll back payments-worker." in user_messages
    assert "What is the status now?" in user_messages
    assert any(
        message.get("role") == "assistant"
        and message.get("content") == "Payments worker is in outage."
        for message in last_messages
    )


def _github_handler(requests: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST" and request.url.path.endswith("/issues"):
            return httpx.Response(201, json={"number": 12, "html_url": ISSUE_URL})
        if request.method == "POST" and "/comments" in request.url.path:
            return httpx.Response(201, json={"id": 1})
        match_path = request.url.path
        if request.method == "PATCH" and match_path.endswith("/issues/12"):
            return httpx.Response(
                200, json={"number": 12, "state": "closed", "html_url": ISSUE_URL}
            )
        return httpx.Response(404, json={"message": "Not Found"})

    return handler


def test_escalate_to_human_persists_broadcasts_and_comments_on_github(client_factory):
    requests: list[httpx.Request] = []
    github = GitHubIssuesClient(
        token="tok",
        repo="acme/signalroom",
        transport=httpx.MockTransport(_github_handler(requests)),
    )
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_inc",
                        "name": "create_or_update_incident",
                        "arguments": {
                            "title": "Payments worker outage",
                            "severity": "sev1",
                            "service_name": "payments-worker",
                            "summary": "Error rate is 81.2% on v5.2.0.",
                            "status": "open",
                        },
                    }
                ]
            ),
            content_script("Incident one is open for payments worker."),
            tool_call_script(
                [
                    {
                        "id": "call_esc",
                        "name": "escalate_to_human",
                        "arguments": {
                            "reason": "Caller asked for a human engineer",
                            "incident_id": "INC-001",
                            "summary": "Payments worker outage check.",
                        },
                    }
                ]
            ),
            content_script("I am handing this to a human engineer now."),
        ]
    )
    client, app = client_factory(
        llm=llm,
        github=github,
        settings=make_settings(escalation_phone_number="+15550107777"),
    )
    call_sid = "CAescalate0001"
    number = "+15550100091"

    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"
            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(call_sid=call_sid, from_number=number))
                assert dashboard.receive_json()["type"] == "call.updated"

                voice.send_json(prompt_frame("Open an incident for payments-worker."))
                first = receive_voice_reply(voice)
                assert first[-1]["token"] == "Incident one is open for payments worker."

                voice.send_json(prompt_frame("I want to talk to a human engineer."))
                second = receive_voice_reply(voice)
                assert second == [
                    {"type": "text", "token": ACK_MIXED, "last": False},
                    {
                        "type": "text",
                        "token": "I am handing this to a human engineer now.",
                        "last": True,
                    },
                ]

                events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "tool.completed"
                    and frame["data"].get("name") == "escalate_to_human",
                    limit=200,
                )

                escalation_event = next(
                    frame for frame in events if frame.get("type") == "escalation.created"
                )
                data = escalation_event["data"]
                assert set(data) == {
                    "call_sid",
                    "caller_number",
                    "incident_id",
                    "reason",
                    "summary",
                    "created_at",
                }
                assert data["call_sid"] == call_sid
                assert data["caller_number"] == number
                assert data["incident_id"] == "INC-001"
                assert data["reason"] == "Caller asked for a human engineer"
                assert data["summary"] == "Payments worker outage check."
                assert data["created_at"].endswith("Z")

                completed = events[-1]["data"]
                assert completed["ok"] is True
                assert completed["result"]["status"] == "escalated"
                assert completed["result"]["incident_id"] == "INC-001"
                assert completed["result"]["handoff_phone_number"] == "+15550107777"

                # Async GitHub handoff comment is posted to the linked issue.
                deadline = time.monotonic() + 3.0
                comment_requests: list[httpx.Request] = []
                while time.monotonic() < deadline:
                    comment_requests = [
                        request
                        for request in requests
                        if request.method == "POST"
                        and request.url.path == "/repos/acme/signalroom/issues/12/comments"
                    ]
                    if comment_requests:
                        break
                    time.sleep(0.02)
                assert comment_requests
                comment_body = json.loads(comment_requests[0].content)["body"]
                assert "Human handoff requested" in comment_body
                assert "Caller asked for a human engineer" in comment_body
                assert "Payments worker outage check." in comment_body
                assert "+15550107777" in comment_body
                assert number in comment_body
                assert call_sid in comment_body

    connection = sqlite3.connect(app.state.app_state.db_path)
    try:
        rows = connection.execute(
            "SELECT call_sid, caller_number, incident_id, reason, summary, created_at "
            "FROM escalations"
        ).fetchall()
    finally:
        connection.close()
    assert len(rows) == 1
    row = rows[0]
    assert row[:5] == (
        call_sid,
        number,
        "INC-001",
        "Caller asked for a human engineer",
        "Payments worker outage check.",
    )
    assert datetime.fromisoformat(row[5].replace("Z", "+00:00")) == datetime.fromisoformat(
        data["created_at"].replace("Z", "+00:00")
    )


@pytest.mark.asyncio
async def test_escalate_to_human_tool_links_open_incident_and_defaults_summary(tmp_path):
    state = AppState(
        tmp_path / "escalation.db",
        GuardrailSettings(),
        escalation_phone_number="+15550107777",
    )
    runtime = ToolRuntime(
        state=state,
        gateway=MockTwilioGateway(),
        call_id="call_esc_1",
        caller_number="+15550100077",
        call_sid="CAesc0001",
    )
    created = await dispatch_tool(
        "create_or_update_incident",
        {
            "title": "Auth tokens failing",
            "severity": "sev2",
            "service_name": "auth-api",
            "summary": "Token validation latency is elevated.",
            "status": "open",
        },
        runtime,
    )
    assert created.ok

    envelope = await dispatch_tool(
        "escalate_to_human",
        {"reason": "Caller is frustrated and wants a person"},
        runtime,
    )
    assert envelope.ok and envelope.result is not None
    assert envelope.result["status"] == "escalated"
    assert envelope.result["call_sid"] == "CAesc0001"
    assert envelope.result["caller_number"] == "+15550100077"
    assert envelope.result["incident_id"] == "INC-001"
    assert envelope.result["summary"] == "Caller is frustrated and wants a person"
    assert envelope.result["handoff_phone_number"] == "+15550107777"
    assert envelope.result["created_at"].endswith("Z")

    persisted = await state.list_escalations()
    assert len(persisted) == 1
    assert persisted[0].incident_id == "INC-001"
    assert persisted[0].reason == "Caller is frustrated and wants a person"

    missing = await dispatch_tool(
        "escalate_to_human",
        {"reason": "Requested handoff", "incident_id": "INC-999"},
        runtime,
    )
    assert missing.ok is False
    assert missing.error is not None
    assert missing.error.code == "incident_not_found"


@pytest.mark.asyncio
async def test_reconnect_grace_expiry_clears_session_and_pending_rollback(tmp_path):
    state = AppState(
        tmp_path / "grace.db",
        GuardrailSettings(),
        reconnect_grace_seconds=0.05,
    )
    call = await state.create_call(
        provider_call_sid="CAgrace0001",
        direction="inbound",
        mode="twilio",
        from_number="+15550100001",
        to_number="+15550100002",
        status="in_progress",
    )
    live = await state.sessions.create_or_get(call)
    live.history.append({"role": "user", "content": "Roll back payments-worker."})
    state.set_pending_rollback(live.call_id, "payments-worker")
    live.ended = True

    state.park_session_for_reconnect(live)
    assert await state.sessions.get("CAgrace0001") is live
    assert state.get_pending_rollback(live.call_id) == "payments-worker"

    await asyncio.sleep(0.15)
    assert await state.sessions.get("CAgrace0001") is None
    assert state.get_pending_rollback(live.call_id) is None
