"""Multilingual ConversationRelay: TwiML, session language switching, and spoken Unicode."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

from conftest import (
    FakeLLM,
    content_script,
    make_settings,
    receive_voice_reply,
    recv_json_until,
    setup_frame,
    tool_call_script,
)

from app.llm_client import LLMTextDelta
from app.models import ACK_INCIDENT
from app.spoken import sanitize_spoken, split_spoken_sentences
from app.twilio_client import build_twiml, configured_session_languages

ALLOWED_OUTBOUND_KEYS = {
    "text": {"type", "token", "last"},
    "language": {"type", "ttsLanguage"},
    "end": {"type"},
}


def _prompt(text: str, lang: str | None = "de-DE", *, last: bool = True) -> dict[str, Any]:
    frame: dict[str, Any] = {"type": "prompt", "voicePrompt": text, "last": last}
    if lang is not None:
        frame["lang"] = lang
    return frame


def _assert_valid_frames(frames: list[dict[str, Any]]) -> None:
    for frame in frames:
        frame_type = frame.get("type")
        assert frame_type in ALLOWED_OUTBOUND_KEYS, frame
        assert set(frame) == ALLOWED_OUTBOUND_KEYS[frame_type], frame


def test_build_twiml_multilingual_enabled_and_disabled():
    enabled = make_settings(conversation_relay_multilingual=True)
    root = ET.fromstring(build_twiml("test.example.com", enabled))
    relay = root.find("./Connect/ConversationRelay")
    assert relay is not None
    assert relay.attrib["transcriptionLanguage"] == "multi"
    assert relay.attrib["ttsLanguage"] == "multi"
    assert relay.attrib["transcriptionProvider"] == "Deepgram"
    assert relay.attrib["ttsProvider"] == "ElevenLabs"
    languages = relay.findall("./Language")
    assert [item.attrib["code"] for item in languages] == ["en-US", "de-DE", "es-ES", "fr-FR"]
    for item in languages:
        assert item.attrib["ttsProvider"] == "ElevenLabs"
        assert item.attrib["voice"] == enabled.twilio_tts_voice
        assert item.attrib["transcriptionProvider"] == "Deepgram"
        assert item.attrib["speechModel"] == enabled.twilio_speech_model

    disabled = make_settings(conversation_relay_multilingual=False)
    disabled_root = ET.fromstring(build_twiml("test.example.com", disabled))
    disabled_relay = disabled_root.find("./Connect/ConversationRelay")
    assert disabled_relay is not None
    assert "transcriptionLanguage" not in disabled_relay.attrib
    assert "ttsLanguage" not in disabled_relay.attrib
    assert disabled_relay.findall("./Language") == []
    assert disabled_relay.attrib["transcriptionProvider"] == "Deepgram"
    assert disabled_relay.attrib["ttsProvider"] == "ElevenLabs"
    assert configured_session_languages(disabled) == ["en-US"]


def test_build_twiml_multilingual_escapes_nested_language_attributes_once():
    settings = make_settings(
        conversation_relay_language_hints="en-US,de-DE",
        twilio_tts_voice="Voice&Co's",
        twilio_speech_model="flux&\"beta\"",
    )
    document = build_twiml("test.example.com", settings)
    assert "&amp;amp;" not in document
    assert "Voice&amp;Co&#x27;s" in document
    root = ET.fromstring(document)
    relay = root.find("./Connect/ConversationRelay")
    assert relay is not None
    languages = relay.findall("./Language")
    assert [item.attrib["code"] for item in languages] == ["en-US", "de-DE"]
    for item in languages:
        assert item.attrib["voice"] == "Voice&Co's"
        assert item.attrib["speechModel"] == 'flux&"beta"'


def test_build_twiml_multilingual_falls_back_for_unsupported_provider_pair():
    settings = make_settings(
        conversation_relay_multilingual=True,
        twilio_transcription_provider="OtherSTT",
    )
    root = ET.fromstring(build_twiml("test.example.com", settings))
    relay = root.find("./Connect/ConversationRelay")
    assert relay is not None
    assert "transcriptionLanguage" not in relay.attrib
    assert "ttsLanguage" not in relay.attrib
    assert relay.findall("./Language") == []
    assert configured_session_languages(settings) == ["en-US"]


def test_german_prompt_switches_language_broadcasts_and_valid_frames(client_factory):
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
                            "summary": "Error rate is 81.2% on version 5.2.",
                            "status": "investigating",
                        },
                    }
                ]
            ),
            content_script("Die Lage wird überwacht."),
        ]
    )
    client, _ = client_factory(llm=llm)
    call_sid = "CAmulti0001"
    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"
            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(call_sid=call_sid, from_number="+15550100001"))
                setup_event = dashboard.receive_json()
                assert setup_event["type"] == "call.updated"
                assert setup_event["data"]["language"] == "en-US"

                voice.send_json(_prompt("Öffne einen Vorfall für payments-worker."))
                frames = receive_voice_reply(voice)
                _assert_valid_frames(frames)
                assert frames[0] == {"type": "language", "ttsLanguage": "de-DE"}
                assert frames[1] == {"type": "text", "token": ACK_INCIDENT, "last": False}
                assert frames[-1] == {
                    "type": "text",
                    "token": "Die Lage wird überwacht.",
                    "last": True,
                }

                events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "incident.updated",
                    limit=30,
                )
                language_events = [
                    event for event in events if event.get("type") == "call.language_changed"
                ]
                assert language_events == [
                    {
                        "type": "call.language_changed",
                        "data": {
                            "call_sid": call_sid,
                            "language": "de-DE",
                            "previous_language": "en-US",
                        },
                    }
                ]
                incident = events[-1]["data"]
                assert incident["title"] == "Payments worker outage"
                assert incident["summary"] == "Error rate is 81.2% on version 5.2."
                tool_event = next(
                    event for event in events if event.get("type") == "tool.started"
                )
                assert tool_event["data"]["arguments"] == {
                    "title": "Payments worker outage",
                    "severity": "sev1",
                    "service_name": "payments-worker",
                    "summary": "Error rate is 81.2% on version 5.2.",
                    "status": "investigating",
                }

                with client.websocket_connect("/ws/dashboard") as new_dashboard:
                    snapshot = new_dashboard.receive_json()
                    assert snapshot["type"] == "snapshot"
                    call = next(
                        item
                        for item in snapshot["data"]["calls"]
                        if item["provider_call_sid"] == call_sid
                    )
                    assert call["language"] == "de-DE"

    assert len(llm.calls) == 2
    system_prompt = llm.calls[0]["messages"][0]["content"]
    assert "Active caller language: German (de-DE)." in system_prompt
    assert "Reply to the caller naturally in German" in system_prompt
    assert "incident titles and summaries, and GitHub issues in English" in system_prompt
    assert "Always keep tool parameters" in system_prompt
    second_messages = llm.calls[1]["messages"]
    assistant_tool_call = next(
        call
        for message in second_messages
        for call in (message.get("tool_calls") or [])
    )
    assert "Payments worker outage" in assistant_tool_call["function"]["arguments"]
    assert "Error rate is 81.2%" in assistant_tool_call["function"]["arguments"]


def test_language_frame_only_sent_when_language_changes(client_factory):
    llm = FakeLLM(
        [
            content_script("Hallo, ich bin da."),
            content_script("Noch immer auf Deutsch."),
        ]
    )
    client, _ = client_factory(llm=llm)
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(_prompt("Hallo.", lang="de-DE"))
            first_frames = receive_voice_reply(voice)
            _assert_valid_frames(first_frames)
            assert first_frames[0] == {"type": "language", "ttsLanguage": "de-DE"}

            voice.send_json(_prompt("Noch eine Frage.", lang="de-DE"))
            second_frames = receive_voice_reply(voice)
            _assert_valid_frames(second_frames)
            assert all(frame["type"] != "language" for frame in second_frames)
            assert second_frames == [
                {"type": "text", "token": "Noch immer auf Deutsch.", "last": True}
            ]


def test_prompt_without_language_defaults_to_en_us(client_factory):
    llm = FakeLLM([content_script("All good.")])
    client, _ = client_factory(llm=llm)
    with client:
        with client.websocket_connect("/ws/dashboard") as dashboard:
            assert dashboard.receive_json()["type"] == "snapshot"
            with client.websocket_connect("/ws/voice") as voice:
                voice.send_json(setup_frame(call_sid="CAmulti0002"))
                dashboard.receive_json()  # call.updated
                voice.send_json(_prompt("Status?", lang=None))
                frames = receive_voice_reply(voice)
                assert frames == [{"type": "text", "token": "All good.", "last": True}]
                events = recv_json_until(
                    dashboard,
                    lambda frame: frame.get("type") == "transcript.chunk"
                    and frame["data"]["role"] == "caller",
                )
                assert all(event["type"] != "call.language_changed" for event in events)

    system_prompt = llm.calls[0]["messages"][0]["content"]
    assert "Active caller language: English (en-US)." in system_prompt


class UnavailableLLM(FakeLLM):
    async def stream(self, messages: list[dict[str, Any]], tools=None, **kwargs):
        self.calls.append({"messages": messages, "tools": tools, **kwargs})
        raise ConnectionError("provider unavailable")
        yield LLMTextDelta("")


def test_deterministic_fallback_is_safe_in_switched_language(client_factory):
    llm = UnavailableLLM(model="primary", fallback_model="backup")
    client, _ = client_factory(
        llm=llm,
        settings=make_settings(llm_model="primary", llm_fallback_model="backup"),
    )
    with client:
        with client.websocket_connect("/ws/voice") as voice:
            voice.send_json(setup_frame())
            voice.send_json(_prompt("Wie ist der Status?", lang="de-DE"))
            frames = receive_voice_reply(voice)
    _assert_valid_frames(frames)
    assert frames[0] == {"type": "language", "ttsLanguage": "de-DE"}
    assert frames[-1]["type"] == "text" and frames[-1]["last"] is True
    assert frames[-1]["token"]


def test_spoken_sanitizer_preserves_non_ascii_latin_characters():
    text = (
        "Größe und Prüfung: Übermaß für Straße; acción, café, Perú, información, año, déjà vu."
    )
    cleaned = sanitize_spoken(text)
    for fragment in (
        "Größe",
        "Prüfung",
        "Übermaß",
        "Straße",
        "acción",
        "café",
        "Perú",
        "información",
        "año",
        "déjà",
    ):
        assert fragment in cleaned
    sentences = split_spoken_sentences("Die Prüfung läuft. España está bien.")
    assert sentences == ["Die Prüfung läuft.", "España está bien."]
