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

from app.config import GuardrailSettings, Settings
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


def build_twiml(public_domain: str) -> str:
    """Build the ConversationRelay TwiML document for inbound and outbound calls."""

    domain = html.escape(public_domain, quote=True)
    greeting = html.escape(WELCOME_GREETING, quote=True)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        "  <Connect>\n"
        f'    <ConversationRelay url="wss://{domain}/ws/voice" welcomeGreeting="{greeting}" '
        'dtmfDetection="true" reportInputDuringAgentSpeech="dtmf" '
        'echoPromptFiltering="true" applicationReconnect="true" />\n'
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
