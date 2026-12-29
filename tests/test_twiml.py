"""TwiML rendering: single-pass attribute escaping and spoken service names."""

from __future__ import annotations

import xml.etree.ElementTree as ET

from conftest import make_settings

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
