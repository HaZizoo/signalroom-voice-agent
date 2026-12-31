"""Strict Pydantic v2 contracts for HTTP, tools, ConversationRelay, and dashboard events."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.languages import DEFAULT_LANGUAGE, LANGUAGE_TAG_PATTERN

# ---------------------------------------------------------------------------
# Shared constraints and enums
# ---------------------------------------------------------------------------

E164_PATTERN = r"^\+[1-9][0-9]{7,14}$"
# SMS log entries may target a browser Voice SDK identity (never dialed over PSTN).
SMS_DESTINATION_PATTERN = r"^(?:\+[1-9][0-9]{7,14}|client:[A-Za-z0-9_-]{1,58})$"
SERVICE_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{1,62}$"
INCIDENT_ID_PATTERN = r"^INC-[0-9]{3,}$"

Severity = Literal["sev1", "sev2", "sev3", "sev4"]
IncidentStatus = Literal["open", "investigating", "identified", "monitoring", "resolved"]
CallDirection = Literal["inbound", "outbound"]
CallMode = Literal["twilio", "mock"]
CallStatus = Literal["queued", "in_progress", "completed", "failed"]
EndReason = Literal["hangup", "max_duration", "silence_timeout", "mock_complete", "ws_error"]
CheckType = Literal["health", "latency", "errors", "deploy", "all"]
DiagnosticStatus = Literal["healthy", "degraded", "outage", "unknown"]
DeployStatus = Literal["succeeded", "failed", "in_progress"]
FaultType = Literal["outage", "degraded"]

# Exact spoken constants from SPEC section 7.1.
WELCOME_GREETING = "SignalRoom here. Tell me what is happening."
ACK_DIAGNOSTIC = "Checking that now."
ACK_INCIDENT = "Updating the incident now."
ACK_SMS = "Sending that message now."
ACK_MIXED = "Working on that now."
FALLBACK_MESSAGE = "Sorry, I cannot reach the assistant right now, so please try again."
FALLBACK_TIMEOUT_MESSAGE = "Sorry, the assistant is taking too long to answer, so please try again."
FALLBACK_TOOL_MESSAGE = "Sorry, a tool failed while I was checking, so please try again."
MAX_DURATION_MESSAGE = "The four minute call limit is reached, so goodbye."
SILENCE_CHECK_IN = (
    "Are you still there? Take your time. I'm standing by whenever you're ready."
)
SILENCE_HANGUP_MESSAGE = "I did not hear from you, so I am ending this call now. Goodbye."


class StrictInput(BaseModel):
    """Base for API and tool inputs: reject extra keys, coerce nothing, trim strings."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class StrictOutput(BaseModel):
    """Base for API, tool, and dashboard outputs."""

    model_config = ConfigDict(extra="forbid", strict=True)


# ---------------------------------------------------------------------------
# Core API models
# ---------------------------------------------------------------------------


class Incident(StrictOutput):
    id: str = Field(pattern=INCIDENT_ID_PATTERN)
    title: str = Field(min_length=3, max_length=120)
    severity: Severity
    service_name: str = Field(pattern=SERVICE_NAME_PATTERN)
    summary: str = Field(min_length=5, max_length=1000)
    status: IncidentStatus
    created_at: datetime
    updated_at: datetime
    github_issue_url: str | None = Field(default=None, max_length=500)
    github_issue_number: int | None = Field(default=None, ge=1)


class ServiceState(StrictOutput):
    service_name: str = Field(pattern=SERVICE_NAME_PATTERN)
    status: DiagnosticStatus
    latency_ms: int = Field(ge=0)
    error_rate: float = Field(ge=0.0, le=1.0)
    version: str = Field(min_length=1)
    healthy_version: str = Field(min_length=1)
    fault_type: FaultType | None = None
    updated_at: datetime


class ServiceListResponse(StrictOutput):
    services: list[ServiceState]


