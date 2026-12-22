"""Week 4 reliability tests: 429 resilience, fallback model, TTFT, deterministic summaries."""

from __future__ import annotations

import logging
import time

import httpx
import pytest
from openai import BadRequestError, RateLimitError

from app.models import ACK_DIAGNOSTIC, ACK_INCIDENT
from app.voice_agent import OpenAILLMClient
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


def _rate_limited(message: str, *, retry_after_header: str | None = None):
    async def script(messages, tools=None):
        request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
        headers = {"retry-after": retry_after_header} if retry_after_header is not None else None
        response = httpx.Response(429, headers=headers, request=request)
        raise RateLimitError(
            message,
            response=response,
            body={"error": {"message": message}},
        )
        yield  # pragma: no cover

    return script


def _incident_args(service_name: str = "payments-worker", **overrides):
    values = {
        "title": "Payments worker outage",
        "severity": "sev1",
        "service_name": service_name,
        "summary": "Error rate is 81.2% on v5.2.0.",
        "status": "open",
    }
    values.update(overrides)
    return values


def test_fallback_model_429_retries_same_round_immediately(client_factory):
    rate_limit_message = (
        "Rate limit reached for model openai/gpt-oss-120b. "
        "TPM Limit 8000, Used 5657, Requested 2766. Please try again in 3.1725s."
    )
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
            _rate_limited(rate_limit_message),
            content_script("Payments worker is in outage right now."),
        ],
        model="openai/gpt-oss-120b",
    )
    client, _ = client_factory(
        llm=llm,
        settings=make_settings(
            llm_model="openai/gpt-oss-120b",
            llm_fallback_model="openai/gpt-oss-20b",
        ),
        guardrails=make_guardrails(max_tool_rounds=1),
    )
    started = time.monotonic()
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Check payments-worker."))
            frames = receive_voice_reply(voice)
    elapsed = time.monotonic() - started

    assert frames == [
        {"type": "text", "token": ACK_DIAGNOSTIC, "last": False},
        {"type": "text", "token": "Payments worker is in outage right now.", "last": True},
    ]
    assert elapsed < 2.0
    assert len(llm.calls) == 3
    assert llm.calls[0]["tools"] is not None
    assert llm.calls[0]["max_tokens"] == 256
    assert llm.calls[0]["model"] is None
    assert llm.calls[1]["tools"] is None
    assert llm.calls[1]["tool_choice"] is None
    assert llm.calls[1]["max_tokens"] == 120
    assert llm.calls[1]["model"] is None
    assert llm.calls[2]["tools"] is None
    assert llm.calls[2]["tool_choice"] is None
    assert llm.calls[2]["max_tokens"] == 120
    assert llm.calls[2]["model"] == "openai/gpt-oss-20b"

    fallback_messages = llm.calls[2]["messages"]
    assert [message["role"] for message in fallback_messages] == ["system", "user"]
    assert fallback_messages[1]["content"] == "Check payments-worker."
    assert "Tool calls are disabled" in fallback_messages[0]["content"]
    assert "Completed tool results" in fallback_messages[0]["content"]
    assert "run_service_diagnostic" in fallback_messages[0]["content"]
    assert not any(message["role"] == "tool" for message in fallback_messages)


def test_429_without_fallback_skips_long_wait_and_speaks_opened_summary_with_ttft(
    client_factory, caplog
):
    rate_limited_once = _rate_limited(
        "TPM Limit 8000, Used 5657, Requested 2766. Please try again in 3.1725s."
    )
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_inc",
                        "name": "create_or_update_incident",
                        "arguments": _incident_args(),
                    }
                ]
            ),
            rate_limited_once,
        ]
    )
    client, _ = client_factory(llm=llm, guardrails=make_guardrails(max_tool_rounds=1))
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="app.voice_agent"):
        with client:
            with client.websocket_connect("/ws/dashboard") as dashboard:
                assert dashboard.receive_json()["type"] == "snapshot"
                with client.websocket_connect("/ws/voice") as voice:
                    voice.send_json(setup_frame(from_number="+15550100011"))
                    assert dashboard.receive_json()["type"] == "call.updated"
                    voice.send_json(prompt_frame("Open an incident for payments-worker."))
                    frames = receive_voice_reply(voice)
                    events = recv_json_until(
                        dashboard,
                        lambda frame: frame.get("type") == "transcript.chunk"
                        and frame["data"].get("role") == "agent"
                        and frame["data"].get("final") is True,
                        limit=30,
                    )
    elapsed = time.monotonic() - started

    assert frames == [
        {"type": "text", "token": ACK_INCIDENT, "last": False},
        {"type": "text", "token": "I opened incident one.", "last": True},
    ]
    assert elapsed < 2.0
    assert len(llm.calls) == 2
    agent_events = [
        frame["data"]
        for frame in events
        if frame["type"] == "transcript.chunk" and frame["data"].get("role") == "agent"
    ]
    assert agent_events[0]["text"] == ACK_INCIDENT
    assert agent_events[0]["llm_ttft_ms"] is None
    final_event = agent_events[-1]
    assert final_event["text"] == "I opened incident one."
    assert isinstance(final_event["llm_ttft_ms"], int)
    assert final_event["llm_ttft_ms"] >= 0
    assert "RateLimitError" in caplog.text
    assert "http_status=429" in caplog.text


