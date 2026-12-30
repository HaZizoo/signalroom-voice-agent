"""End-to-end voice WebSocket tests with mocked streaming LLM responses."""

from __future__ import annotations

import threading

import httpx
from conftest import (
    MOCK_PROMPT,
    MOCK_SMS_SID_RE,
    FakeLLM,
    blocking_script,
    content_script,
    make_guardrails,
    prompt_frame,
    receive_voice_reply,
    recv_json_until,
    setup_frame,
    tool_call_script,
)
from openai import BadRequestError

from app.models import ACK_DIAGNOSTIC, ACK_INCIDENT


def test_voice_tool_call_ack_streams_response_and_broadcasts_events(client_factory):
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
            content_script(
                "Auth A P I is degraded after a recent deploy. Latency is 615 milliseconds.",
                chunks=["Auth A P I is degraded after a recent deploy. ", "Latency is 615 milliseconds."],
            ),
        ]
    )
    client, _ = client_factory(llm=llm)

    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"

            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame())
                call_event = dashboard.receive_json()
                assert call_event["type"] == "call.updated"
                call = call_event["data"]
                assert call["status"] == "in_progress"
                assert call["direction"] == "inbound"
                call_id = call["id"]

                # A partial prompt (last=false) must be ignored.
                voice.send_json(prompt_frame("Check auth", last=False))
                voice.send_json(prompt_frame("Check auth-api for me.", last=True))

                voice_frames = receive_voice_reply(voice)
                assert voice_frames == [
                    {"type": "text", "token": ACK_DIAGNOSTIC, "last": False},
                    {
                        "type": "text",
                        "token": "Auth A P I is degraded after a recent deploy.",
                        "last": True,
                    },
                ]

                # Dashboard sequence proves the ack preceded the tool.
                caller_event = dashboard.receive_json()
                ack_event = dashboard.receive_json()
                started_event = dashboard.receive_json()
                completed_event = dashboard.receive_json()
                final_event = dashboard.receive_json()

                assert caller_event["type"] == "transcript.chunk"
                assert caller_event["data"]["role"] == "caller"
                assert caller_event["data"]["text"] == "Check auth-api for me."
                assert caller_event["data"]["final"] is True
                assert caller_event["data"]["interrupted"] is False
                assert caller_event["data"]["call_id"] == call_id

                assert ack_event["type"] == "transcript.chunk"
                assert ack_event["data"]["role"] == "agent"
                assert ack_event["data"]["text"] == ACK_DIAGNOSTIC
                assert ack_event["data"]["final"] is False
                assert ack_event["data"]["interrupted"] is False
                turn_id = ack_event["data"]["turn_id"]
                assert caller_event["data"]["turn_id"] == turn_id

                assert started_event["type"] == "tool.started"
                assert started_event["data"]["call_id"] == call_id
                assert started_event["data"]["turn_id"] == turn_id
                assert started_event["data"]["tool_call_id"] == "call_diag"
                assert started_event["data"]["name"] == "run_service_diagnostic"
                assert started_event["data"]["arguments"] == {
                    "service_name": "auth-api",
                    "check_type": "health",
                }

                assert completed_event["type"] == "tool.completed"
                assert completed_event["data"]["ok"] is True
                assert completed_event["data"]["error"] is None
                result = completed_event["data"]["result"]
                assert result["service_name"] == "auth-api"
                assert result["status"] == "healthy"
                assert result["latency_ms"] == 112
                assert result["error_rate"] == 0.003
                assert result["recent_deploy"]["status"] == "succeeded"
                assert isinstance(completed_event["data"]["duration_ms"], int)
                assert completed_event["data"]["duration_ms"] >= 0
                assert ack_event["data"]["llm_ttft_ms"] is None

                assert final_event["type"] == "transcript.chunk"
                assert final_event["data"]["role"] == "agent"
                assert final_event["data"]["text"] == "Auth A P I is degraded after a recent deploy."
                assert final_event["data"]["final"] is True
                assert isinstance(final_event["data"]["llm_ttft_ms"], int)
                assert final_event["data"]["llm_ttft_ms"] >= 0

                status = client.get("/api/calls").json()["calls"][0]["status"]
                assert status == "in_progress"

    assert len(llm.calls) == 2
    assert llm.calls[0]["tools"] is not None
    second_messages = llm.calls[1]["messages"]
    tool_messages = [message for message in second_messages if message["role"] == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "call_diag"
    assert '"status":"healthy"' in tool_messages[0]["content"]
    system_prompt = second_messages[0]["content"]
    assert "auth-api" in system_prompt
    assert "+15550100001" not in system_prompt
    assert "caller_" in system_prompt
    assert "SPOKEN REPLY FORMAT" in system_prompt
    assert "TOOL ARGUMENT FORMAT" in system_prompt
    assert "3,120 ms" in system_prompt
    assert "81.2%" in system_prompt


def test_voice_incident_and_sms_tools_validate_and_broadcast(client_factory):
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_incident",
                        "name": "create_or_update_incident",
                        "arguments": {
                            "title": "Auth API token failures",
                            "severity": "sev2",
                            "service_name": "auth-api",
                            "summary": "Token validation failures are elevated after a configuration change.",
                            "status": "investigating",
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
                            "to_number": "+15550100001",
                            "incident_id": "INC-001",
                            "message": "Auth API is degraded. Incident INC-001 is investigating.",
                        },
                    }
                ]
            ),
            content_script("Incident one is investigating and the S M S summary is sent."),
        ]
    )
    client, _ = client_factory(llm=llm)

    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"

            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(from_number="+15550100001"))
                call_event = dashboard.receive_json()
                assert call_event["type"] == "call.updated"
                call_id = call_event["data"]["id"]

                voice.send_json(prompt_frame("Open an incident for auth-api and text me the summary."))
                voice_frames = receive_voice_reply(voice)
                assert voice_frames == [
                    {"type": "text", "token": ACK_INCIDENT, "last": False},
                    {
                        "type": "text",
                        "token": "Incident one is investigating and the S M S summary is sent.",
                        "last": True,
                    },
                ]

                events = [dashboard.receive_json() for _ in range(9)]
                assert [event["type"] for event in events] == [
                    "transcript.chunk",
                    "transcript.chunk",
                    "tool.started",
                    "incident.updated",
                    "tool.completed",
                    "tool.started",
                    "sms.updated",
                    "tool.completed",
                    "transcript.chunk",
                ]

                caller, ack, inc_started, inc_updated, inc_completed, sms_started, sms_updated, sms_completed, final = events

                assert caller["data"]["role"] == "caller"
                assert caller["data"]["text"] == "Open an incident for auth-api and text me the summary."
                assert ack["data"]["text"] == ACK_INCIDENT
                assert ack["data"]["final"] is False
                turn_id = ack["data"]["turn_id"]

                assert inc_started["data"]["name"] == "create_or_update_incident"
                assert inc_started["data"]["arguments"]["service_name"] == "auth-api"

                incident = inc_updated["data"]
                assert incident["id"] == "INC-001"
                assert incident["title"] == "Auth API token failures"
                assert incident["severity"] == "sev2"
                assert incident["status"] == "investigating"
                assert incident["service_name"] == "auth-api"
                assert incident["summary"].startswith("Token validation failures")

                assert inc_completed["data"]["ok"] is True
                assert inc_completed["data"]["result"]["id"] == "INC-001"
                assert inc_completed["data"]["error"] is None

                assert sms_started["data"]["tool_call_id"] == "call_sms"
                assert sms_started["data"]["arguments"]["incident_id"] == "INC-001"
                sms = sms_updated["data"]
                assert sms["call_id"] == call_id
                assert sms["incident_id"] == "INC-001"
                assert sms["to_number"] == "+15550100001"
                assert sms["mode"] == "mock"
                assert sms["status"] == "mock_sent"
                assert MOCK_SMS_SID_RE.fullmatch(sms["provider_message_sid"])
                assert sms["message"] == "Auth API is degraded. Incident INC-001 is investigating."

                assert sms_completed["data"]["ok"] is True
                assert sms_completed["data"]["result"]["status"] == "mock_sent"
                assert sms_completed["data"]["error"] is None

                assert final["data"]["role"] == "agent"
                assert final["data"]["text"] == "Incident one is investigating and the S M S summary is sent."
                assert final["data"]["final"] is True
                assert final["data"]["turn_id"] == turn_id

                listed = client.get("/api/incidents").json()["incidents"]
                assert len(listed) == 1
                assert listed[0]["id"] == "INC-001"
                assert listed[0]["status"] == "investigating"

    assert len(llm.calls) == 3
    assert llm.calls[0]["tools"] is not None
    assert llm.calls[1]["tools"] is not None
    assert llm.calls[2]["tools"] is not None
    assert [call["tool_choice"] for call in llm.calls] == ["auto", "auto", "auto"]
    assert len([m for m in llm.calls[2]["messages"] if m["role"] == "tool"]) == 2


