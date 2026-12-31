"""HTTP API, CORS, TwiML, and mock outbound call tests."""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET

from conftest import (
    MOCK_CALL_SID_RE,
    MOCK_PROMPT,
    FakeLLM,
    content_script,
    dashboard_next_call_status,
    make_real_settings,
    make_settings,
    setup_frame,  # noqa: F401  (kept for symmetry with voice tests)
    tool_call_script,
)

from app.config import BROWSER_CALL_UNAVAILABLE_REASON
from app.models import WELCOME_GREETING


def test_health_and_localhost_cors(client_factory):
    client, app = client_factory()
    with client:
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {
            "status": "ok",
            "twilio_mock_mode": True,
            "browser_call_enabled": False,
            "browser_call_reason": BROWSER_CALL_UNAVAILABLE_REASON,
            "service": "signalroom",
        }

        preflight = client.options(
            "/health",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert preflight.status_code in (200, 204)
        assert preflight.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_health_and_snapshot_report_live_browser_calling(client_factory):
    settings = make_real_settings(
        twilio_api_key_sid="SK" + "1" * 32,
        twilio_api_key_secret="test-api-key-secret-0123456789abcdef",
        twilio_twiml_app_sid="AP" + "2" * 32,
    )
    client, _ = client_factory(settings=settings)
    with client:
        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["browser_call_enabled"] is True
        assert body["browser_call_reason"] is None

        with client.websocket_connect("/ws/dashboard") as dashboard:
            snapshot = dashboard.receive_json()
            assert snapshot["data"]["browser_call_enabled"] is True
            assert snapshot["data"]["browser_call_reason"] is None


def test_cors_origins_are_configurable(client_factory):
    client, _ = client_factory(settings=make_settings(cors_origins="https://app.example.com, https://staging.example.com"))
    with client:
        preflight = client.options(
            "/health",
            headers={
                "Origin": "https://staging.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert preflight.status_code in (200, 204)
        assert preflight.headers["access-control-allow-origin"] == "https://staging.example.com"

        blocked = client.options(
            "/health",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert "access-control-allow-origin" not in blocked.headers


def test_twiml_returns_conversationrelay_connect_xml(client_factory):
    client, _ = client_factory()
    with client:
        response = client.post(
            "/twiml",
            data={"CallSid": "CA123", "From": "+15550100001", "To": "+15550100002"},
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/xml")

        root = ET.fromstring(response.text)
        assert root.tag == "Response"
        connect = root.find("Connect")
        assert connect is not None
        assert "action" not in connect.attrib
        relay = connect.find("ConversationRelay")
        assert relay is not None
        assert relay.attrib["url"] == "wss://test.example.com/ws/voice"
        assert relay.attrib["welcomeGreeting"] == WELCOME_GREETING
        assert relay.attrib["dtmfDetection"] == "true"
        assert relay.attrib["reportInputDuringAgentSpeech"] == "dtmf"
        assert relay.attrib["echoPromptFiltering"] == "true"
        assert relay.attrib["applicationReconnect"] == "true"

        empty = client.post("/twiml")
        assert empty.status_code == 200
        assert empty.text == response.text


def test_outbound_mock_call_runs_agent_and_completes(client_factory):
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_diag",
                        "name": "run_service_diagnostic",
                        "arguments": {"service_name": "auth-api", "check_type": "health"},
                    }
                ]
            ),
            content_script("Auth A P I is degraded after a recent deploy."),
        ]
    )
    client, app = client_factory(llm=llm)
    with client:
        response = client.post("/api/calls/outbound", json={"to_number": "+15550100001"})
        assert response.status_code == 202
        call = response.json()["call"]
        assert call["status"] == "queued"
        assert call["direction"] == "outbound"
        assert call["mode"] == "mock"
        assert call["from_number"] is None
        assert call["to_number"] == "+15550100001"
        assert MOCK_CALL_SID_RE.fullmatch(call["provider_call_sid"])

        deadline = time.monotonic() + 3.0
        final_call = None
        while time.monotonic() < deadline:
            calls = client.get("/api/calls").json()["calls"]
            if calls and calls[0]["status"] == "completed":
                final_call = calls[0]
                break
            time.sleep(0.02)

        assert final_call is not None, client.get("/api/calls").json()
        assert final_call["end_reason"] == "mock_complete"
        assert final_call["connected_at"] is not None
        assert final_call["ended_at"] is not None
        assert len(llm.calls) == 2
        assert llm.calls[0]["tools"] is not None
        tool_messages = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"]
        assert len(tool_messages) == 1
        assert '"status":"healthy"' in tool_messages[0]["content"]


def test_outbound_mock_call_broadcasts_ordered_dashboard_events(client_factory):
    llm = FakeLLM(default_content="The service is within normal limits.")
    client, _ = client_factory(llm=llm)
    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            snapshot = dashboard.receive_json()
            assert snapshot["type"] == "snapshot"
            assert snapshot["data"]["calls"] == []
            assert snapshot["data"]["incidents"] == []
            assert snapshot["data"]["twilio_mock_mode"] is True
            assert snapshot["data"]["browser_call_enabled"] is False
            assert snapshot["data"]["browser_call_reason"] == BROWSER_CALL_UNAVAILABLE_REASON
            services = snapshot["data"]["services"]
            assert set(service["service_name"] for service in services) >= {
                "payments-worker",
                "checkout-api",
                "auth-gateway",
            }
            assert all(service["status"] == "healthy" for service in services)

            response = client.post("/api/calls/outbound", json={"to_number": "+15550100002"})
            assert response.status_code == 202

            frames = dashboard_next_call_status(dashboard, "completed")

        assert [frame["type"] for frame in frames] == [
            "call.updated",
            "call.updated",
            "transcript.chunk",
            "transcript.chunk",
            "call.updated",
        ]
        assert frames[0]["data"]["status"] == "queued"
        assert frames[0]["data"]["mode"] == "mock"
        assert frames[1]["data"]["status"] == "in_progress"
        assert frames[1]["data"]["connected_at"] is not None
        assert frames[2]["data"]["role"] == "caller"
        assert frames[2]["data"]["text"] == MOCK_PROMPT
        assert frames[2]["data"]["final"] is True
        assert frames[3]["data"]["role"] == "agent"
        assert frames[3]["data"]["text"] == "The service is within normal limits."
        assert frames[3]["data"]["final"] is True
        assert frames[4]["data"]["status"] == "completed"
        assert frames[4]["data"]["end_reason"] == "mock_complete"


def test_outbound_request_validation_returns_422_and_creates_no_call(client_factory):
    client, _ = client_factory()
    with client:
        bad_phone = client.post("/api/calls/outbound", json={"to_number": "555-0100"})
        assert bad_phone.status_code == 422
        extra_field = client.post(
            "/api/calls/outbound",
            json={"to_number": "+15550100001", "mode": "mock"},
        )
        assert extra_field.status_code == 422
        assert client.get("/api/calls").json() == {"calls": []}
        assert client.get("/api/incidents").json() == {"incidents": []}
