"""Outbound anti-fraud guards: demo token, phone prefixes, global RPM, and daily cap."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app
from app.twilio_client import MockTwilioGateway
from conftest import FakeLLM, make_guardrails, make_settings


def _services(client: TestClient) -> dict[str, dict[str, object]]:
    payload = client.get("/api/services").json()["services"]
    return {service["service_name"]: service for service in payload}


def test_demo_token_protects_outbound_call_and_chaos_trigger(client_factory):
    client, _ = client_factory(settings=make_settings(demo_access_token="s3cret-token"))
    with client:
        missing = client.post("/api/calls/outbound", json={"to_number": "+15550100001"})
        assert missing.status_code == 401
        assert missing.json()["detail"]["code"] == "demo_token_required"
        assert missing.headers["www-authenticate"] == "Bearer"

        wrong = client.post(
            "/api/calls/outbound",
            json={"to_number": "+15550100001"},
            headers={"X-Demo-Token": "not-the-token"},
        )
        assert wrong.status_code == 401

        chaos_missing = client.post(
            "/api/chaos/trigger",
            json={"service_name": "payments-worker", "to_number": "+15550100001"},
        )
        assert chaos_missing.status_code == 401
        assert _services(client)["payments-worker"]["status"] == "healthy"

        header_ok = client.post(
            "/api/calls/outbound",
            json={"to_number": "+15550100001"},
            headers={"X-Demo-Token": "s3cret-token"},
        )
        assert header_ok.status_code == 202

        bearer_ok = client.post(
            "/api/chaos/trigger",
            json={"service_name": "payments-worker", "to_number": "+15550100002"},
            headers={"Authorization": "Bearer s3cret-token"},
        )
        assert bearer_ok.status_code == 202
        assert _services(client)["payments-worker"]["status"] == "outage"

        assert len(client.get("/api/calls").json()["calls"]) == 2


def test_allowed_phone_prefixes_blocks_other_destinations(client_factory):
    client, _ = client_factory(settings=make_settings(allowed_phone_prefixes="+1,+49"))
    with client:
        blocked = client.post("/api/calls/outbound", json={"to_number": "+33612345678"})
        assert blocked.status_code == 403
        assert blocked.json()["detail"]["code"] == "phone_prefix_not_allowed"

        blocked_chaos = client.post(
            "/api/chaos/trigger",
            json={"service_name": "payments-worker", "to_number": "+447700900123"},
        )
        assert blocked_chaos.status_code == 403
        assert _services(client)["payments-worker"]["status"] == "healthy"

        allowed_us = client.post("/api/calls/outbound", json={"to_number": "+15550100001"})
        assert allowed_us.status_code == 202

        allowed_de = client.post(
            "/api/chaos/trigger",
            json={"service_name": "checkout-api", "to_number": "+493012345678"},
        )
        assert allowed_de.status_code == 202
        assert _services(client)["checkout-api"]["status"] == "outage"

        assert len(client.get("/api/calls").json()["calls"]) == 2


def test_global_rpm_limits_calls_and_chaos_across_numbers(client_factory):
    client, _ = client_factory(
        guardrails=make_guardrails(
            outbound_global_rpm=2, outbound_rate_limit=10, outbound_daily_cap=50
        )
    )
    with client:
        assert (
            client.post("/api/calls/outbound", json={"to_number": "+15550100001"}).status_code
            == 202
        )
        assert (
            client.post(
                "/api/chaos/trigger",
                json={"service_name": "payments-worker", "to_number": "+15550100002"},
            ).status_code
            == 202
        )

        blocked_call = client.post(
            "/api/calls/outbound", json={"to_number": "+15550100003"}
        )
        assert blocked_call.status_code == 429
        assert blocked_call.json()["detail"]["code"] == "outbound_global_rate_limited"
        assert 1 <= int(blocked_call.headers["Retry-After"]) <= 60

        blocked_chaos = client.post(
            "/api/chaos/trigger",
            json={"service_name": "checkout-api", "to_number": "+15550100004"},
        )
        assert blocked_chaos.status_code == 429
        assert blocked_chaos.json()["detail"]["code"] == "outbound_global_rate_limited"

        services = _services(client)
        assert services["payments-worker"]["status"] == "outage"
        # A rate-limited Chaos Switch request must not change service state.
        assert services["checkout-api"]["status"] == "healthy"
        assert len(client.get("/api/calls").json()["calls"]) == 2


def test_daily_cap_limits_calls_and_chaos(client_factory):
    client, _ = client_factory(
        guardrails=make_guardrails(
            outbound_daily_cap=2, outbound_global_rpm=10, outbound_rate_limit=10
        )
    )
    with client:
        assert (
            client.post("/api/calls/outbound", json={"to_number": "+15550100001"}).status_code
            == 202
        )
        assert (
            client.post(
                "/api/chaos/trigger",
                json={"service_name": "payments-worker", "to_number": "+15550100002"},
            ).status_code
            == 202
        )

        blocked_call = client.post(
            "/api/calls/outbound", json={"to_number": "+15550100003"}
        )
        assert blocked_call.status_code == 429
        assert blocked_call.json()["detail"]["code"] == "outbound_daily_cap_reached"
        assert blocked_call.headers["Retry-After"] == "3600"

        blocked_chaos = client.post(
            "/api/chaos/trigger",
            json={"service_name": "checkout-api", "to_number": "+15550100004"},
        )
        assert blocked_chaos.status_code == 429
        assert blocked_chaos.json()["detail"]["code"] == "outbound_daily_cap_reached"
        assert _services(client)["checkout-api"]["status"] == "healthy"

        calls = client.get("/api/calls").json()["calls"]
        assert len(calls) == 2
        assert all(call["direction"] == "outbound" for call in calls)


def test_outbound_caps_load_from_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("OUTBOUND_GLOBAL_RPM", "4")
    monkeypatch.setenv("OUTBOUND_DAILY_CAP", "2")
    settings = make_settings()
    assert settings.outbound_global_rpm == 4
    assert settings.outbound_daily_cap == 2

    guardrails = settings.build_guardrails()
    assert guardrails.outbound_global_rpm == 4
    assert guardrails.outbound_daily_cap == 2

    app = create_app(
        settings,
        db_path=tmp_path / "caps.db",
        llm=FakeLLM(default_content="All systems are within normal limits."),
        twilio=MockTwilioGateway(),
    )
    with TestClient(app) as client:
        for number in ("+15550100001", "+15550100002"):
            response = client.post("/api/calls/outbound", json={"to_number": number})
            assert response.status_code == 202
        blocked = client.post("/api/calls/outbound", json={"to_number": "+15550100003"})
        assert blocked.status_code == 429
        assert blocked.json()["detail"]["code"] == "outbound_daily_cap_reached"