def test_voice_multi_tool_turn_speaks_final_text_once_when_stream_repeats_it(client_factory):
    final_text = "Incident opened and summary texted."
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_incident",
                        "name": "create_or_update_incident",
                        "arguments": {
                            "title": "Auth API token failures",
                            "severity": "sev2",
                            "service_name": "auth-api",
                            "summary": "Latency is 3,120 ms with 81.2% errors on v5.2.",
                            "status": "investigating",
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
                            "to_number": "+15550100001",
                            "incident_id": "INC-001",
                            "message": "INC-001 auth-api degraded: 3,120 ms, 81.2% errors, v5.2.",
                        },
                    }
                ]
            ),
            # Live Groq streams can deliver the final sentence twice.
            content_script(final_text + final_text, chunks=[final_text, final_text]),
        ]
    )
    client, _ = client_factory(llm=llm)

    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame(from_number="+15550100001"))
            voice.send_json(prompt_frame("Open an incident for auth-api and text me the summary."))

            frames = receive_voice_reply(voice)
            assert frames == [
                {"type": "text", "token": ACK_INCIDENT, "last": False},
                {"type": "text", "token": final_text, "last": True},
            ]

        incidents = client.get("/api/incidents").json()["incidents"]
        assert len(incidents) == 1
        assert incidents[0]["summary"] == "Latency is 3,120 ms with 81.2% errors on v5.2."


