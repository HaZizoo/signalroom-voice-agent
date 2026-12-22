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

from openai import AsyncOpenAI, BadRequestError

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
    ) -> AsyncIterator[LLMStreamItem]: ...


class OpenAILLMClient:
    """Thin async streaming adapter around any OpenAI-compatible chat endpoint."""

    def __init__(self, settings: Settings, guardrails: GuardrailSettings) -> None:
        self._client = AsyncOpenAI(
            api_key=settings.openai_api_key.get_secret_value(),
            base_url=settings.llm_base_url,
            timeout=guardrails.llm_timeout_seconds,
            max_retries=0,
        )
        self.model = settings.llm_model

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        tool_choice: str | None = None,
    ) -> AsyncIterator[LLMStreamItem]:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": True,
        }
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
    ) -> None:
        self.state = state
        self.gateway = gateway
        self.llm = llm
        self.guardrails = guardrails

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
    def _log_llm_failure(stage: str, turn: ActiveTurn, exc: BaseException) -> None:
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
            exc_info=True,
        )

    async def _recover_without_tools(self, turn: ActiveTurn) -> bool:
        """Retry a completion without tools after a provider tool-use error."""

        content = ""
        ttft_ms: int | None = None
        try:
            content, _, ttft_ms = await self._collect_completion(turn, offer_tools=False)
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
        final_spoken = await self._speak_final(turn, summary, llm_ttft_ms=None)
        if not final_spoken:
            return False
        self._commit_turn(turn, assistant_final=final_spoken)
        return True

    @staticmethod
    def _tool_result_summary(turn: ActiveTurn) -> str:
        """Build one short deterministic spoken sentence from completed tool results."""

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

        clauses: list[str] = []
        for message in turn.working_messages:
            if message.get("role") != "tool":
                continue
            try:
                envelope = json.loads(message.get("content") or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(envelope, dict) or not envelope.get("ok"):
                continue
            result = envelope.get("result")
            if not isinstance(result, dict):
                continue

            call_id = message.get("tool_call_id")
            name = tool_names.get(call_id) if isinstance(call_id, str) else None
            service_name = result.get("service_name")
            incident_id = result.get("id")
            if name is None:
                if result.get("provider_message_sid"):
                    name = "send_sms_summary"
                elif "rolled_back" in result:
                    name = "rollback_service"
                elif incident_id and result.get("severity"):
                    name = "create_or_update_incident"
                elif service_name and "latency_ms" in result:
                    name = "run_service_diagnostic"

            if name == "escalate_to_human":
                clauses.append("escalated the call to a human engineer")
            elif name == "run_service_diagnostic":
                if service_name:
                    clauses.append(f"diagnosed {service_name}")
            elif name == "create_or_update_incident":
                if incident_id and result.get("severity"):
                    if result.get("status") == "resolved":
                        clauses.append(f"resolved {incident_id}")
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

    async def _collect_completion(
        self, turn: ActiveTurn, *, offer_tools: bool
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
            iterator = self.llm.stream(messages, tools, tool_choice=tool_choice)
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
        system_prompt = await self._build_system_prompt(turn.live)
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for message in turn.live.history[: turn.base_len + 1]:
            messages.append(copy.deepcopy(message))
        for message in turn.working_messages:
            messages.append(copy.deepcopy(message))
        if tools_disabled:
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "Tool calls are disabled for this reply. Do not call any tools. "
                        "Give one short spoken summary of what you know or what the tools "
                        "returned, in plain spoken English."
                    ),
                }
            )
        return messages

    async def _build_system_prompt(self, live: LiveCall) -> str:
        incidents = await self.state.list_incidents()
        lines: list[str] = []
        if incidents:
            for incident in incidents[:10]:
                lines.append(
                    f"{incident.id} | {incident.service_name} | {incident.severity} | "
                    f"{incident.status} | {incident.title}"
                )
        incidents_text = "\n".join(lines) if lines else "None."
        caller_number = live.caller_number or "unknown"
        service_names = ", ".join(KNOWN_SERVICE_NAMES)
        caller_memory = _format_caller_memory(live.caller_memory)
        services = await self.state.list_services()
        if services:
            services_text = "\n".join(
                f"{service.service_name} | {service.status} | {service.version} | "
                f"{service.latency_ms} ms | {service.error_rate * 100:.1f}% errors"
                for service in services
            )
        else:
            services_text = "None."

        return f"""You are SignalRoom, a calm voice incident and operations commander on a live phone call.

SPOKEN REPLY FORMAT (read by TTS):
- Reply in at most two short sentences, ideally 20 words or fewer each.
- If you use a tool, your final answer must be one sentence, because the server has already sent a short acknowledgment.
- Return only plain spoken English. Never use markdown, asterisks, bullets, numbered lists, code blocks, URLs, or emojis.
- Spell out acronyms and symbols that are hard for TTS to read: API as A P I, SMS as S M S, SEV1 as severity one, P95 as P ninety five, INC-001 as incident one, ms as milliseconds, % as percent.
- When you need a tool, emit only the tool call with no spoken preamble. The server sends the acknowledgment before running it.

TOOL ARGUMENT FORMAT (stored as text, not read by TTS):
- In tool arguments, write compact engineering notation with digits and symbols, not spelled-out words. This applies to incident title and summary and to the SMS message.
- Use forms like 3,120 ms, 81.2%, v5.2, INC-001, SEV2, and auth-api.
- Never write numbers, units, versions, or IDs as words in tool arguments. For example, do not write "three thousand one hundred twenty milliseconds" or "eighty one point two percent".
- Keep the TTS rules above for the spoken reply only. Spoken replies must not use raw symbols or digits that are hard to hear.

TOOL RULES:
- Use run_service_diagnostic for live service health. Never invent status, latency, error rate, or deploy details.
- Use exact lowercase service names from this list: {service_names}. If a name is not recognized, say so briefly and offer a known service.
- Use create_or_update_incident to open or update the service's active incident. Use only incident IDs returned by tools or shown under Active incidents.
- Use rollback_service only for a faulted service. First call it with confirmed=false, then tell the caller to press 1 to confirm or 2 to cancel, or ask for spoken approval. Only call rollback_service with confirmed=true after the caller approves. After a rollback, tell the caller the service is healthy again.
- Use send_sms_summary only with an existing incident ID and a plain-text message. The caller number for SMS is {caller_number}. Use it when the caller says "text me" or "send me a summary". If it is unknown, ask for an E.164 number. When an incident has a github_issue_url, include that exact link in the SMS message text. Never speak a URL aloud.
- Use escalate_to_human when the caller asks for a human engineer, expresses frustration or anger, or asks for something outside diagnostics, incidents, rollback, and SMS. Give a short reason, the optional incident_id, and a concise summary. After the handoff, tell the caller a human will follow up. Hand off, never hang up: never end the call yourself.
- If a tool fails, explain the failure in one short sentence and do not retry the same failing call in a loop.
- If CALLER MEMORY shows open incidents for a returning caller, greet them as returning and mention their open incident first.

SYSTEM CONTEXT:
Call ID: {live.call_id}
Call direction: {live.direction}
Caller number for SMS: {caller_number}
Current UTC time: {iso_z(utcnow())}
{caller_memory}
Live service states:
{services_text}
Active and recent incidents:
{incidents_text}
"""


