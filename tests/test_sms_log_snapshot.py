"""Dashboard snapshot hydration for the recent SMS log."""

from __future__ import annotations

import pytest

from app.models import SmsUpdatedData


@pytest.mark.asyncio
async def test_dashboard_snapshot_includes_recent_sms_log(client_factory):
    client, app = client_factory()
    state = app.state.app_state

    with client:
        inbound = client.post(
            "/sms/inbound", data={"From": "+15550100001", "Body": "STATUS"}
        )
        assert inbound.status_code == 200
        assert "You have no open incidents." in inbound.text

    first_sent = SmsUpdatedData(
        call_id="call-1",
        incident_id="INC-001",
        to_number="+15550100002",
        message="Incident INC-001 opened for payments-worker.",
        mode="mock",
        provider_message_sid="SM-first",
        status="mock_sent",
    )
    second_sent = SmsUpdatedData(
        call_id="call-1",
        incident_id="INC-001",
        to_number="+15550100002",
        message="Incident INC-001 resolved.",
        mode="mock",
        provider_message_sid="SM-second",
        status="mock_sent",
    )
    await state.broadcast("sms.updated", first_sent)
    await state.broadcast("sms.updated", second_sent)

    with client.websocket_connect("/ws/dashboard") as dashboard:
        snapshot = dashboard.receive_json()

    assert snapshot["type"] == "snapshot"
    log = snapshot["data"]["sms_log"]
    # Newest first, with both directions of SMS represented.
    assert [entry["kind"] for entry in log] == ["sent", "sent", "received"]
    assert [entry["sms"]["provider_message_sid"] for entry in log[:2]] == [
        "SM-second",
        "SM-first",
    ]
    assert log[0]["sms"]["message"] == "Incident INC-001 resolved."
    assert all(isinstance(entry["id"], str) and entry["id"] for entry in log)
    assert len({entry["id"] for entry in log}) == 3

    received = log[2]["sms"]
    assert received["from_number"] == "+15550100001"
    assert received["body"] == "STATUS"
    assert received["command"] == "status"
    assert received["reply"] == "You have no open incidents."
    assert received["received_at"]


@pytest.mark.asyncio
async def test_dashboard_reconnect_snapshot_still_contains_sms_log(client_factory):
    client, app = client_factory()
    state = app.state.app_state

    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            first = dashboard.receive_json()
            assert first["data"]["sms_log"] == []
            assert (
                client.post(
                    "/sms/inbound",
                    data={"From": "+15550100095", "Body": "RESOLVE"},
                ).status_code
                == 200
            )
            event = dashboard.receive_json()
            assert event["type"] == "sms.received"
            assert event["data"]["command"] == "resolve"

        await state.broadcast(
            "sms.updated",
            SmsUpdatedData(
                call_id="call-2",
                incident_id="INC-002",
                to_number="+15550100095",
                message="Incident INC-002 resolved.",
                mode="mock",
                provider_message_sid="SM-reconnect",
                status="mock_sent",
            ),
        )

        with client.websocket_connect("/ws/dashboard") as reconnected:
            snapshot = reconnected.receive_json()

    log = snapshot["data"]["sms_log"]
    assert [entry["kind"] for entry in log] == ["sent", "received"]
    assert log[0]["sms"]["incident_id"] == "INC-002"
    assert log[1]["sms"]["command"] == "resolve"
