"""Streaming voice agent with tool calling, strict speech policy, and barge-in handling."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from openai import AsyncOpenAI, BadRequestError, RateLimitError

from app.config import GuardrailSettings, Settings
from app.db import CallerMemory
from app.models import (
    ACK_DIAGNOSTIC,
    ACK_INCIDENT,
    ACK_MIXED,
    ACK_SMS,
    FALLBACK_MESSAGE,
    FALLBACK_TIMEOUT_MESSAGE,
    FALLBACK_TOOL_MESSAGE,
    MAX_DURATION_MESSAGE,
    ToolCompletedData,
    ToolEnvelope,
    ToolError,
    ToolStartedData,
    TranscriptChunkData,
)
from app.state import AppState, LiveCall, iso_z, utcnow
from app.tools import (
    KNOWN_SERVICE_NAMES,
    TOOL_NAMES,
    TOOL_SCHEMAS,
    ToolRuntime,
    dispatch_tool,
)
from app.twilio_client import RelaySink

logger = logging.getLogger(__name__)

# Voice replies are short. Small max_tokens caps Groq TPM reservation per request.
TOOL_ROUND_MAX_TOKENS = 256
FINAL_SUMMARY_MAX_TOKENS = 120
SHORT_RATE_LIMIT_WAIT_SECONDS = 1.0

TOOL_FREE_SYSTEM_PROMPT = (
    "You are SignalRoom on a live phone call. Tool calls are disabled for this reply. "
    "Do not call any tools. Using the completed tool results, give one short plain-spoken "
    "English sentence (20 words or fewer). No markdown, lists, URLs, emojis, or raw symbols. "
    "Say API as A P I, SMS as S M S, SEV1 as severity one, INC-001 as incident one, "
    "ms as milliseconds, % as percent."
)
_RETRY_AFTER_RE = re.compile(
    r"(?:try again|retry) in\s+([0-9]+(?:\.[0-9]+)?)\s*"
    r"(ms|milliseconds?|s|sec(?:onds?)?|m|min(?:utes?)?)?",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# LLM streaming interface and OpenAI-compatible implementation
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Spoken-form sanitization and sentence splitting
# ---------------------------------------------------------------------------

_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u20E3]+")
_SENTENCE_END_RE = re.compile(r"[.!?]+(?=\s|$)")

_SERVICE_SPOKEN = {
    "checkout-api": "checkout A P I",
    "payments-api": "payments A P I",
    "search-api": "search A P I",
    "auth-service": "auth service",
    "notifications-worker": "notifications worker",
    "payments-worker": "payments worker",
    "auth-api": "auth A P I",
    "postgres-primary": "postgres primary",
    "cdn-edge": "C D N edge",
}

_ONES = {
    0: "zero", 1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six",
    7: "seven", 8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve",
    13: "thirteen", 14: "fourteen", 15: "fifteen", 16: "sixteen", 17: "seventeen",
    18: "eighteen", 19: "nineteen",
}
_TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty", 6: "sixty", 7: "seventy", 8: "eighty", 9: "ninety"}


def _below_hundred(number: int) -> str:
    if number < 20:
        return _ONES[number]
    tens, ones = divmod(number, 10)
    return _TENS[tens] if ones == 0 else f"{_TENS[tens]} {_ONES[ones]}"


def _number_to_words(value: str) -> str:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return value
    if number < 0 or number > 9999:
        return " ".join(value)
    if number == 0:
        return "zero"
    thousands, remainder = divmod(number, 1000)
    hundreds, remainder = divmod(remainder, 100)
    parts: list[str] = []
    if thousands:
        parts.extend([_below_hundred(thousands), "thousand"])
    if hundreds:
        parts.extend([_ONES[hundreds], "hundred"])
    if remainder:
        parts.append(_below_hundred(remainder))
    return " ".join(parts)


def sanitize_spoken(text: str) -> str:
    """Turn model text into plain spoken English with no markdown, emojis, or raw symbols."""

    if not text:
        return ""

    cleaned = re.sub(r"```.*?```", " ", text, flags=re.S)
    cleaned = re.sub(r"`([^`]*)`", r"\1", cleaned)
    cleaned = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"https?://\S+|www\.\S+", " ", cleaned, flags=re.I)
    cleaned = _EMOJI_RE.sub("", cleaned)
    cleaned = re.sub(r"(?m)^\s{0,3}(?:#{1,6}\s+|[-*+•>]\s+|\d+[.)]\s+)", "", cleaned)
    cleaned = cleaned.replace("•", " ")
    cleaned = re.sub(r"[*_`~#>|]+", " ", cleaned)

    for service_name, spoken in _SERVICE_SPOKEN.items():
        cleaned = re.sub(
            rf"(?<![A-Za-z0-9-]){re.escape(service_name)}(?![A-Za-z0-9-])",
            spoken,
            cleaned,
            flags=re.I,
        )

    sev_words = {"1": "one", "2": "two", "3": "three", "4": "four"}
    cleaned = re.sub(
        r"\bSEV[- ]?([1-4])\b",
        lambda m: f"severity {sev_words[m.group(1)]}",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(
        r"\bINC-([0-9]+)\b",
        lambda m: f"incident {_number_to_words(m.group(1))}",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(
        r"\bP([0-9]{2,3})\b",
        lambda m: f"P {_number_to_words(m.group(1))}",
        cleaned,
    )
    cleaned = re.sub(r"\bms\b", "milliseconds", cleaned)
    cleaned = cleaned.replace("%", " percent")
    cleaned = cleaned.replace("&", " and ")
    cleaned = re.sub(r"\b([A-Z]{2,5})\b", lambda m: " ".join(m.group(1)), cleaned)

    cleaned = re.sub(r"(?<=\w)-(?=\w)", " ", cleaned)
    cleaned = cleaned.replace("_", " ")
    cleaned = cleaned.replace("/", " slash ")
    cleaned = re.sub(r"[\[\]{}()<>\"“”]", " ", cleaned)
    cleaned = cleaned.replace(":", ",").replace(";", ",")
    cleaned = re.sub(r"[^\w\s.,?!'’]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"\s+([,.?!])", r"\1", cleaned)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = re.sub(r",{2,}", ",", cleaned)
    return cleaned.strip()


def _collapse_repeated_text(text: str) -> str:
    """Collapse a final answer that the model stream delivered twice in one piece."""

    stripped = text.strip()
    if len(stripped) < 16:
        return text
    for split_at in range(8, len(stripped) - 7):
        left = stripped[:split_at].strip()
        right = stripped[split_at:].strip()
        if left and left == right:
            return left
    return text


def split_spoken_sentences(text: str) -> list[str]:
    """Sanitize text and split it into complete, punctuated sentences."""

    cleaned = sanitize_spoken(text)
    if not cleaned:
        return []
    sentences: list[str] = []
    start = 0
    for match in _SENTENCE_END_RE.finditer(cleaned):
        piece = cleaned[start:match.end()].strip()
        if piece:
            sentences.append(piece)
        start = match.end()
    tail = cleaned[start:].strip()
    if tail:
        if not re.search(r"[.!?]$", tail):
            tail += "."
        sentences.append(tail)
    return sentences


# ---------------------------------------------------------------------------
# Turn runtime
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class ActiveTurn:
    turn_id: str
    live: LiveCall
    relay: RelaySink
    task: asyncio.Task[Any] | None = None
    base_len: int = 0  # index of the current caller message in live.history
    working_messages: list[dict[str, Any]] = field(default_factory=list)
    live_message_added: bool = False
    live_message_index: int = -1
    spoken_text: str = ""
    sentences_spoken: int = 0
    ack_sent: bool = False
    agent_spoke: bool = False
    last_sent: bool = False
    finished: bool = False
    interrupted: bool = False
    cancel_reason: str | None = None
    interrupt_utterance: str | None = None
    inflight_tool: asyncio.Task[Any] | None = None
    tool_call_count: int = 0
    last_llm_ttft_ms: int | None = None


# ---------------------------------------------------------------------------
# Voice agent
# ---------------------------------------------------------------------------


class VoiceAgent:
    def __init__(
        self,
        *,
        state: AppState,
        gateway: Any,
        llm: LLMClient,
        guardrails: GuardrailSettings,
        fallback_model: str | None = None,
    ) -> None:
        self.state = state
        self.gateway = gateway
        self.llm = llm
        self.guardrails = guardrails
        self._configured_fallback_model = (
            fallback_model or getattr(llm, "fallback_model", "") or ""
        ).strip()

    def _fallback_model(self) -> str:
        fallback = self._configured_fallback_model
        if not fallback:
            return ""
        primary = getattr(self.llm, "model", None)
        if isinstance(primary, str) and fallback == primary.strip():
            return ""
        return fallback

    # ----- turn lifecycle ----------------------------------------------------

    def start_turn(
        self,
        live: LiveCall,
        prompt: str,
        relay: RelaySink,
        *,
        turn_id: str | None = None,
    ) -> ActiveTurn:
        active = live.active_turn
        if (
            active is not None
            and not active.finished
            and active.task is not None
            and not active.task.done()
        ):
            raise RuntimeError("A voice turn is already active for this call.")

        turn = ActiveTurn(
            turn_id=turn_id or str(uuid.uuid4()),
            live=live,
            relay=relay,
        )
        turn.base_len = len(live.history)
        live.history.append({"role": "user", "content": prompt})
        live.active_turn = turn
        turn.task = asyncio.create_task(
            self._run_turn_wrapper(turn, prompt),
            name=f"voice-turn-{turn.turn_id[:8]}",
        )
        return turn

    async def interrupt(self, live: LiveCall, utterance: str | None = None) -> bool:
        """Cancel the active turn as a barge-in and truncate remembered speech."""

        turn = live.active_turn
        if (
            turn is None
            or turn.finished
            or turn.last_sent
            or turn.task is None
            or turn.task.done()
        ):
            return False

        turn.interrupted = True
        turn.cancel_reason = "interrupt"
        turn.interrupt_utterance = utterance
        turn.task.cancel()
        try:
            await turn.task
        except (asyncio.CancelledError, Exception):
            pass
        if live.active_turn is turn:
            live.active_turn = None
        return True

    async def cancel(self, live: LiveCall, reason: str) -> None:
        """Hard-cancel the active turn for hangup, timer expiry, or shutdown."""

        turn = live.active_turn
        if turn is None:
            return
        if turn.task is not None and not turn.task.done():
            turn.cancel_reason = reason
            turn.task.cancel()
            try:
                await turn.task
            except (asyncio.CancelledError, Exception):
                pass
        if live.active_turn is turn:
            live.active_turn = None

    async def wait_for_idle(self, live: LiveCall) -> None:
        """Wait for a finished/last-sent turn's cleanup before starting a new turn."""

        turn = live.active_turn
        if turn is None or turn.task is None or turn.task.done():
            return
        if turn.finished or turn.last_sent:
            try:
                await turn.task
            except (asyncio.CancelledError, Exception):
                pass

    async def _run_turn_wrapper(self, turn: ActiveTurn, prompt: str) -> None:
        live = turn.live
        try:
            await self._run_turn(turn, prompt)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Voice turn %s failed unexpectedly", turn.turn_id)
            if not turn.finished and not turn.interrupted and not turn.last_sent:
                try:
                    await self._send_fallback(turn)
                except Exception:
                    logger.exception("Fallback failed for turn %s", turn.turn_id)
        finally:
            if live.active_turn is turn:
                live.active_turn = None

    async def _run_turn(self, turn: ActiveTurn, prompt: str) -> None:
        del prompt  # The caller message is already in history.
        try:
            await self._run_loop(turn)
        except asyncio.CancelledError:
            await self._on_cancelled(turn)
        finally:
            turn.finished = True

    async def _on_cancelled(self, turn: ActiveTurn) -> None:
        inner = turn.inflight_tool
        if turn.cancel_reason == "interrupt":
            if inner is not None:
                try:
                    await inner
                except (asyncio.CancelledError, Exception):
                    pass
                turn.inflight_tool = None
            await self._finalize_interrupt(turn)
        else:
            if inner is not None and not inner.done():
                inner.cancel()
                try:
                    await inner
                except (asyncio.CancelledError, Exception):
                    pass
            turn.inflight_tool = None
            if turn.live_message_added and turn.live_message_index >= 0:
                del turn.live.history[turn.live_message_index:]
            logger.info(
                "Turn %s canceled for %s (%s)",
                turn.turn_id,
                turn.live.provider_call_sid,
                turn.cancel_reason or "shutdown",
            )

    async def _finalize_interrupt(self, turn: ActiveTurn) -> None:
        live = turn.live
        utterance = turn.interrupt_utterance
        heard = (utterance if utterance is not None else turn.spoken_text).strip()

        # Barge-in contract: the last assistant message in history contains only
        # what the caller actually heard before the interrupt.
        if turn.live_message_added and turn.live_message_index >= 0:
            if heard:
                live.history[turn.live_message_index]["content"] = heard
            else:
                del live.history[turn.live_message_index:]
            turn.spoken_text = heard
        elif heard and turn.agent_spoke:
            live.history.append({"role": "assistant", "content": heard})
            turn.spoken_text = heard

        logger.info(
            "Interrupted call %s turn %s; heard=%r",
            live.provider_call_sid,
            turn.turn_id,
            heard[:200],
        )

        if turn.agent_spoke and not turn.last_sent:
            await self.state.broadcast(
                "transcript.chunk",
                TranscriptChunkData(
                    call_id=live.call_id,
                    turn_id=turn.turn_id,
                    role="agent",
                    text="",
                    final=True,
                    interrupted=True,
                ),
            )

    # ----- main tool loop ----------------------------------------------------

    async def _run_loop(self, turn: ActiveTurn) -> None:
        runtime = ToolRuntime(
            state=self.state,
            gateway=self.gateway,
            call_id=turn.live.call_id,
            caller_number=turn.live.caller_number,
            call_sid=turn.live.provider_call_sid,
        )
        tool_rounds = 0

        while True:
            offer_tools = tool_rounds < self.guardrails.max_tool_rounds
            try:
                content, tool_calls, ttft_ms = await self._collect_completion(
                    turn, offer_tools=offer_tools
                )
            except Exception as exc:
                self._log_llm_failure("completion", turn, exc)
                if _is_tool_use_failure(exc):
                    if await self._recover_without_tools(turn):
                        return
                    await self._send_fallback(turn, self._fallback_for(exc))
                    return
                if await self._speak_tool_result_summary(turn):
                    return
                await self._send_fallback(turn, self._fallback_for(exc))
                return

            if ttft_ms is not None:
                turn.last_llm_ttft_ms = ttft_ms

            if tool_calls and offer_tools:
                tool_rounds += 1
                await self._execute_tool_round(turn, tool_calls, runtime)
                continue

            if tool_calls and not offer_tools:
                logger.warning(
                    "Tool calls returned after tool rounds ended for turn %s; speaking summary",
                    turn.turn_id,
                )

            final_spoken = await self._speak_final(turn, content, llm_ttft_ms=ttft_ms)
            if not final_spoken:
                if await self._speak_tool_result_summary(turn):
                    return
                fallback = (
                    FALLBACK_TOOL_MESSAGE if self._has_failed_tool(turn) else FALLBACK_MESSAGE
                )
                await self._send_fallback(turn, fallback)
                return

            self._commit_turn(turn, assistant_final=final_spoken)
            return

    def _fallback_for(self, exc: BaseException) -> str:
        if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower():
            return FALLBACK_TIMEOUT_MESSAGE
        return FALLBACK_MESSAGE

    @staticmethod
    def _log_llm_failure(
        stage: str, turn: ActiveTurn, exc: BaseException, *, exc_info: bool = True
    ) -> None:
        status_code = getattr(exc, "status_code", None)
        if status_code is None:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
        logger.warning(
            "LLM %s failed for turn %s: exception_type=%s http_status=%s error_code=%s error_message=%s",
            stage,
            turn.turn_id,
            type(exc).__name__,
            status_code if status_code is not None else "none",
            getattr(exc, "code", None) or "none",
            str(exc) or repr(exc),
            exc_info=exc_info,
        )

    async def _recover_without_tools(self, turn: ActiveTurn) -> bool:
        """Retry a completion without tools after a provider tool-use error."""

        content = ""
        ttft_ms: int | None = None
        try:
            content, _, ttft_ms = await self._collect_completion(turn, offer_tools=False)
            if ttft_ms is not None:
                turn.last_llm_ttft_ms = ttft_ms
        except Exception as exc:
            self._log_llm_failure("tool_free_retry", turn, exc)
        if content.strip():
            final_spoken = await self._speak_final(turn, content, llm_ttft_ms=ttft_ms)
            if final_spoken:
                self._commit_turn(turn, assistant_final=final_spoken)
                return True
        return await self._speak_tool_result_summary(turn)

    async def _speak_tool_result_summary(self, turn: ActiveTurn) -> bool:
        """Speak a deterministic summary of completed tools when the LLM cannot reply."""

        summary = self._tool_result_summary(turn)
        if not summary:
            return False
        final_spoken = await self._speak_final(
            turn, summary, llm_ttft_ms=turn.last_llm_ttft_ms
        )
        if not final_spoken:
            return False
        self._commit_turn(turn, assistant_final=final_spoken)
        return True

    @staticmethod
    def _tool_outcomes(turn: ActiveTurn) -> list[tuple[str | None, dict[str, Any]]]:
        """Return (tool name, parsed envelope) pairs for completed tool messages."""

        tool_names: dict[str, str] = {}
        for message in turn.working_messages:
            if message.get("role") != "assistant":
                continue
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                call_id = call.get("id")
                function = call.get("function")
                if isinstance(call_id, str) and isinstance(function, dict):
                    name = function.get("name")
                    if isinstance(name, str):
                        tool_names[call_id] = name

        outcomes: list[tuple[str | None, dict[str, Any]]] = []
        for message in turn.working_messages:
            if message.get("role") != "tool":
                continue
            try:
                envelope = json.loads(message.get("content") or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(envelope, dict):
                continue
            call_id = message.get("tool_call_id")
            name = tool_names.get(call_id) if isinstance(call_id, str) else None
            result = envelope.get("result")
            if name is None and isinstance(result, dict):
                if result.get("provider_message_sid"):
                    name = "send_sms_summary"
                elif "rolled_back" in result:
                    name = "rollback_service"
                elif result.get("id") and result.get("severity"):
                    name = "create_or_update_incident"
                elif result.get("service_name") and "latency_ms" in result:
                    name = "run_service_diagnostic"
            outcomes.append((name, envelope))
        return outcomes

    @staticmethod
    def _incident_was_opened(turn: ActiveTurn, result: dict[str, Any]) -> bool:
        """Infer whether create_or_update_incident opened a new record this turn."""

        incident_id = result.get("id")
        created_at = result.get("created_at")
        updated_at = result.get("updated_at")
        if not isinstance(incident_id, str):
            return False
        if not isinstance(created_at, str) or created_at != updated_at:
            return False
        # Same-millisecond updates can match timestamps. A prior result for the same
        # incident ID in this call means this result is an update.
        marker = f'"id":"{incident_id}"'
        for message in turn.live.history[: turn.base_len]:
            if message.get("role") == "tool" and marker in str(message.get("content") or ""):
                return False
        return True

    @classmethod
    def _tool_result_summary(cls, turn: ActiveTurn) -> str:
        """Build one short deterministic spoken sentence from completed tool results."""

        clauses: list[str] = []
        for name, envelope in cls._tool_outcomes(turn):
            if not envelope.get("ok"):
                continue
            result = envelope.get("result")
            if not isinstance(result, dict):
                continue
            service_name = result.get("service_name")
            incident_id = result.get("id")

            if name == "escalate_to_human":
                clauses.append("escalated the call to a human engineer")
            elif name == "run_service_diagnostic":
                if service_name:
                    clauses.append(f"diagnosed {service_name}")
            elif name == "create_or_update_incident":
                if incident_id and result.get("severity"):
                    if result.get("status") == "resolved":
                        clauses.append(f"resolved {incident_id}")
                    elif cls._incident_was_opened(turn, result):
                        clauses.append(f"opened {incident_id}")
                    else:
                        clauses.append(f"updated {incident_id}")
            elif name == "send_sms_summary":
                if result.get("provider_message_sid"):
                    clauses.append("sent the SMS summary")
            elif name == "rollback_service":
                if result.get("rolled_back") and service_name:
                    clauses.append(f"rolled back {service_name}")
                elif service_name and result.get("status"):
                    clauses.append(f"confirmed {service_name} is {result['status']}")
            elif service_name and result.get("status") and "latency_ms" in result:
                clauses.append(f"{service_name} is {result['status']}")
            elif incident_id and result.get("severity"):
                clauses.append(f"{incident_id} is {result.get('status') or 'open'}")
            elif result.get("provider_message_sid"):
                clauses.append("the SMS summary is sent")

        unique = list(dict.fromkeys(clauses))
        if not unique:
            return ""
        if len(unique) == 1:
            body = unique[0]
        elif len(unique) == 2:
            body = f"{unique[0]} and {unique[1]}"
        else:
            body = ", ".join(unique[:-1]) + ", and " + unique[-1]
        return f"I {body}."

    @classmethod
    def _compact_tool_results(cls, turn: ActiveTurn) -> str:
        """Summarize this turn's tool outcomes for a small tool-free LLM request."""

        def clip(value: Any, limit: int) -> str:
            text = "" if value is None else str(value).replace("\n", " ").strip()
            return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"

        lines: list[str] = []
        for name, envelope in cls._tool_outcomes(turn):
            label = name or "tool"
            result = envelope.get("result")
            if envelope.get("ok") and isinstance(result, dict):
                if name == "run_service_diagnostic":
                    deploy = result.get("recent_deploy")
                    version = deploy.get("version") if isinstance(deploy, dict) else None
                    lines.append(
                        f"{label}: {result.get('service_name')} status={result.get('status')} "
                        f"latency_ms={result.get('latency_ms')} error_rate={result.get('error_rate')} "
                        f"version={version}"
                    )
                elif name == "create_or_update_incident":
                    action = "opened" if cls._incident_was_opened(turn, result) else "updated"
                    line = (
                        f"{label}: {action} {result.get('id')} status={result.get('status')} "
                        f"severity={result.get('severity')} service={result.get('service_name')} "
                        f"title={clip(result.get('title'), 80)} "
                        f"summary={clip(result.get('summary'), 160)}"
                    )
                    if result.get("github_issue_url"):
                        line += f" github_issue_url={result.get('github_issue_url')}"
                    lines.append(line)
                elif name == "send_sms_summary":
                    lines.append(
                        f"{label}: sent incident {result.get('incident_id')} "
                        f"to {result.get('to_number')} status={result.get('status')}"
                    )
                elif name == "rollback_service":
                    lines.append(
                        f"{label}: {result.get('service_name')} rolled_back={result.get('rolled_back')} "
                        f"status={result.get('status')} version={result.get('version')} "
                        f"confirmation_required={result.get('confirmation_required')} "
                        f"incident_id={result.get('incident_id')}"
                    )
                elif name == "escalate_to_human":
                    lines.append(
                        f"{label}: escalated incident={result.get('incident_id')} "
                        f"reason={clip(result.get('reason'), 100)} "
                        f"summary={clip(result.get('summary'), 160)}"
                    )
                else:
                    lines.append(
                        f"{label}: {clip(json.dumps(result, separators=(',', ':')), 240)}"
                    )
            else:
                error = envelope.get("error")
                if isinstance(error, dict):
                    lines.append(
                        f"{label}: error {error.get('code')}: {clip(error.get('message'), 120)}"
                    )
        return "\n".join(lines)[:1600]

    async def _collect_completion(
        self, turn: ActiveTurn, *, offer_tools: bool
    ) -> tuple[str, list[_ToolCall], int | None]:
        max_tokens = TOOL_ROUND_MAX_TOKENS if offer_tools else FINAL_SUMMARY_MAX_TOKENS
        model: str | None = None
        fallback_model = self._fallback_model()
        fallback_used = False
        short_wait_used = False

        while True:
            try:
                return await self._stream_completion(
                    turn,
                    offer_tools=offer_tools,
                    max_tokens=max_tokens,
                    model=model,
                )
            except RateLimitError as exc:
                self._log_llm_failure("completion", turn, exc, exc_info=False)
                if fallback_model and not fallback_used:
                    fallback_used = True
                    model = fallback_model
                    logger.warning(
                        "Rate limited for turn %s; retrying this round immediately on fallback model %s",
                        turn.turn_id,
                        fallback_model,
                    )
                    continue
                delay = _rate_limit_retry_after(exc)
                if (
                    not short_wait_used
                    and delay is not None
                    and delay <= SHORT_RATE_LIMIT_WAIT_SECONDS
                ):
                    short_wait_used = True
                    logger.warning(
                        "Rate limited for turn %s; waiting %.3fs once before retry",
                        turn.turn_id,
                        delay,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                logger.warning(
                    "Rate limited for turn %s; not waiting (retry_after=%s).",
                    turn.turn_id,
                    "none" if delay is None else f"{delay:.3f}s",
                )
                raise

    async def _stream_completion(
        self,
        turn: ActiveTurn,
        *,
        offer_tools: bool,
        max_tokens: int,
        model: str | None,
    ) -> tuple[str, list[_ToolCall], int | None]:
        messages = await self._build_llm_messages(turn, tools_disabled=not offer_tools)
        tools = TOOL_SCHEMAS if offer_tools else None
        tool_choice = "auto" if offer_tools else None
        iterator: AsyncIterator[LLMStreamItem] | None = None
        content_parts: list[str] = []
        pending: dict[int, dict[str, str]] = {}
        first_item = True
        ttft_ms: int | None = None
        started = time.perf_counter()

        try:
            iterator = self.llm.stream(
                messages,
                tools,
                tool_choice=tool_choice,
                max_tokens=max_tokens,
                model=model,
            )
            async with asyncio.timeout(self.guardrails.llm_timeout_seconds):
                async for item in iterator:
                    if first_item:
                        first_item = False
                        ttft_ms = max(
                            0,
                            int(round((time.perf_counter() - started) * 1000)),
                        )
                    if isinstance(item, LLMTextDelta):
                        if item.content:
                            content_parts.append(item.content)
                    elif isinstance(item, LLMToolCallDelta):
                        index = item.index if isinstance(item.index, int) and item.index >= 0 else len(pending)
                        entry = pending.setdefault(index, {"id": "", "name": "", "arguments": ""})
                        if item.id:
                            entry["id"] = item.id
                        if item.name:
                            entry["name"] += item.name
                        if item.arguments_delta:
                            entry["arguments"] += item.arguments_delta
        finally:
            if iterator is not None:
                aclose = getattr(iterator, "aclose", None)
                if aclose is not None:
                    try:
                        await aclose()
                    except (asyncio.CancelledError, Exception):
                        pass

        tool_calls: list[_ToolCall] = []
        for index in sorted(pending):
            entry = pending[index]
            tool_calls.append(
                _ToolCall(
                    id=entry["id"] or f"call_{uuid.uuid4().hex[:16]}",
                    name=entry["name"].strip(),
                    arguments=entry["arguments"],
                )
            )
        return "".join(content_parts), tool_calls, ttft_ms

    async def _execute_tool_round(
        self,
        turn: ActiveTurn,
        tool_calls: list[_ToolCall],
        runtime: ToolRuntime,
    ) -> None:
        ack = await self._maybe_ack(turn, tool_calls)
        tool_messages: list[dict[str, Any]] = []

        for tool_call in tool_calls:
            inner = asyncio.create_task(
                self._run_tool_call(turn, tool_call, runtime),
                name=f"tool-{tool_call.name or 'unknown'}-{tool_call.id[:8]}",
            )
            turn.inflight_tool = inner
            try:
                envelope = await asyncio.shield(inner)
            except asyncio.CancelledError:
                # _on_cancelled awaits or cancels this inner task and clears it.
                raise
            finally:
                if inner.done() and turn.inflight_tool is inner:
                    turn.inflight_tool = None

            tool_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": json.dumps(
                        envelope.model_dump(mode="json", exclude_none=True),
                        separators=(",", ":"),
                    ),
                }
            )

        assistant_tool_message = {
            "role": "assistant",
            "content": ack,
            "tool_calls": [
                {
                    "id": tool_call.id,
                    "type": "function",
                    "function": {
                        "name": tool_call.name,
                        "arguments": tool_call.arguments,
                    },
                }
                for tool_call in tool_calls
            ],
        }
        turn.working_messages.append(assistant_tool_message)
        turn.working_messages.extend(tool_messages)

    async def _maybe_ack(self, turn: ActiveTurn, tool_calls: list[_ToolCall]) -> str | None:
        if turn.ack_sent or turn.agent_spoke:
            return None
        recognized = {tool_call.name for tool_call in tool_calls if tool_call.name in TOOL_NAMES}
        if not recognized:
            return None

        if recognized == {"run_service_diagnostic"}:
            ack = ACK_DIAGNOSTIC
        elif recognized == {"create_or_update_incident"}:
            ack = ACK_INCIDENT
        elif recognized == {"send_sms_summary"}:
            ack = ACK_SMS
        else:
            ack = ACK_MIXED

        turn.ack_sent = True
        await self._emit_agent_sentence(turn, ack, last=False)
        return ack

    async def _run_tool_call(
        self,
        turn: ActiveTurn,
        tool_call: _ToolCall,
        runtime: ToolRuntime,
    ) -> ToolEnvelope:
        arguments = _arguments_object(tool_call.arguments)
        started = time.perf_counter()
        await self.state.broadcast(
            "tool.started",
            ToolStartedData(
                call_id=turn.live.call_id,
                turn_id=turn.turn_id,
                tool_call_id=tool_call.id,
                name=tool_call.name,
                arguments=arguments,
            ),
        )

        if turn.tool_call_count >= self.guardrails.max_tool_calls_per_turn:
            envelope = ToolEnvelope(
                ok=False,
                error=ToolError(
                    code="tool_limit_exceeded",
                    message="Tool call limit reached for this turn.",
                ),
            )
        else:
            turn.tool_call_count += 1
            envelope = await dispatch_tool(tool_call.name, tool_call.arguments, runtime)
        duration_ms = max(0, int(round((time.perf_counter() - started) * 1000)))

        await self.state.broadcast(
            "tool.completed",
            ToolCompletedData(
                call_id=turn.live.call_id,
                turn_id=turn.turn_id,
                tool_call_id=tool_call.id,
                name=tool_call.name,
                ok=envelope.ok,
                result=envelope.result,
                error=envelope.error,
                duration_ms=duration_ms,
            ),
        )
        return envelope

    # ----- speech emission and history --------------------------------------

    async def _emit_agent_sentence(
        self,
        turn: ActiveTurn,
        sentence: str,
        *,
        last: bool,
        llm_ttft_ms: int | None = None,
    ) -> None:
        if turn.interrupted:
            raise asyncio.CancelledError
        await turn.relay.send_text(sentence, last)
        turn.spoken_text = f"{turn.spoken_text} {sentence}".strip()
        turn.sentences_spoken += 1
        turn.agent_spoke = True
        if last:
            turn.last_sent = True

        if not turn.live_message_added:
            turn.live.history.append({"role": "assistant", "content": ""})
            turn.live_message_added = True
            turn.live_message_index = len(turn.live.history) - 1
        if turn.live_message_index >= 0:
            turn.live.history[turn.live_message_index]["content"] = turn.spoken_text

        await self.state.broadcast(
            "transcript.chunk",
            TranscriptChunkData(
                call_id=turn.live.call_id,
                turn_id=turn.turn_id,
                role="agent",
                text=sentence,
                final=last,
                interrupted=False,
                llm_ttft_ms=llm_ttft_ms,
            ),
        )

    async def _speak_final(
        self, turn: ActiveTurn, content: str, *, llm_ttft_ms: int | None = None
    ) -> str | None:
        sentences = split_spoken_sentences(_collapse_repeated_text(content))
        remaining = self.guardrails.max_spoken_sentences - turn.sentences_spoken
        if not sentences or remaining <= 0:
            return None
        selected: list[str] = []
        seen: set[str] = set()
        for sentence in sentences:
            key = re.sub(r"[^a-z0-9]+", " ", sentence.lower()).strip()
            if not key or key in seen:
                continue
            seen.add(key)
            selected.append(sentence)
            if len(selected) >= remaining:
                break
        if not selected:
            return None
        for index, sentence in enumerate(selected):
            await self._emit_agent_sentence(
                turn,
                sentence,
                last=(index == len(selected) - 1),
                llm_ttft_ms=llm_ttft_ms,
            )
        return " ".join(selected)

    @staticmethod
    def _has_failed_tool(turn: ActiveTurn) -> bool:
        for message in turn.working_messages:
            if message.get("role") != "tool":
                continue
            try:
                envelope = json.loads(message.get("content") or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(envelope, dict) and envelope.get("ok") is False:
                return True
        return False

    async def _send_fallback(self, turn: ActiveTurn, message: str = FALLBACK_MESSAGE) -> None:
        if turn.last_sent or turn.finished:
            return
        await self._emit_agent_sentence(turn, message, last=True)
        self._commit_turn(turn, assistant_final=message)

    def _commit_turn(
        self,
        turn: ActiveTurn,
        *,
        assistant_final: str,
        working_messages: list[dict[str, Any]] | None = None,
    ) -> None:
        live = turn.live
        del live.history[turn.base_len + 1 :]
        live.history.extend(turn.working_messages if working_messages is None else working_messages)
        live.history.append({"role": "assistant", "content": assistant_final})

    # ----- prompt construction ----------------------------------------------

    async def _build_llm_messages(
        self, turn: ActiveTurn, *, tools_disabled: bool = False
    ) -> list[dict[str, Any]]:
        compact_results = self._compact_tool_results(turn) if tools_disabled else ""
        if tools_disabled and compact_results:
            # Final post-tool summary call: compact prompt + current request + digest,
            # instead of replaying the full prompt and conversation history.
            request_text = ""
            if 0 <= turn.base_len < len(turn.live.history):
                current = turn.live.history[turn.base_len]
                if current.get("role") == "user":
                    request_text = str(current.get("content") or "")
            system_content = f"{TOOL_FREE_SYSTEM_PROMPT}\n\nCompleted tool results:\n{compact_results}"
            return [
                {"role": "system", "content": system_content},
                {"role": "user", "content": request_text},
            ]

        system_prompt = await self._build_system_prompt(turn.live)
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for message in turn.live.history[: turn.base_len + 1]:
            messages.append(copy.deepcopy(message))
        for message in turn.working_messages:
            messages.append(copy.deepcopy(message))
        if tools_disabled:
            # Pre-tool recovery keeps caller memory and history; only tool calls are off.
            messages.append({"role": "system", "content": TOOL_FREE_SYSTEM_PROMPT})
        return messages

    async def _build_system_prompt(self, live: LiveCall) -> str:
        incidents = await self.state.list_incidents()
        lines = [
            f"{incident.id} | {incident.service_name} | {incident.severity} | "
            f"{incident.status} | {incident.title[:60]}"
            for incident in incidents[:5]
        ]
        incidents_text = "\n".join(lines) if lines else "None."
        caller_number = live.caller_number or "unknown"
        service_names = ", ".join(KNOWN_SERVICE_NAMES)
        caller_memory = _format_caller_memory(live.caller_memory)
        services = await self.state.list_services()
        faulted_services = [service for service in services if service.status != "healthy"]
        if faulted_services:
            services_text = (
                "\n".join(
                    f"{service.service_name} | {service.status} | {service.version} | "
                    f"{service.latency_ms} ms | {service.error_rate * 100:.1f}% errors"
                    for service in faulted_services
                )
                + "\nAll other services are healthy."
            )
        else:
            services_text = "All services are healthy."

        return f"""You are SignalRoom, a calm voice incident and operations commander on a live phone call.

SPOKEN REPLY FORMAT (read by TTS):
- Max 2 short sentences (~20 words each). Final answer after a tool call is 1 sentence; the server already acknowledged.
- Plain spoken English only: no markdown, lists, code, URLs, emojis, or raw symbols.
- Say API as A P I, SMS as S M S, SEV1 as severity one, P95 as P ninety five, INC-001 as incident one, ms as milliseconds, % as percent.
- To use a tool, emit only the tool call with no spoken preamble.

TOOL ARGUMENT FORMAT (stored, not read aloud):
- Use compact engineering notation in arguments: 3,120 ms, 81.2%, v5.2, INC-001, SEV2, auth-api. Never write numbers, units, versions, or IDs as words.

TOOL RULES:
- run_service_diagnostic: use for live health. Never invent status, latency, error rate, or deploy data.
- Services (exact lowercase): {service_names}. If a name is unknown, say so briefly and offer a known service.
- create_or_update_incident: open or update the service's active incident. Use only incident IDs from tools or Active incidents.
- rollback_service: only for a faulted service. Call confirmed=false first, ask the caller to press 1 to confirm or 2 to cancel (or get spoken approval); call confirmed=true only after approval. After rollback, say the service is healthy.
- send_sms_summary: only with an existing incident ID, when the caller asks you to text them, using plain text. Caller number: {caller_number}; ask for E.164 if unknown. Include the incident's github_issue_url exactly in the SMS text when present. Never speak a URL aloud.
- escalate_to_human: use when the caller asks for a human, is frustrated or angry, or asks for anything outside diagnostics, incidents, rollback, and SMS. Give a short reason, optional incident_id, and concise summary; then say a human will follow up. Hand off; never end the call yourself.
- On a tool failure, explain briefly in one sentence; do not loop retries.
- If CALLER MEMORY shows open incidents, greet the caller as returning and mention their open incident first.

CONTEXT:
Call: {live.call_id} ({live.direction}), caller: {caller_number}, now: {iso_z(utcnow())}
{caller_memory}
Live service states:
{services_text}
Active and recent incidents:
{incidents_text}
"""


def _clip_text(value: str | None, limit: int) -> str:
    text = (value or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _format_caller_memory(memory: CallerMemory | None) -> str:
    if memory is None or memory.caller_number is None:
        return "CALLER MEMORY:\n- No caller history."
    if memory.prior_call_count <= 0 and not memory.open_incidents:
        return (
            "CALLER MEMORY:\n"
            f"- First-time caller ({memory.caller_number}). No prior calls or open incidents."
        )
    lines = ["CALLER MEMORY:"]
    if memory.prior_call_count > 0:
        lines.append(f"- Returning caller: yes. Prior calls: {memory.prior_call_count}.")
    else:
        lines.append("- Returning caller: no.")
    if memory.last_summary:
        lines.append(f"- Last call summary: {_clip_text(memory.last_summary, 120)}")
    if memory.open_incidents:
        for incident in memory.open_incidents[:3]:
            lines.append(
                f"- Open: {incident.id} | {incident.service_name} | {incident.severity} | "
                f"{incident.status} | {_clip_text(incident.title, 60)}"
            )
        first = memory.open_incidents[0]
        lines.append(
            "- Greet this returning caller briefly and mention their open incident first. "
            f'Example: "Welcome back. Incident {first.id} on {first.service_name} is still open."'
        )
    else:
        lines.append("- Open incidents: none.")
    return "\n".join(lines)


def _rate_limit_retry_after(exc: BaseException) -> float | None:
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


def _is_tool_use_failure(exc: BaseException) -> bool:
    if isinstance(exc, BadRequestError):
        return True
    if getattr(exc, "code", None) == "tool_use_failed":
        return True
    return "tool_use_failed" in str(exc)


def _arguments_object(raw: str | dict[str, Any] | Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}