def _format_caller_memory(memory: CallerMemory | None) -> str:
    if memory is None or memory.caller_number is None:
        return "CALLER MEMORY:\n- No caller history is available."
    if memory.prior_call_count <= 0 and not memory.open_incidents:
        return (
            "CALLER MEMORY:\n"
            f"- First-time caller ({memory.caller_number}). No prior calls or open incidents."
        )
    lines = ["CALLER MEMORY:", f"- Caller number: {memory.caller_number}"]
    if memory.prior_call_count > 0:
        last_at = iso_z(memory.last_call_at) if memory.last_call_at else "unknown"
        lines.append(
            f"- Returning caller: yes. Prior calls: {memory.prior_call_count}. Last call: {last_at}."
        )
    else:
        lines.append("- Returning caller: no. This is the first call from this number.")
    if memory.last_summary:
        lines.append(f"- Last call summary: {memory.last_summary}")
    if memory.open_incidents:
        lines.append("- Open incidents for this caller:")
        for incident in memory.open_incidents[:5]:
            lines.append(
                f"  {incident.id} | {incident.service_name} | {incident.severity} | "
                f"{incident.status} | {incident.title}"
            )
        lines.append(
            "- Greet this returning caller briefly and reference their open incident first. Example: "
            '"Welcome back. Incident INC-001 on payments-worker is still open. '
            'Do you want a status check or should I resolve it?"'
        )
    else:
        lines.append("- Open incidents for this caller: none.")
    return "\n".join(lines)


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