class CallRecord(StrictOutput):
    id: str = Field(min_length=1)
    provider_call_sid: str = Field(min_length=1)
    direction: CallDirection
    mode: CallMode
    from_number: str | None = Field(default=None, min_length=1, max_length=64)
    to_number: str | None = Field(default=None, min_length=1, max_length=64)
    status: CallStatus
    end_reason: EndReason | None = None
    started_at: datetime
    connected_at: datetime | None = None
    ended_at: datetime | None = None
    returning_caller: bool = False
    prior_call_count: int = Field(default=0, ge=0)
    language: str = Field(default=DEFAULT_LANGUAGE, pattern=LANGUAGE_TAG_PATTERN)


class OutboundCallRequest(StrictInput):
    to_number: str = Field(pattern=E164_PATTERN)


class ChaosTriggerRequest(StrictInput):
    service_name: str = Field(pattern=SERVICE_NAME_PATTERN)
    to_number: str = Field(pattern=E164_PATTERN)
    fault_type: FaultType = "outage"


class ChaosTriggerResponse(StrictOutput):
    service: ServiceState
    call: CallRecord


class HealthResponse(StrictOutput):
    status: Literal["ok"]
    twilio_mock_mode: bool
    browser_call_enabled: bool = False
    browser_call_reason: str | None = None
    service: Literal["signalroom"]


class ErrorDetail(StrictOutput):
    code: str
    message: str


class OutboundCallResponse(StrictOutput):
    call: CallRecord


class VoiceTokenResponse(StrictOutput):
    enabled: bool
    mode: Literal["live", "mock", "unconfigured"]
    token: str | None
    identity: str = Field(min_length=1, max_length=64)
    expires_in: int | None = Field(default=None, gt=0)
    reason: str | None = None


class IncidentListResponse(StrictOutput):
    incidents: list[Incident]


class CallListResponse(StrictOutput):
    calls: list[CallRecord]


# ---------------------------------------------------------------------------
# Tool argument and result models
# ---------------------------------------------------------------------------


class ToolError(StrictOutput):
    code: str
    message: str


class ToolEnvelope(StrictOutput):
    ok: bool
    result: dict[str, Any] | None = None
    error: ToolError | None = None

    @model_validator(mode="after")
    def _check_envelope(self) -> ToolEnvelope:
        if self.ok:
            if self.result is None or self.error is not None:
                raise ValueError("A successful tool envelope needs result and no error.")
        elif self.result is not None or self.error is None:
            raise ValueError("A failed tool envelope needs error and no result.")
        return self


class RunServiceDiagnosticArgs(StrictInput):
    service_name: str = Field(pattern=SERVICE_NAME_PATTERN)
    check_type: CheckType


class DeployInfo(StrictOutput):
    version: str = Field(min_length=1)
    deployed_at: datetime
    deployed_by: str = Field(min_length=1)
    commit: str = Field(min_length=1)
    status: DeployStatus


class RunServiceDiagnosticResult(StrictOutput):
    service_name: str = Field(pattern=SERVICE_NAME_PATTERN)
    check_type: CheckType
    status: DiagnosticStatus
    latency_ms: int | None = Field(default=None, ge=0)
    error_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    recent_deploy: DeployInfo | None = None
    checked_at: datetime


class CreateOrUpdateIncidentArgs(StrictInput):
    title: str = Field(min_length=3, max_length=120)
    severity: Severity
    service_name: str = Field(pattern=SERVICE_NAME_PATTERN)
    summary: str = Field(min_length=5, max_length=1000)
    status: IncidentStatus


class RollbackServiceArgs(StrictInput):
    service_name: str = Field(pattern=SERVICE_NAME_PATTERN)
    confirmed: bool = False


