"""Shared pytest fixtures and offline fakes for SignalRoom tests."""

from __future__ import annotations

import asyncio
import copy
import inspect
import itertools
import json
import os
import re
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

# Configure the module-level app before importing app.main. Real test apps use
# explicit Settings, temp databases, and injected fakes.
_IMPORT_DB = Path(tempfile.gettempdir()) / "signalroom-pytest-import.db"
os.environ["OPENAI_API_KEY"] = "test-key"
os.environ["LLM_BASE_URL"] = "https://example.invalid/v1"
os.environ["LLM_MODEL"] = "test-model"
os.environ["TWILIO_ACCOUNT_SID"] = ""
os.environ["TWILIO_AUTH_TOKEN"] = ""
os.environ["TWILIO_PHONE_NUMBER"] = ""
os.environ["PUBLIC_DOMAIN"] = "test.example.com"
os.environ["TWILIO_MOCK_MODE"] = "true"
os.environ["TWILIO_API_KEY_SID"] = ""
os.environ["TWILIO_API_KEY_SECRET"] = ""
os.environ["TWILIO_TWIML_APP_SID"] = ""
os.environ["DEMO_ACCESS_TOKEN"] = ""
os.environ["GITHUB_TOKEN"] = ""
os.environ["GITHUB_REPO"] = ""
os.environ["SIGNALROOM_DB_PATH"] = str(_IMPORT_DB)

from fastapi.testclient import TestClient  # noqa: E402

from app.config import GuardrailSettings, Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.twilio_client import MockTwilioGateway, TwilioGatewayError  # noqa: E402
from app.voice_agent import LLMTextDelta, LLMToolCallDelta  # noqa: E402

MOCK_CALL_SID_RE = re.compile(r"^MOCK-CA-[0-9A-F]{12}$")
MOCK_SMS_SID_RE = re.compile(r"^MOCK-SM-[0-9A-F]{12}$")
MOCK_PROMPT = (
    "Diagnose payments-worker, open a SEV-1 incident for it, "
    "and send an SMS summary to +15550100002."
)


@pytest.fixture(scope="session", autouse=True)
def _cleanup_import_database():
    yield
    for suffix in ("", "-wal", "-shm"):
        Path(str(_IMPORT_DB) + suffix).unlink(missing_ok=True)


class FakeLLM:
    """Async streaming fake. Each script is a str, callable, or list of stream items."""

    def __init__(
        self,
        scripts: list[Any] | None = None,
        *,
        default_content: str = "All systems are within normal limits.",
        model: str = "test-model",
        fallback_model: str = "",
    ) -> None:
        self._scripts = list(scripts or [])
        self.default_content = default_content
        self.model = model
        self.fallback_model = fallback_model
        self.calls: list[dict[str, Any]] = []

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        tool_choice: str | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ):
        # Copy so later turns or mutations cannot change what the fake saw.
        self.calls.append(
            {
                "messages": copy.deepcopy(messages),
                "tools": copy.deepcopy(tools),
                "tool_choice": tool_choice,
                "max_tokens": max_tokens,
                "model": model,
            }
        )
        script: Any = self._scripts.pop(0) if self._scripts else self.default_content

        if callable(script):
            produced = script(messages, tools)
            if hasattr(produced, "__aiter__"):
                async for item in produced:
                    yield item
            else:
                if inspect.isawaitable(produced):
                    produced = await produced
                for item in produced or []:
                    yield item
            return

        if isinstance(script, str):
            yield LLMTextDelta(script)
            return

        if isinstance(script, dict):
            if script.get("content"):
                yield LLMTextDelta(script["content"])
            for index, spec in enumerate(script.get("tool_calls", [])):
                arguments = spec["arguments"]
                raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
                yield LLMToolCallDelta(
                    index=index,
                    id=spec.get("id", f"call_{index + 1}"),
                    name=spec["name"],
                    arguments_delta=raw,
                )
            return

        for item in script:
            yield item


def content_script(
    text: str,
    *,
    chunks: list[str] | None = None,
    delay: float = 0.0,
) -> Callable[..., Any]:
    pieces = chunks if chunks is not None else [text]

    async def script(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None):
        for piece in pieces:
            if delay:
                await asyncio.sleep(delay)
            if piece:
                yield LLMTextDelta(piece)

    return script


