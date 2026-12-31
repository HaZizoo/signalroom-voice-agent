"""Async-safe application state: live sessions, rate limits, and dashboard fan-out."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from app.clock import iso_z, parse_iso, utcnow
from app.config import GuardrailSettings
from app.db import CallerMemory, CallerProfile
from app.languages import DEFAULT_LANGUAGE
from app.models import (
    CallRecord,
    CreateOrUpdateIncidentArgs,
    DashboardEventType,
    Escalation,
    Incident,
    ServiceState,
    SmsLogEntryData,
    SmsReceivedData,
    SmsUpdatedData,
    SnapshotData,
)
from app.repositories import (
    CallerMemoryRepository,
    CallRepository,
    Database,
    EscalationRepository,
    IncidentRepository,
    ServiceRepository,
    jsonable,
    seed_services,
)
from app.services_registry import SERVICE_SEEDS, ServiceSeed
from app.ws_hub import ConnectionManager

logger = logging.getLogger(__name__)

__all__ = [
    "AppState",
    "ConnectionManager",
    "LiveCall",
    "SERVICE_SEEDS",
    "ServiceSeed",
    "SessionStore",
    "iso_z",
    "jsonable",
    "parse_iso",
    "utcnow",
]

_MAX_SMS_LOG = 100

# Lightweight abuse controls for minting browser Voice SDK tokens.
_VOICE_TOKEN_WINDOW_SECONDS = 60.0
_VOICE_TOKEN_PER_IP_LIMIT = 10
_VOICE_TOKEN_GLOBAL_LIMIT = 60


# ---------------------------------------------------------------------------
# Live call sessions (in-memory, keyed by Twilio callSid)
# ---------------------------------------------------------------------------


@dataclass
class LiveCall:
    call: CallRecord
    history: list[dict[str, Any]] = field(default_factory=list)
    active_turn: Any | None = None
    timer_task: asyncio.Task[Any] | None = None
    close_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    ended: bool = False
    session_id: str | None = None
    caller_memory: CallerMemory | None = None
    silence_task: asyncio.Task[Any] | None = None
    silence_started_at: float | None = None
    silence_prompted: bool = False
    silence_closing: bool = False
    connection_generation: int = 0
    memory_recorded: bool = False
    active_language: str = DEFAULT_LANGUAGE

    @property
    def call_id(self) -> str:
        return self.call.id

    @property
    def provider_call_sid(self) -> str:
        return self.call.provider_call_sid

    @property
    def direction(self) -> str:
        return self.call.direction

    @property
    def caller_number(self) -> str | None:
        if self.call.direction == "inbound":
            return self.call.from_number
        return self.call.to_number


class SessionStore:
    """Lock-protected store of live calls, keyed by provider `callSid`."""

    def __init__(self) -> None:
        self._sessions: dict[str, LiveCall] = {}
        self._lock = asyncio.Lock()

    async def create_or_get(self, call: CallRecord) -> LiveCall:
        async with self._lock:
            live = self._sessions.get(call.provider_call_sid)
            if live is None:
                live = LiveCall(call=call)
                self._sessions[call.provider_call_sid] = live
            else:
                live.call = call
            return live

    async def get(self, call_sid: str) -> LiveCall | None:
        async with self._lock:
            return self._sessions.get(call_sid)

    async def remove(self, call_sid: str) -> LiveCall | None:
        async with self._lock:
            return self._sessions.pop(call_sid, None)

    async def remove_if(self, call_sid: str, live: LiveCall) -> LiveCall | None:
        """Remove a session only when it is still the same live call object."""

        async with self._lock:
            current = self._sessions.get(call_sid)
            if current is live:
                return self._sessions.pop(call_sid, None)
            return None

    async def all(self) -> list[LiveCall]:
        async with self._lock:
            return list(self._sessions.values())


# ---------------------------------------------------------------------------
# Application state
# ---------------------------------------------------------------------------


class AppState:
    def __init__(
        self,
        db_path: Any,
        guardrails: GuardrailSettings,
        *,
        github: Any | None = None,
        reconnect_grace_seconds: float = 300.0,
        escalation_phone_number: str | None = None,
    ) -> None:
        self.db = Database(db_path)
        self.db_path = self.db.db_path
        self.guardrails = guardrails
        self.github = github
        self.escalation_phone_number = escalation_phone_number or None
        self.calls = CallRepository(self.db)
        self.incidents = IncidentRepository(self.db)
        self.services = ServiceRepository(self.db)
        self.caller_memory = CallerMemoryRepository(self.db)
        self.escalations = EscalationRepository(self.db)
        self.sessions = SessionStore()
        self.dashboard = ConnectionManager()
        self.reconnect_grace_seconds = max(0.0, float(reconnect_grace_seconds))
        self._db_lock = self.db.lock
        self._rate_lock = asyncio.Lock()
        self._rate_buckets: dict[str, deque[float]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._pending_rollbacks: dict[str, str] = {}
        self._reconnect_grace_tasks: dict[str, asyncio.Task[Any]] = {}
        self._sms_log: deque[SmsLogEntryData] = deque(maxlen=_MAX_SMS_LOG)
        self._sms_log_lock = asyncio.Lock()
        self.db.initialize(seed_callback=seed_services)

    # ----- live service fault registry --------------------------------------

    async def list_services(self) -> list[ServiceState]:
        return await self.services.list()

    async def get_service(self, service_name: str) -> ServiceState | None:
        return await self.services.get(service_name)

    async def trigger_service_fault(
        self, service_name: str, fault_type: str = "outage"
    ) -> ServiceState | None:
        return await self.services.trigger_fault(service_name, fault_type)

    async def rollback_service(self, service_name: str) -> ServiceState | None:
        return await self.services.rollback(service_name)

    def set_pending_rollback(self, call_id: str, service_name: str) -> None:
        self._pending_rollbacks[call_id] = service_name

    def get_pending_rollback(self, call_id: str) -> str | None:
        return self._pending_rollbacks.get(call_id)

    def clear_pending_rollback(self, call_id: str) -> None:
        self._pending_rollbacks.pop(call_id, None)

    # ----- reconnect grace window -------------------------------------------

    def park_session_for_reconnect(self, live: LiveCall) -> None:
        """Keep a dropped call's session and pending rollback for a grace window."""

        call_sid = live.provider_call_sid
        previous = self._reconnect_grace_tasks.pop(call_sid, None)
        if previous is not None and not previous.done() and previous is not asyncio.current_task():
            previous.cancel()

        async def _expire() -> None:
            try:
                await asyncio.sleep(self.reconnect_grace_seconds)
            except asyncio.CancelledError:
                return
            removed = await self.sessions.remove_if(call_sid, live)
            if removed is not None:
                self.clear_pending_rollback(live.call_id)
                logger.info("Reconnect grace expired for call %s", call_sid)

        task = asyncio.create_task(_expire(), name=f"reconnect-grace-{call_sid[-6:]}")
        self._reconnect_grace_tasks[call_sid] = task
        self.track_task(task)

    def cancel_reconnect_grace(self, call_sid: str) -> bool:
        """Cancel a scheduled grace expiry. Returns True when one was pending."""

        task = self._reconnect_grace_tasks.pop(call_sid, None)
        if task is None:
            return False
        if not task.done() and task is not asyncio.current_task():
            task.cancel()
        return True

    # ----- calls -------------------------------------------------------------

    async def create_call(self, **kwargs: Any) -> CallRecord:
        return await self.calls.create(**kwargs)

    async def get_call_by_sid(self, provider_call_sid: str) -> CallRecord | None:
        return await self.calls.get_by_sid(provider_call_sid)

    async def get_call_by_id(self, call_id: str) -> CallRecord | None:
        return await self.calls.get_by_id(call_id)

    async def update_call(self, provider_call_sid: str, **changes: Any) -> CallRecord | None:
        return await self.calls.update(provider_call_sid, **changes)

    async def setup_voice_call(self, **kwargs: Any) -> CallRecord:
        return await self.calls.setup_voice_call(**kwargs)

    async def list_calls(self, limit: int = 100) -> list[CallRecord]:
        return await self.calls.list(limit)

    # ----- incidents ---------------------------------------------------------

    async def get_incident(self, incident_id: str) -> Incident | None:
        return await self.incidents.get(incident_id)

    async def list_incidents(self) -> list[Incident]:
        return await self.incidents.list()

    async def get_active_incident(self, service_name: str) -> Incident | None:
        return await self.incidents.get_active(service_name)

    async def upsert_incident(
        self,
        args: CreateOrUpdateIncidentArgs,
        *,
        caller_number: str | None = None,
    ) -> Incident | None:
        return await self.incidents.upsert(args, caller_number=caller_number)

    async def set_incident_github(
        self,
        incident_id: str,
        *,
        url: str | None,
        number: int | None,
    ) -> Incident | None:
        return await self.incidents.set_github(incident_id, url=url, number=number)

    # ----- escalations -------------------------------------------------------

    async def create_escalation(self, **kwargs: Any) -> Escalation:
        return await self.escalations.create(**kwargs)

    async def list_escalations(self, limit: int = 100) -> list[Escalation]:
        return await self.escalations.list(limit)

    # ----- caller memory -----------------------------------------------------

    async def get_caller_memory(self, caller_number: str | None) -> CallerMemory:
        return await self.caller_memory.get_memory(caller_number)

    async def latest_incident_for_caller(self, caller_number: str | None) -> Incident | None:
        return await self.caller_memory.latest_incident_for_caller(caller_number)

    async def latest_open_incident_for_caller(
        self, caller_number: str | None
    ) -> Incident | None:
        return await self.caller_memory.latest_open_incident_for_caller(caller_number)

    async def list_open_incidents_for_caller(
        self, caller_number: str | None
    ) -> list[Incident]:
        return await self.caller_memory.list_open_incidents_for_caller(caller_number)

    async def record_call_memory(
        self,
        caller_number: str | None,
        *,
        summary: str,
        incident_id: str | None = None,
        increment: bool = True,
    ) -> CallerProfile | None:
        return await self.caller_memory.record_call_memory(
            caller_number,
            summary=summary,
            incident_id=incident_id,
            increment=increment,
        )

    # ----- outbound rate limits ---------------------------------------------

    async def _check_window(self, key: str, limit: int, window: float) -> tuple[bool, int]:
        now = time.monotonic()
        bucket = self._rate_buckets.setdefault(key, deque())
        cutoff = now - window
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, math.ceil(bucket[0] + window - now))
            return False, retry_after
        return True, 0

    async def check_outbound_rate_limit(self, to_number: str) -> tuple[bool, int]:
        """Per-number sliding window. Records an accepted attempt."""

        window = self.guardrails.outbound_rate_window_seconds
        async with self._rate_lock:
            allowed, retry_after = await self._check_window(
                to_number, self.guardrails.outbound_rate_limit, window
            )
            if not allowed:
                return False, retry_after
            self._rate_buckets[to_number].append(time.monotonic())
            return True, 0

    async def check_outbound_global_rate_limit(self, *, record: bool = True) -> tuple[bool, int]:
        """Global outbound sliding window across every destination number."""

        window = 60.0
        async with self._rate_lock:
            allowed, retry_after = await self._check_window(
                "__outbound_global__", self.guardrails.outbound_global_rpm, window
            )
            if not allowed:
                return False, retry_after
            if record:
                self._rate_buckets["__outbound_global__"].append(time.monotonic())
            return True, 0

    async def check_voice_token_rate_limit(self, client_key: str) -> tuple[bool, int]:
        """Per-IP and global sliding window for POST /api/voice/token."""

        ip_key = f"__voice_token_ip__:{client_key or 'unknown'}"
        global_key = "__voice_token_global__"
        async with self._rate_lock:
            allowed, retry_after = await self._check_window(
                ip_key, _VOICE_TOKEN_PER_IP_LIMIT, _VOICE_TOKEN_WINDOW_SECONDS
            )
            if not allowed:
                return False, retry_after
            allowed, retry_after = await self._check_window(
                global_key, _VOICE_TOKEN_GLOBAL_LIMIT, _VOICE_TOKEN_WINDOW_SECONDS
            )
            if not allowed:
                return False, retry_after
            now = time.monotonic()
            self._rate_buckets[ip_key].append(now)
            self._rate_buckets[global_key].append(now)
            return True, 0

    async def outbound_calls_today(self) -> int:
        midnight = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        return await self.calls.count_outbound_since(
            iso_z(midnight - timedelta(seconds=0))
        )

    # ----- dashboard helpers -------------------------------------------------

    async def broadcast(self, event_type: DashboardEventType, data: Any) -> None:
        if isinstance(data, SmsUpdatedData):
            await self._remember_sms("sent", data)
        elif isinstance(data, SmsReceivedData):
            await self._remember_sms("received", data)
        await self.dashboard.broadcast(event_type, data)

    async def _remember_sms(self, kind: str, data: SmsUpdatedData | SmsReceivedData) -> None:
        entry = SmsLogEntryData(kind=kind, sms=data)  # type: ignore[arg-type]
        async with self._sms_log_lock:
            self._sms_log.appendleft(entry)

    async def snapshot(
        self,
        *,
        twilio_mock_mode: bool,
        browser_call_enabled: bool = False,
        browser_call_reason: str | None = None,
    ) -> SnapshotData:
        calls = await self.list_calls(100)
        live_languages = {
            live.provider_call_sid: live.active_language
            for live in await self.sessions.all()
        }
        if live_languages:
            calls = [
                call.model_copy(
                    update={
                        "language": live_languages.get(
                            call.provider_call_sid, call.language
                        )
                    }
                )
                for call in calls
            ]
        incidents = await self.list_incidents()
        services = await self.list_services()
        escalations = await self.list_escalations(100)
        async with self._sms_log_lock:
            sms_log = list(self._sms_log)
        return SnapshotData(
            calls=calls,
            incidents=incidents,
            services=services,
            twilio_mock_mode=twilio_mock_mode,
            browser_call_enabled=browser_call_enabled,
            browser_call_reason=browser_call_reason,
            escalations=escalations,
            sms_log=sms_log,
        )

    # ----- background tasks and shutdown ------------------------------------

    def track_task(self, task: asyncio.Task[Any]) -> None:
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def shutdown(self) -> None:
        tasks: set[asyncio.Task[Any]] = {task for task in self._background_tasks if not task.done()}
        for live in await self.sessions.all():
            if live.timer_task is not None and not live.timer_task.done():
                live.timer_task.cancel()
                tasks.add(live.timer_task)
            if live.silence_task is not None and not live.silence_task.done():
                live.silence_task.cancel()
                tasks.add(live.silence_task)
            turn = live.active_turn
            turn_task = getattr(turn, "task", None) if turn is not None else None
            if turn_task is not None and not turn_task.done():
                turn_task.cancel()
                tasks.add(turn_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.dashboard.close_all()
