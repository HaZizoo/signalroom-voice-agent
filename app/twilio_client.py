"""Twilio boundary: TwiML, ConversationRelay codec, REST and mock gateways, relay sinks."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import secrets
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from pydantic import ValidationError
from twilio.rest import Client

from app.config import (
    DEFAULT_EOT_THRESHOLD,
    DEFAULT_IGNORE_BACKCHANNEL,
    DEFAULT_INTERRUPT_SENSITIVITY,
    DEFAULT_SPEECH_HINTS,
    DEFAULT_SPEECH_MODEL,
    DEFAULT_SPEECH_TIMEOUT,
    DEFAULT_TRANSCRIPTION_PROVIDER,
    DEFAULT_TTS_PROVIDER,
    DEFAULT_TTS_VOICE,
    GuardrailSettings,
    Settings,
)
from app.models import (
    WELCOME_GREETING,
    RelayDtmf,
    RelayEndFrame,
    RelayIgnored,
    RelayInterrupt,
    RelayPrompt,
    RelaySetup,
    RelayTextFrame,
)

logger = logging.getLogger(__name__)


class TwilioGatewayError(Exception):
    """Safe, provider-independent error raised by a Twilio gateway."""


@dataclass(frozen=True)
class ProviderCall:
    sid: str


@dataclass(frozen=True)
class ProviderMessage:
    sid: str


@runtime_checkable
class TwilioGateway(Protocol):
    mode: str

    async def place_call(self, to_number: str) -> ProviderCall: ...

    async def send_sms(self, to_number: str, body: str) -> ProviderMessage: ...


def _mock_sid(prefix: str) -> str:
    return f"MOCK-{prefix}-{secrets.token_hex(6).upper()}"


class MockTwilioGateway:
    """Local stand-in for Twilio. It makes no network requests."""

    mode = "mock"

    async def place_call(self, to_number: str) -> ProviderCall:
        sid = _mock_sid("CA")
        logger.info("MOCK outbound call to %s (sid=%s)", to_number, sid)
        return ProviderCall(sid=sid)

    async def send_sms(self, to_number: str, body: str) -> ProviderMessage:
        sid = _mock_sid("SM")
        logger.info("MOCK SMS to %s (sid=%s): %s", to_number, sid, body)
        return ProviderMessage(sid=sid)


class RestTwilioGateway:
    """Real Twilio REST gateway. SDK calls run in a worker thread."""

    mode = "twilio"

    def __init__(
        self,
        *,
        account_sid: str,
        auth_token: str,
        from_number: str,
        public_domain: str,
        call_time_limit_seconds: int = 240,
    ) -> None:
        self._client = Client(account_sid, auth_token)
        self._from_number = from_number
        self._public_domain = public_domain
        self._call_time_limit_seconds = max(1, int(call_time_limit_seconds))

    async def place_call(self, to_number: str) -> ProviderCall:
        twiml_url = f"https://{self._public_domain}/twiml"
        try:
            call = await asyncio.to_thread(
                self._client.calls.create,
                to=to_number,
                from_=self._from_number,
                url=twiml_url,
                method="POST",
                time_limit=self._call_time_limit_seconds,
            )
        except Exception as exc:  # TwilioRestException, transport, and timeout errors
            logger.warning("Twilio outbound call failed: %s", type(exc).__name__)
            raise TwilioGatewayError("The call provider rejected the request.") from exc
        return ProviderCall(sid=str(call.sid))

    async def send_sms(self, to_number: str, body: str) -> ProviderMessage:
        try:
            message = await asyncio.to_thread(
                self._client.messages.create,
                to=to_number,
                from_=self._from_number,
                body=body,
            )
        except Exception as exc:
            logger.warning("Twilio SMS failed: %s", type(exc).__name__)
            raise TwilioGatewayError("The SMS provider rejected the request.") from exc
        return ProviderMessage(sid=str(message.sid))


def make_gateway(settings: Settings, guardrails: GuardrailSettings) -> TwilioGateway:
    if settings.twilio_mock_mode:
        return MockTwilioGateway()
    return RestTwilioGateway(
        account_sid=settings.twilio_account_sid,
        auth_token=settings.twilio_auth_token.get_secret_value(),
        from_number=settings.twilio_phone_number,
        public_domain=settings.public_domain,
        call_time_limit_seconds=int(round(guardrails.max_call_seconds)),
    )


def voice_ws_url(public_domain: str) -> str:
    """Exact WebSocket URL configured in TwiML and used for signature checks."""

    return f"wss://{public_domain}/ws/voice"


def build_twiml(public_domain: str, settings: Settings | None = None) -> str:
    """Build the tuned ConversationRelay TwiML document for inbound and outbound calls."""

    transcription_provider = (
        settings.twilio_transcription_provider
        if settings is not None
        else DEFAULT_TRANSCRIPTION_PROVIDER
    )
    speech_model = settings.twilio_speech_model if settings is not None else DEFAULT_SPEECH_MODEL
    eot_threshold = settings.twilio_eot_threshold if settings is not None else DEFAULT_EOT_THRESHOLD
    speech_timeout = settings.twilio_speech_timeout if settings is not None else DEFAULT_SPEECH_TIMEOUT
    tts_provider = settings.twilio_tts_provider if settings is not None else DEFAULT_TTS_PROVIDER
    # ElevenLabs v4/v4_turbo rejects numeric speed multipliers other than 1.0.
    # Never append a speed suffix to the configured voice.
    tts_voice = settings.twilio_tts_voice if settings is not None else DEFAULT_TTS_VOICE
    interrupt_sensitivity = (
        settings.twilio_interrupt_sensitivity
        if settings is not None
        else DEFAULT_INTERRUPT_SENSITIVITY
    )
    ignore_backchannel = (
        settings.twilio_ignore_backchannel
        if settings is not None
        else DEFAULT_IGNORE_BACKCHANNEL
    )
    speech_hints = settings.twilio_speech_hints if settings is not None else DEFAULT_SPEECH_HINTS

    domain = html.escape(public_domain, quote=True)
    greeting = html.escape(WELCOME_GREETING, quote=True)
    ws_url = html.escape(voice_ws_url(domain), quote=True)
    attrs: list[tuple[str, str]] = [
        ("url", ws_url),
        ("welcomeGreeting", greeting),
        ("transcriptionProvider", transcription_provider),
        ("speechModel", speech_model),
        ("eotThreshold", eot_threshold),
        ("speechTimeout", speech_timeout),
        ("ttsProvider", tts_provider),
        ("voice", tts_voice),
        ("interruptSensitivity", interrupt_sensitivity),
        ("ignoreBackchannel", "true" if ignore_backchannel else "false"),
    ]
    if speech_hints.strip():
        attrs.append(("hints", speech_hints))
    attrs.extend(
        [
            ("dtmfDetection", "true"),
            ("reportInputDuringAgentSpeech", "dtmf"),
            ("echoPromptFiltering", "true"),
            ("applicationReconnect", "true"),
        ]
    )
    rendered = " ".join(
        f'{name}="{html.escape(value, quote=True)}"' for name, value in attrs
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        "  <Connect>\n"
        f"    <ConversationRelay {rendered} />\n"
        "  </Connect>\n"
        "</Response>\n"
    )


def build_sms_twiml(message: str) -> str:
    """Build a TwiML response that sends one SMS reply message."""

    escaped = html.escape(message, quote=True)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>"
        f"<Message>{escaped}</Message>"
        "</Response>"
    )


def parse_relay_event(raw_json: str | bytes | dict[str, Any]) -> RelaySetup | RelayPrompt | RelayInterrupt | RelayDtmf | RelayIgnored:
    """Parse one ConversationRelay inbound frame without raising to the caller."""

    try:
        data: Any = raw_json if isinstance(raw_json, dict) else json.loads(raw_json)
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as exc:
        return RelayIgnored(reason=f"invalid_json:{type(exc).__name__}")

    if not isinstance(data, dict):
        return RelayIgnored(reason="frame_not_object")

    raw_type = data.get("type") if isinstance(data.get("type"), str) else None
    models: dict[str, type[RelaySetup] | type[RelayPrompt] | type[RelayInterrupt] | type[RelayDtmf]] = {
        "setup": RelaySetup,
        "prompt": RelayPrompt,
        "interrupt": RelayInterrupt,
        "dtmf": RelayDtmf,
    }
    model = models.get(raw_type or "")
    if model is None:
        return RelayIgnored(reason="unknown_type", raw_type=raw_type)

    try:
        return model.model_validate(data)
    except ValidationError as exc:
        return RelayIgnored(
            reason=f"invalid_{raw_type}:{exc.error_count()}_errors",
            raw_type=raw_type,
        )


def encode_text(token: str, last: bool) -> dict[str, Any]:
    return RelayTextFrame(token=token, last=last).model_dump(mode="json")


def encode_end() -> dict[str, Any]:
    return RelayEndFrame().model_dump(mode="json")


class RelaySink(Protocol):
    """The only speech interface used by the voice agent."""

    async def send_text(self, token: str, last: bool) -> None: ...

    async def send_end(self) -> None: ...


class WebSocketRelaySink:
    """Send ConversationRelay frames over an accepted FastAPI WebSocket."""

    def __init__(self, websocket: Any) -> None:
        self._websocket = websocket

    async def send_text(self, token: str, last: bool) -> None:
        await self._websocket.send_json(encode_text(token, last))

    async def send_end(self) -> None:
        await self._websocket.send_json(encode_end())


class SimulatedRelaySink:
    """Record frames in memory for simulated calls. No audio or socket is used."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []

    async def send_text(self, token: str, last: bool) -> None:
        self.frames.append(encode_text(token, last))

    async def send_end(self) -> None:
        self.frames.append(encode_end())