def test_voice_speech_is_sanitized_and_limited_to_two_sentences(client_factory):
    llm = FakeLLM(
        [
            content_script(
                "**Checkout API** is degraded! 🚨 "
                "Error rate is 6.4% & rising. "
                "Third sentence should be dropped."
            )
        ]
    )
    client, _ = client_factory(llm=llm)
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("What is wrong with checkout API?"))

            frames = receive_voice_reply(voice)
            assert frames == [
                {"type": "text", "token": "Checkout A P I is degraded!", "last": False},
                {"type": "text", "token": "Error rate is 6.4 percent and rising.", "last": True},
            ]
            for frame in frames:
                assert "*" not in frame["token"]
                assert "#" not in frame["token"]
                assert "🚨" not in frame["token"]
                assert "Third sentence" not in frame["token"]

    assert len(llm.calls) == 1


def test_voice_interrupt_cancels_stream_trims_history_and_keeps_socket(client_factory):
    started = threading.Event()
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_diag",
                        "name": "run_service_diagnostic",
                        "arguments": {"service_name": "auth-api", "check_type": "all"},
                    }
                ]
            ),
            blocking_script("Auth A P I is degraded right now.", started=started),
            content_script("The service is stable now."),
        ]
    )
    client, _ = client_factory(llm=llm)

    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"

            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame())
                assert dashboard.receive_json()["type"] == "call.updated"

                voice.send_json(prompt_frame("Check auth-api."))
                ack_frame = voice.receive_json()
                assert ack_frame == {"type": "text", "token": ACK_DIAGNOSTIC, "last": False}

                caller_event = dashboard.receive_json()
                ack_event = dashboard.receive_json()
                started_event = dashboard.receive_json()
                completed_event = dashboard.receive_json()
                assert caller_event["type"] == "transcript.chunk"
                assert caller_event["data"]["role"] == "caller"
                assert ack_event["data"]["text"] == ACK_DIAGNOSTIC
                assert started_event["type"] == "tool.started"
                assert completed_event["type"] == "tool.completed"
                assert completed_event["data"]["ok"] is True

                # The second LLM call is now streaming a content token and sleeping.
                assert started.wait(timeout=2.0), "Final LLM stream did not start"

                voice.send_json({"type": "interrupt", "utteranceUntilInterrupt": "Checking"})
                voice.send_json(prompt_frame("What is happening now?"))

                frames = receive_voice_reply(voice)
                assert frames == [
                    {"type": "text", "token": "The service is stable now.", "last": True}
                ]

                interrupted_event = dashboard.receive_json()
                second_caller = dashboard.receive_json()
                second_final = dashboard.receive_json()

                assert interrupted_event["type"] == "transcript.chunk"
                assert interrupted_event["data"]["call_id"] == caller_event["data"]["call_id"]
                assert interrupted_event["data"]["turn_id"] == ack_event["data"]["turn_id"]
                assert interrupted_event["data"]["role"] == "agent"
                assert interrupted_event["data"]["text"] == ""
                assert interrupted_event["data"]["final"] is True
                assert interrupted_event["data"]["interrupted"] is True

                assert second_caller["type"] == "transcript.chunk"
                assert second_caller["data"]["role"] == "caller"
                assert second_caller["data"]["text"] == "What is happening now?"
                assert second_caller["data"]["turn_id"] != ack_event["data"]["turn_id"]

                assert second_final["type"] == "transcript.chunk"
                assert second_final["data"]["role"] == "agent"
                assert second_final["data"]["text"] == "The service is stable now."
                assert second_final["data"]["final"] is True

                assert client.get("/api/calls").json()["calls"][0]["status"] == "in_progress"

    assert len(llm.calls) == 3
    # The blocked stream was canceled and left no spoken tool answer.
    blocked_messages = llm.calls[1]["messages"]
    assert blocked_messages  # the call happened
    after_interrupt = llm.calls[2]["messages"]
    assert [message["role"] for message in after_interrupt] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert after_interrupt[1]["content"] == "Check auth-api."
    assert after_interrupt[2]["content"] == "Checking"
    assert after_interrupt[3]["content"] == "What is happening now?"
    assert not any(message["role"] == "tool" for message in after_interrupt)
    assert all(
        "Auth A P I is degraded right now." not in str(message.get("content", ""))
        for message in after_interrupt
    )


