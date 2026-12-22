"""Week 2 tests: live fault registry, Chaos Switch, DTMF, silence, SMS, latency."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time

import httpx
import pytest
from openai import BadRequestError, RateLimitError

from app.config import GuardrailSettings
from app.db import GitHubIssuesClient
from app.models import (
    ACK_DIAGNOSTIC,
    ACK_MIXED,
    FALLBACK_TOOL_MESSAGE,
    SILENCE_CHECK_IN,
    SILENCE_HANGUP_MESSAGE,
)
from app.state import AppState
from app.tools import ToolRuntime, dispatch_tool
from app.twilio_client import MockTwilioGateway
from app.voice_agent import LLMToolCallDelta
from conftest import (
    FakeLLM,
    content_script,
    make_guardrails,
    prompt_frame,
    receive_voice_reply,
    recv_json_until,
    setup_frame,
    tool_call_script,
)

ISSUE_URL_TEMPLATE = "https://github.com/acme/signalroom/issues/{number}"


def _wait_for_completed_calls(client, *, count: int = 1):
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        calls = client.get("/api/calls").json()["calls"]
        completed = [call for call in calls if call["status"] == "completed"]
        if len(completed) >= count:
            return calls
        time.sleep(0.02)
    raise AssertionError(client.get("/api/calls").json())


def _github_handler(requests: list[httpx.Request]):
    counter = {"issue": 12}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST" and request.url.path.endswith("/issues"):
            number = counter["issue"]
            counter["issue"] += 1
            return httpx.Response(
                201,
                json={
                    "number": number,
                    "html_url": ISSUE_URL_TEMPLATE.format(number=number),
                },
            )
        if request.method == "POST" and "/comments" in request.url.path:
            return httpx.Response(201, json={"id": 1})
        match = re.fullmatch(r".*/issues/(\d+)", request.url.path)
        if request.method == "PATCH" and match is not None:
            number = int(match.group(1))
            return httpx.Response(
                200,
                json={
                    "number": number,
                    "state": "closed",
                    "html_url": ISSUE_URL_TEMPLATE.format(number=number),
                },
            )
        return httpx.Response(404, json={"message": "Not Found"})

    return handler


def _incident_call_args(service_name: str = "payments-worker", title: str = "Payments worker outage"):
    return {
        "title": title,
        "severity": "sev1",
        "service_name": service_name,
        "summary": "Error rate is 81.2% on v5.2.0.",
        "status": "open",
    }


def test_services_are_healthy_by_default_and_chaos_trigger_faults_and_calls(client_factory):
    llm = FakeLLM(["Alert acknowledged."])
    client, _ = client_factory(llm=llm)
    with client:
        services = client.get("/api/services").json()["services"]
        by_name = {service["service_name"]: service for service in services}
        assert {"payments-worker", "checkout-api", "auth-gateway"} <= set(by_name)
        assert all(service["status"] == "healthy" for service in services)
        assert by_name["payments-worker"]["version"] == "v5.1.9"

        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"
            response = client.post(
                "/api/chaos/trigger",
                json={
                    "service_name": "payments-worker",
                    "to_number": "+15550100051",
                    "fault_type": "outage",
                },
            )
            assert response.status_code == 202
            body = response.json()
            assert body["service"]["status"] == "outage"
            assert body["service"]["version"] == "v5.2.0"
            assert body["service"]["latency_ms"] == 3120
            assert body["service"]["fault_type"] == "outage"
            assert body["call"]["status"] == "queued"
            assert body["call"]["direction"] == "outbound"

            frames = recv_json_until(
                dashboard,
                lambda frame: frame.get("type") == "call.updated"
                and frame["data"].get("status") == "completed",
                limit=30,
            )

        assert frames[0]["type"] == "service.updated"
        assert frames[0]["data"]["service_name"] == "payments-worker"
        assert frames[0]["data"]["status"] == "outage"
        caller_chunks = [
            frame
            for frame in frames
            if frame["type"] == "transcript.chunk" and frame["data"]["role"] == "caller"
        ]
        assert caller_chunks
        assert "payments-worker" in caller_chunks[0]["data"]["text"]
        assert "outage" in caller_chunks[0]["data"]["text"]

        state = client.get("/api/services").json()["services"]
        by_name = {service["service_name"]: service for service in state}
        assert by_name["payments-worker"]["status"] == "outage"

        missing = client.post(
            "/api/chaos/trigger",
            json={"service_name": "billing-api", "to_number": "+15550100052"},
        )
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "service_not_found"

    assert len(llm.calls) == 1
    system_prompt = llm.calls[0]["messages"][0]["content"]
    assert "payments-worker | outage | v5.2.0 | 3120 ms | 81.2% errors" in system_prompt


@pytest.mark.asyncio
async def test_rollback_requires_confirmation_then_restores_service_and_closes_github(tmp_path):
    requests: list[httpx.Request] = []
    github = GitHubIssuesClient(
        token="tok",
        repo="acme/signalroom",
        transport=httpx.MockTransport(_github_handler(requests)),
    )
    state = AppState(tmp_path / "rollback.db", GuardrailSettings(), github=github)
    runtime = ToolRuntime(
        state=state,
        gateway=MockTwilioGateway(),
        call_id="call_rollback",
        caller_number="+15550100011",
    )

    faulted = await state.trigger_service_fault("payments-worker", "outage")
    assert faulted is not None
    assert faulted.status == "outage"
    assert faulted.version == "v5.2.0"

    created = await dispatch_tool("create_or_update_incident", _incident_call_args(), runtime)
    assert created.ok and created.result is not None
    assert created.result["id"] == "INC-001"
    assert created.result["github_issue_number"] == 12

    diagnostic = await dispatch_tool(
        "run_service_diagnostic",
        {"service_name": "payments-worker", "check_type": "all"},
        runtime,
    )
    assert diagnostic.ok and diagnostic.result is not None
    assert diagnostic.result["status"] == "outage"
    assert diagnostic.result["latency_ms"] == 3120
    assert diagnostic.result["error_rate"] == 0.812
    assert diagnostic.result["recent_deploy"]["version"] == "v5.2.0"
    assert diagnostic.result["recent_deploy"]["status"] == "failed"

    pending = await dispatch_tool(
        "rollback_service",
        {"service_name": "payments-worker", "confirmed": False},
        runtime,
    )
    assert pending.ok and pending.result is not None
    assert pending.result["confirmation_required"] is True
    assert pending.result["rolled_back"] is False
    assert state.get_pending_rollback("call_rollback") == "payments-worker"
    still_faulted = await state.get_service("payments-worker")
    assert still_faulted is not None and still_faulted.status == "outage"

    done = await dispatch_tool(
        "rollback_service",
        {"service_name": "payments-worker", "confirmed": True},
        runtime,
    )
    assert done.ok and done.result is not None
    assert done.result["rolled_back"] is True
    assert done.result["status"] == "healthy"
    assert done.result["version"] == "v5.1.9"
    assert done.result["previous_status"] == "outage"
    assert done.result["previous_version"] == "v5.2.0"
    assert done.result["incident_id"] == "INC-001"
    assert done.result["github_issue_url"] == ISSUE_URL_TEMPLATE.format(number=12)
    assert state.get_pending_rollback("call_rollback") is None

    restored = await state.get_service("payments-worker")
    assert restored is not None
    assert restored.status == "healthy"
    assert restored.version == "v5.1.9"
    assert restored.fault_type is None

    diagnostic_after = await dispatch_tool(
        "run_service_diagnostic",
        {"service_name": "payments-worker", "check_type": "all"},
        runtime,
    )
    assert diagnostic_after.ok and diagnostic_after.result is not None
    assert diagnostic_after.result["status"] == "healthy"
    assert diagnostic_after.result["latency_ms"] == 128
    assert diagnostic_after.result["recent_deploy"]["version"] == "v5.1.9"
    assert diagnostic_after.result["recent_deploy"]["status"] == "succeeded"

    incident = await state.get_incident("INC-001")
    assert incident is not None and incident.status == "resolved"

    assert any(
        request.method == "POST"
        and request.url.path == "/repos/acme/signalroom/issues/12/comments"
        for request in requests
    )
    close_requests = [
        request
        for request in requests
        if request.method == "PATCH" and request.url.path == "/repos/acme/signalroom/issues/12"
    ]
    assert close_requests
    assert json.loads(close_requests[0].content) == {"state": "closed"}


def test_dtmf_1_approves_pending_rollback(client_factory):
    llm = FakeLLM(
        [
            "Alert acknowledged.",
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
        ]
    )
    client, _ = client_factory(llm=llm)
    with client:
        response = client.post(
            "/api/chaos/trigger",
            json={"service_name": "payments-worker", "to_number": "+15550100072"},
        )
        assert response.status_code == 202
        _wait_for_completed_calls(client, count=1)

        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"
            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(from_number="+15550100071"))
                assert dashboard.receive_json()["type"] == "call.updated"
                voice.send_json(prompt_frame("Roll back payments-worker."))
                frames = receive_voice_reply(voice)
                assert frames == [
                    {"type": "text", "token": ACK_MIXED, "last": False},
                    {
                        "type": "text",
                        "token": "Payments worker is in outage.",
                        "last": True,
                    },
                ]

                recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "transcript.chunk"
                    and frame["data"].get("role") == "agent"
                    and frame["data"].get("final") is True,
                    limit=30,
                )

                voice.send_json({"type": "dtmf", "digit": "1"})
                confirm_frame = voice.receive_json()
                assert confirm_frame == {
                    "type": "text",
                    "token": "Rollback confirmed. Payments worker is healthy again.",
                    "last": True,
                }

                dtmf_events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "transcript.chunk"
                    and frame["data"].get("role") == "agent"
                    and "Rollback confirmed" in frame["data"].get("text", ""),
                    limit=30,
                )

        tool_started = next(
            event for event in dtmf_events if event["type"] == "tool.started"
        )
        assert tool_started["data"]["name"] == "rollback_service"
        assert tool_started["data"]["arguments"] == {
            "service_name": "payments-worker",
            "confirmed": True,
        }
        tool_completed = next(
            event for event in dtmf_events if event["type"] == "tool.completed"
        )
        assert tool_completed["data"]["ok"] is True
        assert tool_completed["data"]["result"]["rolled_back"] is True
        assert isinstance(tool_completed["data"]["duration_ms"], int)
        assert any(event["type"] == "service.updated" for event in dtmf_events)

        services = client.get("/api/services").json()["services"]
        by_name = {service["service_name"]: service for service in services}
        assert by_name["payments-worker"]["status"] == "healthy"
        assert by_name["payments-worker"]["version"] == "v5.1.9"


def test_dtmf_2_cancels_pending_rollback(client_factory):
    llm = FakeLLM(
        [
            "Alert acknowledged.",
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
        ]
    )
    client, _ = client_factory(llm=llm)
    with client:
        response = client.post(
            "/api/chaos/trigger",
            json={"service_name": "payments-worker", "to_number": "+15550100074"},
        )
        assert response.status_code == 202
        _wait_for_completed_calls(client, count=1)

        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame(from_number="+15550100073"))
            voice.send_json(prompt_frame("Roll back payments-worker."))
            frames = receive_voice_reply(voice)
            assert frames[-1]["token"] == "Payments worker is in outage."

            voice.send_json({"type": "dtmf", "digit": "2"})
            cancel_frame = voice.receive_json()
            assert cancel_frame == {
                "type": "text",
                "token": "Rollback cancelled. The service is not changed.",
                "last": True,
            }

            # The pending confirmation is cleared, so digit 1 does nothing now.
            voice.send_json({"type": "dtmf", "digit": "1"})
            time.sleep(0.1)
            services = client.get("/api/services").json()["services"]
            by_name = {service["service_name"]: service for service in services}
            assert by_name["payments-worker"]["status"] == "outage"
            assert by_name["payments-worker"]["version"] == "v5.2.0"


def test_silence_check_in_fires_when_no_prompt_arrives(client_factory):
    client, _ = client_factory(
        llm=FakeLLM(),
        guardrails=make_guardrails(
            silence_prompt_seconds=0.08,
            silence_hangup_seconds=5.0,
            max_call_seconds=10.0,
        ),
    )
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            frame = voice.receive_json()
            assert frame == {"type": "text", "token": SILENCE_CHECK_IN, "last": True}


def test_silence_hangup_ends_the_call(client_factory):
    client, _ = client_factory(
        llm=FakeLLM(),
        guardrails=make_guardrails(
            silence_prompt_seconds=0.06,
            silence_hangup_seconds=0.2,
            max_call_seconds=10.0,
        ),
    )
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            check_in = voice.receive_json()
            assert check_in == {"type": "text", "token": SILENCE_CHECK_IN, "last": True}
            closing = voice.receive_json()
            assert closing == {
                "type": "text",
                "token": SILENCE_HANGUP_MESSAGE,
                "last": True,
            }
            end_frame = voice.receive_json()
            assert end_frame == {"type": "end"}
            closed = voice.receive()
            assert closed["type"] == "websocket.close"
            assert closed["code"] == 1000

        calls = client.get("/api/calls").json()["calls"]
        assert calls[0]["status"] == "completed"
        assert calls[0]["end_reason"] == "silence_timeout"


def test_two_way_sms_status_and_resolve_close_incident_github_and_service(client_factory):
    requests: list[httpx.Request] = []
    github = GitHubIssuesClient(
        token="tok",
        repo="acme/signalroom",
        transport=httpx.MockTransport(_github_handler(requests)),
    )
    number = "+15550100061"
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_inc_1",
                        "name": "create_or_update_incident",
                        "arguments": _incident_call_args("payments-worker"),
                    }
                ]
            ),
            content_script("Incident one is open for payments worker."),
            "Alert acknowledged.",
            tool_call_script(
                [
                    {
                        "id": "call_inc_2",
                        "name": "create_or_update_incident",
                        "arguments": _incident_call_args(
                            "checkout-api", title="Checkout API errors rising"
                        ),
                    }
                ]
            ),
            content_script("Incident two is open for checkout A P I."),
        ]
    )
    client, _ = client_factory(llm=llm, github=github)
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame(from_number=number))
            voice.send_json(prompt_frame("Open an incident for payments-worker."))
            receive_voice_reply(voice)

        incidents = client.get("/api/incidents").json()["incidents"]
        assert len(incidents) == 1
        assert incidents[0]["id"] == "INC-001"
        assert incidents[0]["github_issue_number"] == 12

        # Fault the service through the chaos endpoint; its mock alert call uses script 3.
        response = client.post(
            "/api/chaos/trigger",
            json={"service_name": "payments-worker", "to_number": "+15550100062"},
        )
        assert response.status_code == 202
        _wait_for_completed_calls(client, count=1)

        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"

            status_reply = client.post(
                "/sms/inbound",
                data={"From": number, "Body": "status"},
            )
            assert status_reply.status_code == 200
            assert status_reply.headers["content-type"].startswith("application/xml")
            assert "<Response><Message>" in status_reply.text
            assert "INC-001 on payments-worker is open." in status_reply.text

            dash_status = recv_json_until(
                dashboard,
                lambda frame: frame.get("type") == "sms.received",
                limit=10,
            )
            assert dash_status[-1]["data"]["command"] == "status"
            assert dash_status[-1]["data"]["incident_id"] == "INC-001"

            not_found = client.post(
                "/sms/inbound",
                json={"From": number, "Body": "RESOLVE INC-999"},
            )
            assert not_found.status_code == 200
            assert "INC-999 was not found." in not_found.text

            recv_json_until(
                dashboard,
                lambda frame: frame.get("type") == "sms.received"
                and "INC-999" in frame["data"]["reply"],
                limit=10,
            )

            resolved_reply = client.post(
                "/sms/inbound",
                json={"From": number, "Body": "resolve inc-001"},
            )
            assert resolved_reply.status_code == 200
            assert "<Response><Message>" in resolved_reply.text
            assert "INC-001 on payments-worker is resolved." in resolved_reply.text
            assert "The service is healthy again." in resolved_reply.text

            dash_resolved = recv_json_until(
                dashboard,
                lambda frame: frame.get("type") == "sms.received"
                and frame["data"]["command"] == "resolve",
                limit=20,
            )

        event_types = [frame["type"] for frame in dash_resolved]
        assert "service.updated" in event_types
        assert "incident.updated" in event_types
        incident_event = next(
            frame for frame in dash_resolved if frame["type"] == "incident.updated"
        )
        assert incident_event["data"]["id"] == "INC-001"
        assert incident_event["data"]["status"] == "resolved"
        sms_event = dash_resolved[-1]
        assert sms_event["type"] == "sms.received"
        assert sms_event["data"]["incident_id"] == "INC-001"
        assert "is resolved" in sms_event["data"]["reply"]

        incident = client.get("/api/incidents").json()["incidents"][0]
        assert incident["status"] == "resolved"
        services = client.get("/api/services").json()["services"]
        by_name = {service["service_name"]: service for service in services}
        assert by_name["payments-worker"]["status"] == "healthy"
        assert by_name["payments-worker"]["version"] == "v5.1.9"

        close_requests = [
            request
            for request in requests
            if request.method == "PATCH"
            and request.url.path == "/repos/acme/signalroom/issues/12"
        ]
        assert close_requests
        assert json.loads(close_requests[0].content) == {"state": "closed"}

        # Open a second incident, then resolve the caller's latest open incident with bare RESOLVE.
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame(from_number=number))
            voice.send_json(prompt_frame("Open an incident for checkout-api."))
            receive_voice_reply(voice)

        incidents = client.get("/api/incidents").json()["incidents"]
        open_ids = [item["id"] for item in incidents if item["status"] != "resolved"]
        assert open_ids == ["INC-002"]

        latest_reply = client.post(
            "/sms/inbound",
            data={"From": number, "Body": "RESOLVE"},
        )
        assert latest_reply.status_code == 200
        assert "INC-002 on checkout-api is resolved." in latest_reply.text
        incidents = client.get("/api/incidents").json()["incidents"]
        assert all(item["status"] == "resolved" for item in incidents)


def test_assistant_ttft_and_tool_duration_are_emitted(client_factory):
    async def delayed_diagnostic(messages, tools=None):
        await asyncio.sleep(0.1)
        raw = json.dumps({"service_name": "auth-gateway", "check_type": "health"})
        yield LLMToolCallDelta(
            index=0,
            id="call_diag",
            name="run_service_diagnostic",
            arguments_delta=raw,
        )

    llm = FakeLLM(
        [
            content_script("Payments worker is healthy right now.", delay=0.03),
            delayed_diagnostic,
            content_script("Auth gateway is healthy."),
        ]
    )
    client, _ = client_factory(llm=llm)
    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"
            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame())
                assert dashboard.receive_json()["type"] == "call.updated"

                voice.send_json(prompt_frame("Check payments-worker."))
                receive_voice_reply(voice)
                first_events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "transcript.chunk"
                    and frame["data"].get("role") == "agent"
                    and frame["data"].get("final") is True,
                    limit=20,
                )
                first_agent = [
                    frame["data"]
                    for frame in first_events
                    if frame["type"] == "transcript.chunk"
                    and frame["data"].get("role") == "agent"
                ]
                assert first_agent
                assert isinstance(first_agent[-1]["llm_ttft_ms"], int)
                assert first_agent[-1]["llm_ttft_ms"] >= 20

                voice.send_json(prompt_frame("Check auth-gateway."))
                receive_voice_reply(voice)
                second_events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "transcript.chunk"
                    and frame["data"].get("role") == "agent"
                    and frame["data"].get("final") is True,
                    limit=30,
                )
                completed = next(
                    frame for frame in second_events if frame["type"] == "tool.completed"
                )
                assert completed["data"]["name"] == "run_service_diagnostic"
                assert isinstance(completed["data"]["duration_ms"], int)
                assert completed["data"]["duration_ms"] >= 0
                tool_agents = [
                    frame["data"]
                    for frame in second_events
                    if frame["type"] == "transcript.chunk"
                    and frame["data"].get("role") == "agent"
                ]
                assert tool_agents
                assert tool_agents[0]["text"] == ACK_DIAGNOSTIC
                assert tool_agents[0]["llm_ttft_ms"] is None
                assert isinstance(tool_agents[-1]["llm_ttft_ms"], int)
                assert tool_agents[-1]["llm_ttft_ms"] >= 0
                # TTFT is measured fresh for the summary call, not from turn start.
                assert tool_agents[-1]["llm_ttft_ms"] < 80


def test_tool_error_uses_specific_fallback_line(client_factory):
    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_rb",
                        "name": "rollback_service",
                        "arguments": {"service_name": "billing-api", "confirmed": False},
                    }
                ]
            ),
            content_script(""),
        ]
    )
    client, _ = client_factory(llm=llm)
    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"
            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame())
                assert dashboard.receive_json()["type"] == "call.updated"
                voice.send_json(prompt_frame("Roll back billing-api."))
                frames = receive_voice_reply(voice)
                assert frames == [
                    {"type": "text", "token": ACK_MIXED, "last": False},
                    {"type": "text", "token": FALLBACK_TOOL_MESSAGE, "last": True},
                ]
                events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "transcript.chunk"
                    and frame["data"].get("role") == "agent"
                    and frame["data"].get("final") is True,
                    limit=30,
                )

    agent_events = [
        frame["data"]
        for frame in events
        if frame["type"] == "transcript.chunk" and frame["data"].get("role") == "agent"
    ]
    assert [event["text"] for event in agent_events] == [ACK_MIXED, FALLBACK_TOOL_MESSAGE]
    assert all(event["llm_ttft_ms"] is None for event in agent_events)


def test_post_tool_summary_400_then_429_returns_deterministic_summary(client_factory, caplog):
    async def rejected_summary(messages, tools=None):
        request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
        response = httpx.Response(400, request=request)
        raise BadRequestError(
            "tool_use_failed: blocked tool call",
            response=response,
            body={"error": {"code": "tool_use_failed", "message": "blocked tool call"}},
        )
        yield  # pragma: no cover

    async def rate_limited_retry(messages, tools=None):
        request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
        response = httpx.Response(429, request=request)
        raise RateLimitError(
            "Rate limit reached for model test-model",
            response=response,
            body={"error": {"message": "Rate limit reached for model test-model"}},
        )
        yield  # pragma: no cover

    number = "+15550100081"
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
                        "id": "call_inc",
                        "name": "create_or_update_incident",
                        "arguments": _incident_call_args("payments-worker"),
                    }
                ]
            ),
            tool_call_script(
                [
                    {
                        "id": "call_sms",
                        "name": "send_sms_summary",
                        "arguments": {
                            "to_number": number,
                            "incident_id": "INC-001",
                            "message": "INC-001 payments-worker outage.",
                        },
                    }
                ]
            ),
            rejected_summary,
            rate_limited_retry,
        ]
    )
    client, _ = client_factory(llm=llm)
    with caplog.at_level(logging.WARNING, logger="app.voice_agent"):
        with client:
            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(from_number=number))
                voice.send_json(
                    prompt_frame(
                        "Diagnose payments-worker, open an incident, and text me the summary."
                    )
                )
                frames = receive_voice_reply(voice)

    assert frames == [
        {"type": "text", "token": ACK_DIAGNOSTIC, "last": False},
        {
            "type": "text",
            "token": "I diagnosed payments worker, updated incident one, and sent the S M S summary.",
            "last": True,
        },
    ]
    assert len(llm.calls) == 5
    assert llm.calls[3]["tool_choice"] == "auto"
    assert llm.calls[3]["tools"] is not None
    assert llm.calls[4]["tool_choice"] is None
    assert llm.calls[4]["tools"] is None
    assert any(
        message["role"] == "system" and "Tool calls are disabled" in message["content"]
        for message in llm.calls[4]["messages"]
    )
    assert "BadRequestError" in caplog.text
    assert "http_status=400" in caplog.text
    assert "tool_use_failed" in caplog.text
    assert "RateLimitError" in caplog.text
    assert "http_status=429" in caplog.text
    assert "Rate limit reached" in caplog.text


def test_tool_free_post_tool_summary_429_returns_deterministic_summary(client_factory):
    async def rate_limited(messages, tools=None):
        request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
        response = httpx.Response(429, request=request)
        raise RateLimitError(
            "Rate limit reached for model test-model",
            response=response,
            body={"error": {"message": "Rate limit reached for model test-model"}},
        )
        yield  # pragma: no cover

    llm = FakeLLM(
        [
            tool_call_script(
                [
                    {
                        "id": "call_diag",
                        "name": "run_service_diagnostic",
                        "arguments": {"service_name": "auth-gateway", "check_type": "health"},
                    }
                ]
            ),
            rate_limited,
        ]
    )
    client, _ = client_factory(llm=llm, guardrails=make_guardrails(max_tool_rounds=1))
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Check auth-gateway."))
            frames = receive_voice_reply(voice)

    assert frames == [
        {"type": "text", "token": ACK_DIAGNOSTIC, "last": False},
        {"type": "text", "token": "I diagnosed auth gateway.", "last": True},
    ]
    assert len(llm.calls) == 2
    assert llm.calls[1]["tools"] is None
    assert llm.calls[1]["tool_choice"] is None
