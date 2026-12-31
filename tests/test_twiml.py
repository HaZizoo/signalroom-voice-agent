"""TwiML rendering: single-pass attribute escaping and spoken service names."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest
from conftest import make_settings
from pydantic import ValidationError

from app.services_registry import SERVICE_SEEDS, SPOKEN_SERVICE_NAMES, spoken_service_name
from app.twilio_client import build_twiml


def _relay_attrs(settings) -> dict[str, str]:
    document = build_twiml("test.example.com", settings)
    root = ET.fromstring(document)
    relay = root.find("./Connect/ConversationRelay")
    assert relay is not None
    return dict(relay.attrib)


def test_build_twiml_escapes_ampersands_and_apostrophes_exactly_once():
    settings = make_settings(
        twilio_tts_voice="Voice&Co's",
        twilio_speech_hints="payments-worker,SEV-1 & 'ops'",
    )
    document = build_twiml("test.example.com", settings)

    # Raw ampersands and apostrophes are encoded once, never double-escaped.
    assert "&amp;amp;" not in document
    assert "Voice&amp;Co&#x27;s" in document
    assert "SEV-1 &amp; &#x27;ops&#x27;" in document

    attrs = _relay_attrs(settings)
    assert attrs["voice"] == "Voice&Co's"
    assert attrs["hints"] == "payments-worker,SEV-1 & 'ops'"


def test_build_twiml_round_trips_special_characters_in_every_attribute():
    settings = make_settings(
        twilio_speech_model='flux&"beta"',
        twilio_tts_provider="Eleven<Labs>",
    )
    attrs = _relay_attrs(settings)
    assert attrs["speechModel"] == 'flux&"beta"'
    assert attrs["ttsProvider"] == "Eleven<Labs>"
    assert attrs["url"] == "wss://test.example.com/ws/voice"


def test_build_twiml_emits_deepgram_flux_turn_taking_attributes_by_default():
    attrs = _relay_attrs(make_settings())
    assert attrs["transcriptionProvider"] == "Deepgram"
    assert attrs["speechModel"] == "flux"
    assert attrs["eotThreshold"] == "0.8"
    assert attrs["speechTimeout"] == "3000"
    assert attrs["ignoreBackchannel"] == "true"
    assert attrs["echoPromptFiltering"] == "true"


def test_build_twiml_omits_flux_only_attributes_for_other_stt_configurations():
    other_model = _relay_attrs(
        make_settings(twilio_transcription_provider="Deepgram", twilio_speech_model="nova-3")
    )
    assert other_model["speechModel"] == "nova-3"
    assert "eotThreshold" not in other_model
    assert "speechTimeout" not in other_model
    assert "ignoreBackchannel" not in other_model

    other_provider = _relay_attrs(
        make_settings(twilio_transcription_provider="Google", twilio_speech_model="flux")
    )
    assert other_provider["transcriptionProvider"] == "Google"
    assert "eotThreshold" not in other_provider
    assert "speechTimeout" not in other_provider
    assert "ignoreBackchannel" not in other_provider


def test_build_twiml_echo_prompt_filtering_toggle():
    disabled = _relay_attrs(make_settings(conversation_relay_echo_filtering=False))
    assert "echoPromptFiltering" not in disabled

    enabled = _relay_attrs(make_settings(conversation_relay_echo_filtering=True))
    assert enabled["echoPromptFiltering"] == "true"


@pytest.mark.parametrize("voice", ["UgBBYS2sOqTuMpoF3BR0-v4", "UgBBYS2sOqTuMpoF3BR0-v4_turbo"])
def test_build_twiml_preserves_elevenlabs_v4_voice_suffix_and_escapes_once(voice):
    settings = make_settings(twilio_tts_voice=voice)
    document = build_twiml("test.example.com", settings)
    assert "&amp;amp;" not in document
    assert _relay_attrs(settings)["voice"] == voice


def test_build_twiml_eot_threshold_bounds_are_validated():
    for value in ("0.5", "0.9"):
        attrs = _relay_attrs(make_settings(twilio_eot_threshold=value))
        assert attrs["eotThreshold"] == value
    for value in ("0.49", "0.91", "not-a-number"):
        with pytest.raises(ValidationError):
            make_settings(twilio_eot_threshold=value)


def test_spoken_service_names_cover_every_seed_and_spell_out_acronyms():
    assert set(SPOKEN_SERVICE_NAMES) == set(SERVICE_SEEDS)
    assert SPOKEN_SERVICE_NAMES["auth-gateway"] == "auth gateway"
    assert SPOKEN_SERVICE_NAMES["payments-worker"] == "payments worker"
    assert SPOKEN_SERVICE_NAMES["checkout-api"] == "checkout A P I"
    assert SPOKEN_SERVICE_NAMES["cdn-edge"] == "C D N edge"
    assert spoken_service_name("auth-gateway", capitalize=True) == "Auth gateway"
    for name, spoken in SPOKEN_SERVICE_NAMES.items():
        assert "-" not in spoken, name
        assert spoken == spoken_service_name(name)