def test_voice_three_round_tool_chain_speaks_summary_and_sends_sms(client_factory):
    final_text = "Payments worker is down and the S M S summary is sent."
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_diag",
                        "name": "run_service_diagnostic",
                        "arguments": {"service_name": "payments-worker", "check_type": "all"},
                    }
                ]
            ),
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
                            "to_number": "+15550100001",
                            "incident_id": "INC-001",
                            "message": "INC-001 payments-worker outage: 81.2% errors on v5.2.",
                        },
                    }
                ]
            ),
            content_script(final_text),
        ]
    )
    client, _ = client_factory(llm=llm)

    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"

            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(from_number="+15550100001"))
                assert dashboard.receive_json()["type"] == "call.updated"

                voice.send_json(prompt_frame(MOCK_PROMPT))
                frames = receive_voice_reply(voice)
                assert frames == [
                    {"type": "text", "token": ACK_DIAGNOSTIC, "last": False},
                    {"type": "text", "token": final_text, "last": True},
                ]

                events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "transcript.chunk"
                    and frame["data"].get("role") == "agent"
                    and frame["data"].get("final") is True,
                    limit=40,
                )

        tool_names = [event["data"]["name"] for event in events if event["type"] == "tool.started"]
        assert tool_names == [
            "run_service_diagnostic",
            "create_or_update_incident",
            "send_sms_summary",
        ]
        sms_events = [event for event in events if event["type"] == "sms.updated"]
        assert len(sms_events) == 1
        sms = sms_events[0]["data"]
        assert sms["incident_id"] == "INC-001"
        assert sms["to_number"] == "+15550100001"
        assert sms["mode"] == "mock"
        assert sms["status"] == "mock_sent"
        assert MOCK_SMS_SID_RE.fullmatch(sms["provider_message_sid"])
        assert events[-1]["type"] == "transcript.chunk"
        assert events[-1]["data"]["text"] == final_text

        incidents = client.get("/api/incidents").json()["incidents"]
        assert len(incidents) == 1
        assert incidents[0]["id"] == "INC-001"
        assert incidents[0]["severity"] == "sev1"
        assert incidents[0]["service_name"] == "payments-worker"

    assert len(llm.calls) == 4
    assert [call["tool_choice"] for call in llm.calls] == ["auto", "auto", "auto", "auto"]
    final_tool_messages = [m for m in llm.calls[3]["messages"] if m["role"] == "tool"]
    assert len(final_tool_messages) == 3