def test_deterministic_summary_distinguishes_opened_and_updated_incidents(client_factory):
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_open_1",
                        "name": "create_or_update_incident",
                        "arguments": _incident_args("payments-worker"),
                    }
                ]
            ),
            _rate_limited("Please try again in 3.0s."),
            tool_call_script(
                [
                    {
                        "id": "call_update_1",
                        "name": "create_or_update_incident",
                        "arguments": _incident_args(
                            "payments-worker",
                            status="investigating",
                            summary="Rollback is under review.",
                        ),
                    }
                ]
            ),
            _rate_limited("Please try again in 3.0s."),
            tool_call_script(
                [
                    {
                        "id": "call_open_2",
                        "name": "create_or_update_incident",
                        "arguments": _incident_args(
                            "checkout-api",
                            title="Checkout errors rising",
                            severity="sev2",
                        ),
                    }
                ]
            ),
            _rate_limited("Please try again in 3.0s."),
        ]
    )
    client, _ = client_factory(llm=llm, guardrails=make_guardrails(max_tool_rounds=1))
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Open an incident for payments-worker."))
            first = receive_voice_reply(voice)
            voice.send_json(prompt_frame("Update the payments-worker incident."))
            second = receive_voice_reply(voice)
            voice.send_json(prompt_frame("Open an incident for checkout-api."))
            third = receive_voice_reply(voice)

    assert first[-1] == {"type": "text", "token": "I opened incident one.", "last": True}
    assert second[-1] == {"type": "text", "token": "I updated incident one.", "last": True}
    assert third[-1] == {"type": "text", "token": "I opened incident two.", "last": True}
    assert len(llm.calls) == 6


def test_short_429_retry_after_waits_once_and_retries_same_model(client_factory):
    llm = FakeLLM(
        [
            _rate_limited("Please try again in 200ms.", retry_after_header="0.2"),
            content_script("Payments worker is healthy right now."),
        ]
    )
    client, _ = client_factory(llm=llm)
    started = time.monotonic()
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Check payments-worker."))
            frames = receive_voice_reply(voice)
    elapsed = time.monotonic() - started

    assert frames == [
        {"type": "text", "token": "Payments worker is healthy right now.", "last": True}
    ]
    assert elapsed >= 0.15
    assert elapsed < 2.0
    assert len(llm.calls) == 2
    assert [call["model"] for call in llm.calls] == [None, None]


def test_fallback_model_429_with_short_retry_after_waits_once_then_retries(client_factory):
    llm = FakeLLM(
        [
            _rate_limited("Please try again in 200ms.", retry_after_header="0.2"),
            _rate_limited("Please try again in 200ms.", retry_after_header="0.2"),
            content_script("Payments worker is healthy right now."),
        ],
        model="openai/gpt-oss-120b",
    )
    client, _ = client_factory(
        llm=llm,
        settings=make_settings(
            llm_model="openai/gpt-oss-120b",
            llm_fallback_model="openai/gpt-oss-20b",
        ),
    )
    started = time.monotonic()
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Check payments-worker."))
            frames = receive_voice_reply(voice)
    elapsed = time.monotonic() - started

    assert frames == [
        {"type": "text", "token": "Payments worker is healthy right now.", "last": True}
    ]
    assert elapsed >= 0.15
    assert elapsed < 2.0
    assert len(llm.calls) == 3
    assert [call["model"] for call in llm.calls] == [
        None,
        "openai/gpt-oss-20b",
        "openai/gpt-oss-20b",
    ]


def test_tool_use_failure_before_any_tool_keeps_history_and_caller_memory(client_factory):
    async def rejected(messages, tools=None):
        request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
        response = httpx.Response(400, request=request)
        raise BadRequestError(
            "tool_use_failed: blocked tool call",
            response=response,
            body={"error": {"code": "tool_use_failed", "message": "blocked tool call"}},
        )
        yield  # pragma: no cover

    llm = FakeLLM(
        [
            content_script("First answer."),
            rejected,
            content_script("Recovered answer."),
        ]
    )
    client, _ = client_factory(llm=llm)
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Hello."))
            assert receive_voice_reply(voice)[-1] == {
                "type": "text",
                "token": "First answer.",
                "last": True,
            }
            voice.send_json(prompt_frame("Check payments-worker."))
            frames = receive_voice_reply(voice)

    assert frames == [
        {"type": "text", "token": "Recovered answer.", "last": True}
    ]
    assert len(llm.calls) == 3
    retry_messages = llm.calls[2]["messages"]
    assert llm.calls[2]["tools"] is None
    assert llm.calls[2]["tool_choice"] is None
    assert [message["role"] for message in retry_messages] == [
        "system",
        "user",
        "assistant",
        "user",
        "system",
    ]
    retry_system_prompt = retry_messages[0]["content"]
    assert retry_system_prompt.startswith("You are SignalRoom")
    assert "SPOKEN REPLY FORMAT" in retry_system_prompt
    assert "TOOL RULES" in retry_system_prompt
    assert "CALLER MEMORY" in retry_system_prompt
    assert retry_messages[1]["content"] == "Hello."
    assert retry_messages[2]["content"] == "First answer."
    assert retry_messages[3]["content"] == "Check payments-worker."
    assert "Tool calls are disabled" in retry_messages[4]["content"]


@pytest.mark.asyncio
async def test_openai_client_uses_zero_sdk_retries_and_normalizes_fallback():
    settings = make_settings(
        llm_model="openai/gpt-oss-120b",
        llm_fallback_model="openai/gpt-oss-20b",
    )
    guardrails = make_guardrails()
    client = OpenAILLMClient(settings, guardrails)
    try:
        assert client.model == "openai/gpt-oss-120b"
        assert client.fallback_model == "openai/gpt-oss-20b"
        assert client._client.max_retries == 0
    finally:
        await client.aclose()

    same_model = OpenAILLMClient(
        make_settings(
            llm_model="openai/gpt-oss-120b",
            llm_fallback_model="openai/gpt-oss-120b",
        ),
        guardrails,
    )
    try:
        assert same_model.fallback_model == ""
    finally:
        await same_model.aclose()
