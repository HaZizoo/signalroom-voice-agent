"""Persistent caller memory tests across consecutive calls."""

from __future__ import annotations

import time

from conftest import (
    FakeLLM,
    content_script,
    prompt_frame,
    receive_voice_reply,
    recv_json_until,
    setup_frame,
    tool_call_script,
)

NUMBER = "+15550100031"


def _wait_for_completed(client, *, count: int):
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        calls = client.get("/api/calls").json()["calls"]
        completed = [call for call in calls if call["status"] == "completed"]
        if len(completed) >= count:
            return calls
        time.sleep(0.02)
    raise AssertionError(client.get("/api/calls").json())


def test_inbound_voice_call_persists_memory_and_next_call_resumes_context(tmp_path, client_factory):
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
    client, _ = client_factory(llm=llm, db_path=tmp_path / "memory.db")
    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"

            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(from_number=NUMBER))
                first_call = dashboard.receive_json()
                assert first_call["type"] == "call.updated"
                assert first_call["data"]["returning_caller"] is False
                assert first_call["data"]["prior_call_count"] == 0
                voice.send_json(prompt_frame("Open an incident for payments-worker."))
                frames = receive_voice_reply(voice)
                assert frames[-1] == {
                    "type": "text",
                    "token": "Payments worker is down and incident one is open.",
                    "last": True,
                }

            completed_frames = recv_json_until(
                dashboard,
                lambda frame: frame.get("type") == "call.updated"
                and frame["data"].get("status") == "completed",
                limit=40,
            )
            assert completed_frames[-1]["data"]["id"] == first_call["data"]["id"]

            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(from_number=NUMBER))
                second_event = dashboard.receive_json()
                while not (
                    second_event.get("type") == "call.updated"
                    and second_event["data"]["id"] != first_call["data"]["id"]
                ):
                    second_event = dashboard.receive_json()
                second_call = second_event["data"]
                assert second_call["returning_caller"] is True
                assert second_call["prior_call_count"] == 1
                voice.send_json(prompt_frame("Is the incident still open?"))
                frames = receive_voice_reply(voice)
                assert frames == [
                    {"type": "text", "token": "Welcome back.", "last": False},
                    {"type": "text", "token": "Incident one is still open.", "last": True},
                ]

    assert len(llm.calls) == 3
    first_prompt = llm.calls[0]["messages"][0]["content"]
    assert "CALLER MEMORY" in first_prompt
    assert "First-time caller" in first_prompt

    second_prompt = llm.calls[2]["messages"][0]["content"]
    assert "CALLER MEMORY" in second_prompt
    assert "Returning caller: yes. Prior calls: 1." in second_prompt
    assert (
        "Last call summary: Handled INC-001 on payments-worker: Payments worker outage (open)."
        in second_prompt
    )
    assert "INC-001 | payments-worker | sev1 | open | Payments worker outage" in second_prompt
    assert "Welcome back. Incident INC-001 on payments-worker is still open." in second_prompt


def test_mock_outbound_calls_use_persistent_caller_memory(tmp_path, client_factory):
    llm = FakeLLM(default_content="All systems are clear.")
    client, _ = client_factory(llm=llm, db_path=tmp_path / "outbound-memory.db")
    with client:
        first = client.post("/api/calls/outbound", json={"to_number": NUMBER})
        assert first.status_code == 202
        assert first.json()["call"]["returning_caller"] is False
        assert first.json()["call"]["prior_call_count"] == 0
        _wait_for_completed(client, count=1)

        second = client.post("/api/calls/outbound", json={"to_number": NUMBER})
        assert second.status_code == 202
        second_call = second.json()["call"]
        assert second_call["returning_caller"] is True
        assert second_call["prior_call_count"] == 1
        calls = _wait_for_completed(client, count=2)
        assert any(call["returning_caller"] for call in calls)

    assert len(llm.calls) == 2
    first_prompt = llm.calls[0]["messages"][0]["content"]
    assert "CALLER MEMORY" in first_prompt
    assert "First-time caller" in first_prompt

    second_prompt = llm.calls[1]["messages"][0]["content"]
    assert "Returning caller: yes. Prior calls: 1." in second_prompt
    assert "Last call summary: Caller asked: Diagnose payments-worker" in second_prompt