def test_voice_tool_use_failure_recovers_without_tools(client_factory):
    async def failing_script(messages, tools=None):
        request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
        response = httpx.Response(400, request=request)
        raise BadRequestError(
            "tool_use_failed",
            response=response,
            body={"error": {"code": "tool_use_failed"}},
        )
        yield  # pragma: no cover

    llm = FakeLLM(
        [
            failing_script,
            content_script("Payments worker is down right now."),
        ]
    )
    client, _ = client_factory(llm=llm)

    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Check payments-worker."))
            frames = receive_voice_reply(voice)
            assert frames == [
                {"type": "text", "token": "Payments worker is down right now.", "last": True}
            ]

    assert len(llm.calls) == 2
    assert llm.calls[0]["tool_choice"] == "auto"
    assert llm.calls[1]["tool_choice"] is None
    assert llm.calls[1]["tools"] is None
    assert any(
        message["role"] == "system" and "Tool calls are disabled" in message["content"]
        for message in llm.calls[1]["messages"]
    )


def test_voice_max_tool_rounds_exhausted_speaks_tool_result_summary(client_factory):
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_diag",
                        "name": "run_service_diagnostic",
                        "arguments": {"service_name": "payments-worker", "check_type": "all"},
                    }
                ]
            ),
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
        ]
    )
    client, _ = client_factory(llm=llm, guardrails=make_guardrails(max_tool_rounds=1))

    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Check payments-worker and open an incident."))
            frames = receive_voice_reply(voice)
            assert frames == [
                {"type": "text", "token": ACK_DIAGNOSTIC, "last": False},
                {"type": "text", "token": "I diagnosed payments worker.", "last": True},
            ]

        assert client.get("/api/incidents").json() == {"incidents": []}

    assert len(llm.calls) == 2
    assert llm.calls[1]["tool_choice"] is None
    assert llm.calls[1]["tools"] is None


def test_voice_invalid_first_frame_closes_with_1008_and_creates_no_call(client_factory):
    client, _ = client_factory()
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(prompt_frame("This is not a setup frame."))
            message = voice.receive()
            assert message["type"] == "websocket.close"
            assert message["code"] == 1008

        assert client.get("/api/calls").json() == {"calls": []}