def tool_call_script(
    calls: list[dict[str, Any]],
    *,
    content: str | list[str] | None = None,
) -> Callable[..., Any]:
    """Stream tool calls, splitting every arguments JSON string across two deltas."""

    async def script(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None):
        if content:
            for piece in [content] if isinstance(content, str) else content:
                yield LLMTextDelta(piece)
        for index, spec in enumerate(calls):
            arguments = spec["arguments"]
            raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
            split_at = max(1, len(raw) // 2)
            yield LLMToolCallDelta(
                index=index,
                id=spec.get("id", f"call_{index + 1}"),
                name=spec["name"],
                arguments_delta=raw[:split_at],
            )
            if raw[split_at:]:
                yield LLMToolCallDelta(index=index, arguments_delta=raw[split_at:])

    return script


def blocking_script(
    text: str = "Checkout API is degraded after a recent deploy.",
    *,
    sleep_seconds: float = 30.0,
    started: asyncio.Event | None = None,
) -> Callable[..., Any]:
    async def script(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None):
        if started is not None:
            started.set()
        if text:
            yield LLMTextDelta(text)
        await asyncio.sleep(sleep_seconds)
        yield LLMTextDelta("This sentence must never be spoken.")

    return script


def slow_script(delay: float, text: str = "This answer arrived too late.") -> Callable[..., Any]:
    async def script(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None):
        await asyncio.sleep(delay)
        yield LLMTextDelta(text)

    return script


class FailingGateway:
    """A real-mode gateway whose provider calls always fail."""

    mode = "twilio"

    def __init__(self) -> None:
        self.call_attempts = 0
        self.sms_attempts = 0

    async def place_call(self, to_number: str) -> Any:
        self.call_attempts += 1
        raise TwilioGatewayError("The call provider rejected the request.")

    async def send_sms(self, to_number: str, body: str) -> Any:
        self.sms_attempts += 1
        raise TwilioGatewayError("The SMS provider rejected the request.")


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "openai_api_key": "test-key",
        "llm_base_url": "https://example.invalid/v1",
        "llm_model": "test-model",
        "twilio_account_sid": "",
        "twilio_auth_token": "",
        "twilio_phone_number": "",
        "twilio_api_key_sid": "",
        "twilio_api_key_secret": "",
        "twilio_twiml_app_sid": "",
        "voice_token_ttl_seconds": 900,
        "demo_access_token": "",
        "public_domain": "test.example.com",
        "twilio_mock_mode": True,
        "github_token": "",
        "github_repo": "",
    }
    values.update(overrides)
    return Settings(**values)


def make_real_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "twilio_account_sid": "AC" + "0" * 32,
        "twilio_auth_token": "test-auth-token",
        "twilio_phone_number": "+15550109999",
        "twilio_mock_mode": False,
    }
    values.update(overrides)
    return make_settings(**values)


def make_guardrails(**overrides: Any) -> GuardrailSettings:
    return GuardrailSettings(**overrides)


def setup_frame(
    *,
    call_sid: str | None = None,
    from_number: str = "+15550100001",
    to_number: str = "+15550100002",
    direction: str = "inbound",
    connection_type: str | None = None,
) -> dict[str, Any]:
    frame: dict[str, Any] = {
        "type": "setup",
        "sessionId": f"VX{uuid.uuid4().hex}",
        "accountSid": "AC" + "0" * 32,
        "callSid": call_sid or f"CA{uuid.uuid4().hex}",
        "from": from_number,
        "to": to_number,
        "callType": "PSTN",
        "direction": direction,
        "callStatus": "RINGING",
        "customParameters": {},
    }
    if connection_type is not None:
        frame["connectionType"] = connection_type
    return frame


def prompt_frame(text: str, *, last: bool = True) -> dict[str, Any]:
    return {"type": "prompt", "voicePrompt": text, "last": last, "lang": "en-US"}


def receive_voice_reply(ws: Any, *, limit: int = 12) -> list[dict[str, Any]]:
    """Receive text frames until one has last=true."""

    frames: list[dict[str, Any]] = []
    for _ in range(limit):
        frame = ws.receive_json()
        frames.append(frame)
        if frame.get("type") == "text" and frame.get("last") is True:
            return frames
    raise AssertionError(f"Voice reply did not finish with last=true: {frames!r}")


def recv_json_until(ws: Any, predicate: Callable[[dict[str, Any]], bool], *, limit: int = 100) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for _ in range(limit):
        frame = ws.receive_json()
        frames.append(frame)
        if predicate(frame):
            return frames
    raise AssertionError(f"Condition not met in {len(frames)} frames: {frames!r}")


def dashboard_next_call_status(dashboard: Any, status: str, *, limit: int = 100) -> list[dict[str, Any]]:
    return recv_json_until(
        dashboard,
        lambda frame: frame.get("type") == "call.updated" and frame["data"]["status"] == status,
        limit=limit,
    )


@pytest.fixture
def app_factory(tmp_path: Path):
    counter = itertools.count(1)

    def factory(
        *,
        llm: Any | None = None,
        gateway: Any | None = None,
        settings: Settings | None = None,
        guardrails: GuardrailSettings | None = None,
        db_path: Path | None = None,
        github: Any | None = None,
    ):
        path = db_path or (tmp_path / f"signalroom-{next(counter)}.db")
        return create_app(
            settings or make_settings(),
            db_path=path,
            llm=llm if llm is not None else FakeLLM(),
            twilio=gateway if gateway is not None else MockTwilioGateway(),
            guardrails=guardrails or make_guardrails(),
            github=github,
        )

    return factory


@pytest.fixture
def client_factory(app_factory):
    def factory(**kwargs: Any):
        app = app_factory(**kwargs)
        return TestClient(app), app

    return factory