class RollbackServiceResult(StrictOutput):
    service_name: str = Field(pattern=SERVICE_NAME_PATTERN)
    status: DiagnosticStatus
    version: str = Field(min_length=1)
    previous_status: DiagnosticStatus | None = None
    previous_version: str | None = None
    confirmation_required: bool = False
    rolled_back: bool = False
    incident_id: str | None = None
    github_issue_url: str | None = None
    checked_at: datetime


class SendSmsSummaryArgs(StrictInput):
    # Legacy/optional only: the server resolves the real destination from the call session.
    # Deliberately unconstrained so a model placeholder can be ignored rather than fail the call.
    to_number: str | None = Field(default=None, max_length=64)
    incident_id: str = Field(pattern=INCIDENT_ID_PATTERN)
    message: str = Field(min_length=1, max_length=320)


class SendSmsSummaryResult(StrictOutput):
    to_number: str
    incident_id: str
    mode: Literal["twilio", "mock"]
    provider_message_sid: str = Field(min_length=1)
    status: Literal["accepted", "mock_sent"]


class EscalateToHumanArgs(StrictInput):
    reason: str = Field(min_length=1, max_length=300)
    incident_id: str | None = Field(default=None, pattern=INCIDENT_ID_PATTERN)
    summary: str = Field(default="", max_length=1000)

    @model_validator(mode="before")
    @classmethod
    def _blank_incident_is_none(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("incident_id") == "":
            cleaned = dict(data)
            cleaned["incident_id"] = None
            return cleaned
        return data


class Escalation(StrictOutput):
    call_sid: str = Field(min_length=1)
    caller_number: str | None = Field(default=None, max_length=64)
    incident_id: str | None = Field(default=None, pattern=INCIDENT_ID_PATTERN)
    reason: str = Field(min_length=1, max_length=300)
    summary: str = Field(default="", max_length=1000)
    created_at: datetime


class WarmHandoffBrief(StrictOutput):
    """PII-free structured brief surfaced to judges on human handoff."""

    incident_id: str | None = Field(default=None, pattern=INCIDENT_ID_PATTERN)
    service_name: str | None = Field(default=None, pattern=SERVICE_NAME_PATTERN)
    caller_handle: str = Field(pattern=r"^caller_[0-9a-f]{10}$")
    summary: str = Field(min_length=1, max_length=1000)
    actions_taken: list[str] = Field(default_factory=list, max_length=12)
    escalation_target: str = Field(min_length=1, max_length=120)


class EscalateToHumanResult(StrictOutput):
    status: Literal["escalated"] = "escalated"
    call_sid: str = Field(min_length=1)
    caller_number: str | None = Field(default=None, max_length=64)
    incident_id: str | None = Field(default=None, pattern=INCIDENT_ID_PATTERN)
    reason: str = Field(min_length=1, max_length=300)
    summary: str = Field(default="", max_length=1000)
    handoff_phone_number: str | None = None
    handoff_brief: WarmHandoffBrief
    created_at: datetime


# ---------------------------------------------------------------------------
# ConversationRelay inbound models (Twilio wire names are camelCase aliases)
# ---------------------------------------------------------------------------


class _RelayInboundBase(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class RelaySetup(_RelayInboundBase):
    type: Literal["setup"]
    session_id: str = Field(alias="sessionId", min_length=1)
    call_sid: str = Field(alias="callSid", min_length=1)
    from_number: str | None = Field(default=None, alias="from", max_length=64)
    to_number: str | None = Field(default=None, alias="to", max_length=64)
    direction: str | None = None
    connection_type: str | None = Field(default=None, alias="connectionType")
    custom_parameters: dict[str, str] = Field(default_factory=dict, alias="customParameters")


class RelayPrompt(_RelayInboundBase):
    type: Literal["prompt"]
    voice_prompt: str = Field(alias="voicePrompt")
    last: bool = False
    lang: str | None = None


class RelayInterrupt(_RelayInboundBase):
    type: Literal["interrupt"]
    utterance_until_interrupt: str | None = Field(default=None, alias="utteranceUntilInterrupt")
    duration_until_interrupt_ms: int | None = Field(default=None, alias="durationUntilInterruptMs")


class RelayDtmf(_RelayInboundBase):
    type: Literal["dtmf"]
    digit: str


class RelayIgnored(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: Literal["ignored"] = "ignored"
    reason: str
    raw_type: str | None = None


RelayInboundEvent = RelaySetup | RelayPrompt | RelayInterrupt | RelayDtmf
RelayEvent = RelayInboundEvent | RelayIgnored


# ---------------------------------------------------------------------------
# ConversationRelay outbound models
# ---------------------------------------------------------------------------


class RelayTextFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["text"] = "text"
    token: str
    last: bool


class RelayLanguageFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: Literal["language"] = "language"
    tts_language: str = Field(alias="ttsLanguage", min_length=2, max_length=35)


class RelayEndFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["end"] = "end"


# ---------------------------------------------------------------------------
# Dashboard models
# ---------------------------------------------------------------------------

DashboardEventType = Literal[
    "snapshot",
    "call.updated",
    "call.reconnected",
    "call.language_changed",
    "transcript.chunk",
    "tool.started",
    "tool.completed",
    "incident.updated",
    "sms.updated",
    "sms.received",
    "service.updated",
    "escalation.created",
]


class CallLanguageChangedData(StrictOutput):
    call_sid: str = Field(min_length=1)
    language: str = Field(pattern=LANGUAGE_TAG_PATTERN)
    previous_language: str = Field(pattern=LANGUAGE_TAG_PATTERN)


class CallReconnectedData(StrictOutput):
    call_id: str = Field(min_length=1)
    provider_call_sid: str = Field(min_length=1)
    session_id: str | None = None
    restored_history_messages: int = Field(default=0, ge=0)
    pending_rollback: str | None = None
    reconnected_at: datetime


class TranscriptChunkData(StrictOutput):
    call_id: str
    turn_id: str
    role: Literal["caller", "agent"]
    text: str
    final: bool
    interrupted: bool = False
    llm_ttft_ms: int | None = Field(default=None, ge=0)


class ToolStartedData(StrictOutput):
    call_id: str
    turn_id: str
    tool_call_id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolCompletedData(StrictOutput):
    call_id: str
    turn_id: str
    tool_call_id: str
    name: str
    ok: bool
    result: dict[str, Any] | None = None
    error: ToolError | None = None
    duration_ms: int = Field(ge=0)

    @model_validator(mode="after")
    def _check_exactly_one(self) -> ToolCompletedData:
        if (self.result is None) == (self.error is None):
            raise ValueError("Exactly one of result and error must be non-null.")
        if self.ok != (self.result is not None):
            raise ValueError("ok must match whether result is non-null.")
        return self


class SmsUpdatedData(StrictOutput):
    call_id: str
    incident_id: str = Field(pattern=INCIDENT_ID_PATTERN)
    to_number: str = Field(pattern=SMS_DESTINATION_PATTERN)
    message: str
    mode: Literal["twilio", "mock"]
    provider_message_sid: str
    status: Literal["accepted", "mock_sent"]


class SmsReceivedData(StrictOutput):
    from_number: str
    body: str
    command: str
    incident_id: str | None = None
    reply: str
    received_at: datetime


class SmsLogEntryData(StrictOutput):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    kind: Literal["sent", "received"]
    sms: SmsUpdatedData | SmsReceivedData


class SnapshotData(StrictOutput):
    calls: list[CallRecord]
    incidents: list[Incident]
    services: list[ServiceState]
    twilio_mock_mode: bool
    browser_call_enabled: bool = False
    browser_call_reason: str | None = None
    escalations: list[Escalation] = Field(default_factory=list)
    sms_log: list[SmsLogEntryData] = Field(default_factory=list)


class DashboardEvent(StrictOutput):
    type: DashboardEventType
    data: dict[str, Any]
