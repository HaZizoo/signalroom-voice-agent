"""Caller PII isolation: opaque handles, redaction, and server-side destinations."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import (
    FakeLLM,
    content_script,
    prompt_frame,
    receive_voice_reply,
    recv_json_until,
    setup_frame,
    tool_call_script,
)

from app.config import GuardrailSettings
from app.pii import mask_phone_for_log, redact_phone_numbers, tokenize_caller_id
from app.state import AppState
from app.tools import ToolRuntime, dispatch_tool
from app.twilio_client import MockTwilioGateway

NUMBER = "+15550100041"
OTHER_NUMBER = "+15550999999"


def _wait_for_completed(client: Any, *, count: int) -> None:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        calls = client.get("/api/calls").json()["calls"]
        completed = [call for call in calls if call["status"] == "completed"]
        if len(completed) >= count:
            return
        time.sleep(0.02)
    raise AssertionError(client.get("/api/calls").json())


class RecordingGateway(MockTwilioGateway):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_sms(self, to_number: str, body: str) -> Any:
        self.sent.append((to_number, body))
        return await super().send_sms(to_number, body)


def test_tokenize_caller_id_is_deterministic_and_salt_sensitive():
    first = tokenize_caller_id(NUMBER, "pepper-one")
    again = tokenize_caller_id(NUMBER, "pepper-one")
    other_salt = tokenize_caller_id(NUMBER, "pepper-two")

    assert first == again
    assert first != other_salt
    assert re.fullmatch(r"caller_[0-9a-f]{8,12}", first)
    assert NUMBER not in first
    assert first != tokenize_caller_id(NUMBER, "")


def test_mask_phone_for_log_and_redact_phone_numbers():
    assert mask_phone_for_log(NUMBER) == "+1555***0041"
    assert mask_phone_for_log("client:web-42") == "client:web-42"
    assert mask_phone_for_log("") == "unknown"

    text = f"Call {NUMBER} or +447700900123 before the deploy."
    redacted = redact_phone_numbers(text)
    assert NUMBER not in redacted
    assert "+447700900123" not in redacted
    assert redacted.count("[redacted-phone]") == 2
    assert redacted.startswith("Call ") and redacted.endswith(" before the deploy.")


def test_returning_caller_prompt_contains_handle_and_never_raw_number(client_factory):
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
                            "summary": "Error rate is 81.2% on v5.2.",
                            "status": "open",
                        },
                    }
                ]
            ),
            content_script("Payments worker is down and incident one is open."),
            content_script("Welcome back. Incident one is still open."),
        ]
    )
    client, _ = client_factory(llm=llm, db_path=None)
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame(from_number=NUMBER))
            voice.send_json(prompt_frame("Open an incident for payments-worker."))
            receive_voice_reply(voice)
        _wait_for_completed(client, count=1)

        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame(from_number=NUMBER))
            # Even if a caller speaks their number, it must not reach the LLM.
            voice.send_json(prompt_frame(f"My number is {NUMBER}. Is the incident still open?"))
            frames = receive_voice_reply(voice)

    assert frames == [
        {"type": "text", "token": "Welcome back.", "last": False},
        {"type": "text", "token": "Incident one is still open.", "last": True},
    ]
    assert len(llm.calls) == 3
    second_messages = llm.calls[2]["messages"]
    system_prompt = second_messages[0]["content"]
    handle = tokenize_caller_id(NUMBER, "")
    assert handle in system_prompt
    assert "Returning caller: yes. Prior calls: 1." in system_prompt
    assert NUMBER not in system_prompt
    for call in llm.calls:
        payload = json.dumps(call["messages"], default=str)
        assert NUMBER not in payload
    assert handle in json.dumps(second_messages, default=str)


def test_sms_summary_resolves_server_side_number_and_llm_never_sees_raw_phone(client_factory):
    gateway = RecordingGateway()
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
                            "summary": "Error rate is 81.2% on v5.2.",
                            "status": "open",
                        },
                    }
                ]
            ),
            tool_call_script(
                [
                    {
                        "id": "call_sms",
                        "name": "send_sms_summary",
                        "arguments": {
                            "to_number": OTHER_NUMBER,
                            "incident_id": "INC-001",
                            "message": "INC-001 payments-worker outage: 81.2% errors on v5.2.",
                        },
                    }
                ]
            ),
            content_script("The S M S summary is sent."),
        ]
    )
    client, _ = client_factory(llm=llm, gateway=gateway)
    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"
            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(from_number=NUMBER))
                voice.send_json(
                    prompt_frame("Open an incident for payments-worker and text me the summary.")
                )
                frames = receive_voice_reply(voice)
                events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "sms.updated",
                    limit=40,
                )

    assert frames[-1] == {"type": "text", "token": "The S M S summary is sent.", "last": True}
    sms = events[-1]["data"]
    assert sms["to_number"] == NUMBER
    assert len(gateway.sent) == 1
    assert gateway.sent[0][0] == NUMBER
    assert all(number == NUMBER for number, _ in gateway.sent)

    assert len(llm.calls) == 3
    handle = tokenize_caller_id(NUMBER, "")
    assert handle in llm.calls[0]["messages"][0]["content"]
    for call in llm.calls:
        payload = json.dumps(call["messages"], default=str)
        assert NUMBER not in payload
        assert OTHER_NUMBER not in payload
        assert '"to_number"' not in payload


@pytest.mark.asyncio
async def test_sms_tool_ignores_placeholder_and_uses_verified_session_caller(tmp_path: Path):
    state = AppState(tmp_path / "pii.db", GuardrailSettings())
    gateway = RecordingGateway()
    runtime = ToolRuntime(
        state=state,
        gateway=gateway,
        call_id="call_pii_1",
        caller_number=NUMBER,
        call_sid="CApii0001",
    )
    created = await dispatch_tool(
        "create_or_update_incident",
        {
            "title": "Auth tokens failing",
            "severity": "sev2",
            "service_name": "auth-api",
            "summary": "Token validation latency is elevated.",
            "status": "investigating",
        },
        runtime,
    )
    assert created.ok

    envelope = await dispatch_tool(
        "send_sms_summary",
        {
            "to_number": "caller_placeholder_handle",
            "incident_id": "INC-001",
            "message": "Auth A P I is degraded.",
        },
        runtime,
    )
    assert envelope.ok and envelope.result is not None
    assert envelope.result["to_number"] == NUMBER
    assert len(gateway.sent) == 1
    assert gateway.sent[0][0] == NUMBER

    no_caller = ToolRuntime(
        state=state,
        gateway=gateway,
        call_id="call_pii_2",
        caller_number=None,
        call_sid="CApii0002",
    )
    bad = await dispatch_tool(
        "send_sms_summary",
        {"to_number": "5550100", "incident_id": "INC-001", "message": "Bad number."},
        no_caller,
    )
    assert bad.ok is False and bad.error is not None
    assert bad.error.code == "invalid_arguments"
