"""LLM timeout fallback, max call duration, and outbound rate-limit tests."""

from __future__ import annotations

from conftest import (
    FailingGateway,
    FakeLLM,
    content_script,
    make_guardrails,
    make_real_settings,
    prompt_frame,
    receive_voice_reply,
    setup_frame,
    slow_script,
    tool_call_script,
)

from app.models import (
    ACK_DIAGNOSTIC,
    FALLBACK_TIMEOUT_MESSAGE,
    MAX_DURATION_MESSAGE,
)


def test_llm_timeout_sends_fallback_and_keeps_call_open(client_factory):
    llm = FakeLLM(
        [
            slow_script(1.0, "This answer arrived too late."),
            content_script("The service is clear now."),
        ]
    )
    client, _ = client_factory(
        llm=llm,
        guardrails=make_guardrails(llm_timeout_seconds=0.05, max_call_seconds=5.0),
    )
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Check everything."))
            timeout_frame = voice.receive_json()
            assert timeout_frame == {
                "type": "text",
                "token": FALLBACK_TIMEOUT_MESSAGE,
                "last": True,
            }

            # The same socket and call still work for the next prompt.
            voice.send_json(prompt_frame("Say that again."))
            frames = receive_voice_reply(voice)
            assert frames == [
                {"type": "text", "token": "The service is clear now.", "last": True}
            ]

            calls = client.get("/api/calls").json()["calls"]
            assert calls[0]["status"] == "in_progress"

    assert len(llm.calls) == 2
    second_messages = llm.calls[1]["messages"]
    assert second_messages[1] == {"role": "user", "content": "Check everything."}
    assert second_messages[2] == {
        "role": "assistant",
        "content": FALLBACK_TIMEOUT_MESSAGE,
    }
    assert second_messages[3] == {"role": "user", "content": "Say that again."}


def test_llm_timeout_after_tool_ack_speaks_deterministic_summary(client_factory):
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
            slow_script(1.0, "Payments worker is down."),
        ]
    )
    client, _ = client_factory(
        llm=llm,
        guardrails=make_guardrails(llm_timeout_seconds=0.05, max_call_seconds=5.0),
    )
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Check payments-worker."))

            frames = receive_voice_reply(voice)
            assert frames == [
                {"type": "text", "token": ACK_DIAGNOSTIC, "last": False},
                {"type": "text", "token": "I diagnosed payments worker.", "last": True},
            ]

            calls = client.get("/api/calls").json()["calls"]
            assert calls[0]["status"] == "in_progress"


def test_max_call_duration_sends_closing_frame_end_and_close_1000(client_factory):
    client, _ = client_factory(
        llm=FakeLLM(default_content="Never reached."),
        guardrails=make_guardrails(max_call_seconds=0.15, llm_timeout_seconds=2.0),
    )
    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            snapshot = dashboard.receive_json()
            assert snapshot["type"] == "snapshot"

            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame())
                call_event = dashboard.receive_json()
                assert call_event["type"] == "call.updated"
                assert call_event["data"]["status"] == "in_progress"
                call_id = call_event["data"]["id"]

                closing_speech = voice.receive_json()
                assert closing_speech == {
                    "type": "text",
                    "token": MAX_DURATION_MESSAGE,
                    "last": True,
                }
                end_frame = voice.receive_json()
                assert end_frame == {"type": "end"}

                closed = voice.receive()
                assert closed["type"] == "websocket.close"
                assert closed["code"] == 1000

                closing_event = dashboard.receive_json()
                completed_event = dashboard.receive_json()

                assert closing_event["type"] == "transcript.chunk"
                assert closing_event["data"]["call_id"] == call_id
                assert closing_event["data"]["role"] == "agent"
                assert closing_event["data"]["text"] == MAX_DURATION_MESSAGE
                assert closing_event["data"]["final"] is True
                assert closing_event["data"]["interrupted"] is False

                assert completed_event["type"] == "call.updated"
                assert completed_event["data"]["id"] == call_id
                assert completed_event["data"]["status"] == "completed"
                assert completed_event["data"]["end_reason"] == "max_duration"
                assert completed_event["data"]["ended_at"] is not None

        calls = client.get("/api/calls").json()["calls"]
        assert len(calls) == 1
        assert calls[0]["status"] == "completed"
        assert calls[0]["end_reason"] == "max_duration"


def test_outbound_rate_limit_returns_429_and_counts_only_valid_attempts(client_factory):
    llm = FakeLLM(default_content="The service is within normal limits.")
    client, _ = client_factory(
        llm=llm,
        guardrails=make_guardrails(outbound_rate_limit=3, outbound_rate_window_seconds=600.0),
    )
    with client:
        # Validation failures do not consume the rate limit.
        assert client.post("/api/calls/outbound", json={"to_number": "5550100"}).status_code == 422
        assert (
            client.post(
                "/api/calls/outbound",
                json={"to_number": "+15550100003", "unexpected": True},
            ).status_code
            == 422
        )

        for _ in range(3):
            response = client.post("/api/calls/outbound", json={"to_number": "+15550100003"})
            assert response.status_code == 202
            assert response.json()["call"]["status"] == "queued"

        blocked = client.post("/api/calls/outbound", json={"to_number": "+15550100003"})
        assert blocked.status_code == 429
        assert blocked.json()["detail"]["code"] == "outbound_rate_limited"
        retry_after = int(blocked.headers["Retry-After"])
        assert 1 <= retry_after <= 600

        # The limit is per number, and a blocked request creates no call record.
        other = client.post("/api/calls/outbound", json={"to_number": "+15550999999"})
        assert other.status_code == 202

        calls = client.get("/api/calls").json()["calls"]
        assert len(calls) == 4
        assert len([call for call in calls if call["to_number"] == "+15550100003"]) == 3


def test_real_provider_failures_return_502_and_count_toward_rate_limit(client_factory):
    gateway = FailingGateway()
    client, _ = client_factory(
        settings=make_real_settings(),
        gateway=gateway,
        llm=FakeLLM(),
        guardrails=make_guardrails(outbound_rate_limit=2, outbound_rate_window_seconds=600.0),
    )
    with client:
        for _ in range(2):
            failed = client.post("/api/calls/outbound", json={"to_number": "+15550100004"})
            assert failed.status_code == 502
            assert failed.json()["detail"] == {
                "code": "twilio_error",
                "message": "The call provider rejected the request.",
            }

        blocked = client.post("/api/calls/outbound", json={"to_number": "+15550100004"})
        assert blocked.status_code == 429
        assert blocked.json()["detail"]["code"] == "outbound_rate_limited"
        assert int(blocked.headers["Retry-After"]) >= 1

        assert gateway.call_attempts == 2
        assert client.get("/api/calls").json() == {"calls": []}
