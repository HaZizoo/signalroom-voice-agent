"""OpenAI-compatible streaming wrapper: delta types, TTFT tracking, and 429 hints."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from openai import AsyncOpenAI

from app.config import GuardrailSettings, Settings

_RETRY_AFTER_RE = re.compile(
    r"(?:try again|retry) in\s+([0-9]+(?:\.[0-9]+)?)\s*"
    r"(ms|milliseconds?|s|sec(?:onds?)?|m|min(?:utes?)?)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LLMTextDelta:
    content: str


@dataclass(frozen=True)
class LLMToolCallDelta:
    index: int
    id: str | None = None
    name: str | None = None
    arguments_delta: str = ""


LLMStreamItem = LLMTextDelta | LLMToolCallDelta


@runtime_checkable
class LLMClient(Protocol):
    def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        tool_choice: str | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> AsyncIterator[LLMStreamItem]: ...


class OpenAILLMClient:
    """Thin async streaming adapter around any OpenAI-compatible chat endpoint."""

    def __init__(self, settings: Settings, guardrails: GuardrailSettings) -> None:
        # The SDK must not stall a live voice call with hidden exponential backoff.
        # VoiceAgent handles the single fallback or short-wait retry itself.
        self._client = AsyncOpenAI(
            api_key=settings.openai_api_key.get_secret_value(),
            base_url=settings.llm_base_url,
            timeout=guardrails.llm_timeout_seconds,
            max_retries=0,
        )
        self.model = settings.llm_model
        fallback = (settings.llm_fallback_model or "").strip()
        self.fallback_model = fallback if fallback and fallback != self.model else ""

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        tool_choice: str | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> AsyncIterator[LLMStreamItem]:
        kwargs: dict[str, Any] = {
            "model": model or self.model,
            "messages": messages,
            "stream": True,
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice or "auto"

        stream = await self._client.chat.completions.create(**kwargs)
        try:
            async for chunk in stream:
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                delta = getattr(choices[0], "delta", None)
                if delta is None:
                    continue
                content = getattr(delta, "content", None)
                if content:
                    yield LLMTextDelta(content)
                for tool_call in getattr(delta, "tool_calls", None) or []:
                    function = getattr(tool_call, "function", None)
                    index = getattr(tool_call, "index", 0)
                    yield LLMToolCallDelta(
                        index=index if isinstance(index, int) else 0,
                        id=getattr(tool_call, "id", None),
                        name=(getattr(function, "name", None) if function is not None else None),
                        arguments_delta=(
                            getattr(function, "arguments", None) or ""
                            if function is not None
                            else ""
                        ),
                    )
        finally:
            close = getattr(stream, "close", None)
            if close is not None:
                try:
                    result = close()
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    pass

    async def aclose(self) -> None:
        try:
            result = self._client.close()
            if inspect.isawaitable(result):
                await result
        except Exception:
            pass


@dataclass(frozen=True)
class CollectedToolCall:
    index: int
    id: str = ""
    name: str = ""
    arguments: str = ""


@dataclass
class CollectedCompletion:
    content: str = ""
    tool_calls: list[CollectedToolCall] = field(default_factory=list)
    ttft_ms: int | None = None


async def collect_stream(
    iterator: AsyncIterator[LLMStreamItem],
    *,
    timeout_seconds: float,
) -> CollectedCompletion:
    """Drain one streamed completion, tracking time to first token and tool deltas."""

    content_parts: list[str] = []
    pending: dict[int, dict[str, str]] = {}
    first_item = True
    ttft_ms: int | None = None
    started = time.perf_counter()

    try:
        async with asyncio.timeout(timeout_seconds):
            async for item in iterator:
                if first_item:
                    first_item = False
                    ttft_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
                if isinstance(item, LLMTextDelta):
                    if item.content:
                        content_parts.append(item.content)
                elif isinstance(item, LLMToolCallDelta):
                    index = (
                        item.index
                        if isinstance(item.index, int) and item.index >= 0
                        else len(pending)
                    )
                    entry = pending.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    if item.id:
                        entry["id"] = item.id
                    if item.name:
                        entry["name"] += item.name
                    if item.arguments_delta:
                        entry["arguments"] += item.arguments_delta
    finally:
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except (asyncio.CancelledError, Exception):
                pass

    tool_calls = [
        CollectedToolCall(
            index=index,
            id=pending[index]["id"],
            name=pending[index]["name"].strip(),
            arguments=pending[index]["arguments"],
        )
        for index in sorted(pending)
    ]
    return CollectedCompletion(
        content="".join(content_parts),
        tool_calls=tool_calls,
        ttft_ms=ttft_ms,
    )


def rate_limit_retry_after(exc: BaseException) -> float | None:
    """Parse a Retry-After hint from a 429 exception, headers, or body message."""

    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            raw_header = headers.get("retry-after")
        except Exception:
            raw_header = None
        if raw_header:
            try:
                return max(0.0, float(str(raw_header).strip()))
            except ValueError:
                pass

    candidates: list[str] = [str(exc)]
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            for key in ("message", "code"):
                value = error.get(key)
                if isinstance(value, str):
                    candidates.append(value)
        body_message = body.get("message")
        if isinstance(body_message, str):
            candidates.append(body_message)
    elif isinstance(body, str):
        candidates.append(body)

    for text in candidates:
        match = _RETRY_AFTER_RE.search(text)
        if match:
            value = float(match.group(1))
            unit = (match.group(2) or "s").lower()
            if unit.startswith("ms") or unit.startswith("milli"):
                value /= 1000.0
            elif unit.startswith("m"):
                value *= 60.0
            return max(0.0, value)
    return None
