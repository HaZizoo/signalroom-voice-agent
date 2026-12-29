from typing import Any

from conftest import FakeLLM, make_settings, prompt_frame, receive_voice_reply, setup_frame

from app.llm_client import LLMTextDelta


class UnavailableLLM(FakeLLM):
    async def stream(self, messages: list[dict[str, Any]], tools=None, **kwargs):
        self.calls.append({"messages": messages, "tools": tools, **kwargs})
        raise ConnectionError("provider unavailable")
        yield LLMTextDelta("")


def test_model_outage_reads_live_status_and_closes_relay_turn(client_factory):
    llm = UnavailableLLM(model="primary", fallback_model="backup")
    client, _ = client_factory(
        llm=llm,
        settings=make_settings(llm_model="primary", llm_fallback_model="backup"),
    )
    with client:
        response = client.post(
            "/api/chaos/trigger",
            json={"service_name": "checkout-api", "to_number": "+15550100001", "fault_type": "degraded"},
        )
        assert response.status_code == 202
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("What is the checkout-api status?"))
            frames = receive_voice_reply(voice)
    assert len(frames) == 1
    assert frames[0]["type"] == "text" and frames[0]["last"] is True
    assert "checkout A P I is degraded" in frames[0]["token"]
    assert "6.4 percent errors" in frames[0]["token"]
    assert [call["model"] for call in llm.calls[-2:]] == [None, "backup"]


def test_model_outage_rollback_confirmation_and_dtmf_are_deterministic(client_factory):
    llm = UnavailableLLM(model="primary", fallback_model="backup")
    client, _ = client_factory(
        llm=llm,
        settings=make_settings(llm_model="primary", llm_fallback_model="backup"),
    )
    with client:
        client.post(
            "/api/chaos/trigger",
            json={"service_name": "checkout-api", "to_number": "+15550100001", "fault_type": "outage"},
        ).raise_for_status()
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Please roll back checkout-api."))
            frames = receive_voice_reply(voice)
            assert frames[-1]["last"] is True
            assert "Press 1 to confirm or 2 to cancel" in frames[-1]["token"]
            voice.send_json({"type": "dtmf", "digit": "1"})
            confirmed = receive_voice_reply(voice)
            assert confirmed[-1]["last"] is True
            assert "healthy again" in confirmed[-1]["token"]
            service = client.get("/api/services").json()["services"]
            assert next(item for item in service if item["service_name"] == "checkout-api")["status"] == "healthy"
    assert [call["model"] for call in llm.calls[-2:]] == [None, "backup"]


def test_model_outage_escalates_to_human(client_factory):
    llm = UnavailableLLM(model="primary", fallback_model="backup")
    client, _ = client_factory(
        llm=llm,
        settings=make_settings(llm_model="primary", llm_fallback_model="backup"),
    )
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(prompt_frame("Please escalate me to a human engineer."))
            frames = receive_voice_reply(voice)
        assert frames[-1]["last"] is True
        assert "escalated this call to a human engineer" in frames[-1]["token"]
    assert [call["model"] for call in llm.calls[-2:]] == [None, "backup"]

