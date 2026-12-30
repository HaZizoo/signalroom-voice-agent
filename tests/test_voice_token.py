"""Browser calling: voice token endpoint, demo-token guard, and client:* callers."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any

import jwt
from conftest import (
    FakeLLM,
    content_script,
    make_real_settings,
    prompt_frame,
    receive_voice_reply,
    recv_json_until,
    setup_frame,
    tool_call_script,
)

from app.twilio_client import MockTwilioGateway

REASON = (
    "Browser calling activates once Twilio API Key & TwiML App SID are configured in live mode."
)
IDENTITY_PATTERN = re.compile(r"^judge_[0-9a-f]{12}$")
API_KEY_SECRET = "test-api-key-secret-0123456789abcdef"
LIVE_CREDENTIALS: dict[str, Any] = {
    "twilio_api_key_sid": "SK" + "1" * 32,
    "twilio_api_key_secret": API_KEY_SECRET,
    "twilio_twiml_app_sid": "AP" + "2" * 32,
}


def test_voice_token_mock_mode_returns_disabled_fallback(client_factory):
    client, _ = client_factory()
    with client:
        first = client.post("/api/voice/token")
        second = client.post("/api/voice/token")

    assert first.status_code == 200
    assert second.status_code == 200
    body = first.json()
    assert set(body) == {"enabled", "mode", "token", "identity", "reason"}
    assert body["enabled"] is False
    assert body["mode"] == "mock"
    assert body["token"] is None
    assert body["reason"] == REASON
    assert IDENTITY_PATTERN.fullmatch(body["identity"])
    assert second.json()["identity"] != body["identity"]


def test_voice_token_live_mode_missing_api_key_returns_unconfigured(client_factory):
    client, _ = client_factory(settings=make_real_settings())
    with client:
        response = client.post("/api/voice/token")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"enabled", "mode", "token", "identity", "reason"}
    assert body["enabled"] is False
    assert body["mode"] == "unconfigured"
    assert body["token"] is None
    assert body["reason"] == REASON
    assert IDENTITY_PATTERN.fullmatch(body["identity"])


def test_voice_token_live_mode_mints_voice_jwt(client_factory):
    settings = make_real_settings(**LIVE_CREDENTIALS, voice_token_ttl_seconds=600)
    client, _ = client_factory(settings=settings)
    with client:
        response = client.post("/api/voice/token")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"enabled", "mode", "token", "identity", "expires_in"}
    assert body["enabled"] is True
    assert body["mode"] == "live"
    assert body["expires_in"] == 600
    assert IDENTITY_PATTERN.fullmatch(body["identity"])
    assert isinstance(body["token"], str) and body["token"]

    claims = jwt.decode(
        body["token"],
        API_KEY_SECRET,
        algorithms=["HS256"],
        options={"verify_aud": False},
    )
    voice = claims["grants"]["voice"]
    assert voice["outgoing"]["application_sid"] == settings.twilio_twiml_app_sid
    assert "incoming" not in voice
    assert claims["grants"]["identity"] == body["identity"]
    assert claims["sub"] == settings.twilio_account_sid
    assert claims["iss"] == settings.twilio_api_key_sid
    assert claims["exp"] - claims["nbf"] == 600


def test_voice_token_respects_demo_access_token(client_factory):
    settings = make_real_settings(
        **LIVE_CREDENTIALS,
        demo_access_token="judge-demo-secret",
    )
    client, _ = client_factory(settings=settings)
    with client:
        missing = client.post("/api/voice/token")
        wrong = client.post("/api/voice/token", headers={"X-Demo-Token": "wrong"})
        header_ok = client.post(
            "/api/voice/token", headers={"X-Demo-Token": "judge-demo-secret"}
        )
        bearer_ok = client.post(
            "/api/voice/token",
            headers={"Authorization": "Bearer judge-demo-secret"},
        )

    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert header_ok.status_code == 200 and header_ok.json()["enabled"] is True
    assert bearer_ok.status_code == 200 and bearer_ok.json()["enabled"] is True


def test_voice_token_rate_limits_per_ip(client_factory):
    client, _ = client_factory()
    with client:
        statuses = [client.post("/api/voice/token").status_code for _ in range(11)]

    assert statuses[:10] == [200] * 10
    assert statuses[10] == 429


class CountingMockGateway(MockTwilioGateway):
    def __init__(self) -> None:
        self.sms_destinations: list[str] = []

    async def send_sms(self, to_number: str, body: str) -> Any:
        self.sms_destinations.append(to_number)
        return await super().send_sms(to_number, body)


def test_twiml_and_session_handle_client_browser_caller_without_pstn_sms(client_factory):
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_incident",
                        "name": "create_or_update_incident",
                        "arguments": {
                            "title": "Payments worker outage",
                            "severity": "sev1",
                            "service_name": "payments-worker",
                            "summary": "Error rate is 81.2% on version 5.2.",
                            "status": "investigating",
                        },
                    },
                    {
                        "id": "call_sms",
                        "name": "send_sms_summary",
                        "arguments": {
                            "incident_id": "INC-001",
                            "message": "INC-001 is open on payments-worker.",
                        },
                    },
                ]
            ),
            content_script("I opened INC-001 and put the SMS summary in the dashboard log."),
        ]
    )
    gateway = CountingMockGateway()
    client, _ = client_factory(llm=llm, gateway=gateway)
    call_sid = "CAbrowser0001"

    with client:
        twiml_response = client.post(
            "/twiml",
            data={
                "From": "client:judge_abc123",
                "To": "+15550100002",
                "CallSid": call_sid,
                "Direction": "inbound",
            },
        )
        assert twiml_response.status_code == 200
        root = ET.fromstring(twiml_response.text)
        assert root.find("./Connect/ConversationRelay") is not None

        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"
            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(
                    setup_frame(
                        call_sid=call_sid,
                        from_number="client:judge_abc123",
                        to_number="+15550100002",
                    )
                )
                setup_event = dashboard.receive_json()
                assert setup_event["type"] == "call.updated"
                assert setup_event["data"]["from_number"] == "client:judge_abc123"
                assert setup_event["data"]["returning_caller"] is False

                voice.send_json(
                    prompt_frame("Open an incident and send me the summary.")
                )
                frames = receive_voice_reply(voice)
                assert frames[-1]["type"] == "text" and frames[-1]["last"] is True

                events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "sms.updated",
                    limit=60,
                )
                sms_event = events[-1]
                sms = sms_event["data"]
                assert sms["to_number"] == "client:judge_abc123"
                assert sms["incident_id"] == "INC-001"
                assert sms["mode"] == "mock"
                assert sms["status"] == "mock_sent"
                assert sms["provider_message_sid"].startswith("BROWSER-")
                assert "INC-001 is open on payments-worker." in sms["message"]

    assert gateway.sms_destinations == []
    system_prompt = llm.calls[0]["messages"][0]["content"]
    assert "caller_handle: caller_" in system_prompt
    assert "client:judge_abc123" not in system_prompt
