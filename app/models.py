"""Strict Pydantic v2 contracts for HTTP, tools, ConversationRelay, and dashboard events."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# ---------------------------------------------------------------------------
# Shared constraints and enums
# ---------------------------------------------------------------------------

E164_PATTERN = r"^\+[1-9][0-9]{7,14}$"
SERVICE_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{1,62}$"
INCIDENT_ID_PATTERN = r"^INC-[0-9]{3,}$"

Severity = Literal["sev1", "sev2", "sev3", "sev4"]
IncidentStatus = Literal["open", "investigating", "identified", "monitoring", "resolved"]
CallDirection = Literal["inbound", "outbound"]
CallMode = Literal["twilio", "mock"]
CallStatus = Literal["queued", "in_progress", "completed", "failed"]
EndReason = Literal["hangup", "max_duration", "mock_complete", "ws_error"]
CheckType = Literal["health", "latency", "errors", "deploy", "all"]
DiagnosticStatus = Literal["healthy", "degraded", "outage", "unknown"]
DeployStatus = Literal["succeeded", "failed", "in_progress"]

# Exact spoken constants from SPEC section 7.1.
WELCOME_GREETING = "SignalRoom here. Tell me what is happening."
ACK_DIAGNOSTIC = "Checking that now."
ACK_INCIDENT = "Updating the incident now."
ACK_SMS = "Sending that message now."
ACK_MIXED = "Working on that now."
FALLBACK_MESSAGE = "Sorry, I cannot reach the assistant right now, so please try again."
MAX_DURATION_MESSAGE = "The four minute call limit is reached, so goodbye."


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


class OutboundCallRequest(StrictInput):
    to_number: str = Field(pattern=E164_PATTERN)


class HealthResponse(StrictOutput):
    status: Literal["ok"]
    twilio_mock_mode: bool
    llm_model: str


class ErrorDetail(StrictOutput):
    code: str
    message: str


class OutboundCallResponse(StrictOutput):
    call: CallRecord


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
    def _check_envelope(self) -> "ToolEnvelope":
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


class SendSmsSummaryArgs(StrictInput):
    to_number: str = Field(pattern=E164_PATTERN)
    incident_id: str = Field(pattern=INCIDENT_ID_PATTERN)
    message: str = Field(min_length=1, max_length=320)


class SendSmsSummaryResult(StrictOutput):
    to_number: str
    incident_id: str
    mode: Literal["twilio", "mock"]
    provider_message_sid: str = Field(min_length=1)
    status: Literal["accepted", "mock_sent"]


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


class RelayEndFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["end"] = "end"


# ---------------------------------------------------------------------------
# Dashboard models
# ---------------------------------------------------------------------------

DashboardEventType = Literal[
    "snapshot",
    "call.updated",
    "transcript.chunk",
    "tool.started",
    "tool.completed",
    "incident.updated",
    "sms.updated",
]


class TranscriptChunkData(StrictOutput):
    call_id: str
    turn_id: str
    role: Literal["caller", "agent"]
    text: str
    final: bool
    interrupted: bool = False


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

    @model_validator(mode="after")
    def _check_exactly_one(self) -> "ToolCompletedData":
        if (self.result is None) == (self.error is None):
            raise ValueError("Exactly one of result and error must be non-null.")
        if self.ok != (self.result is not None):
            raise ValueError("ok must match whether result is non-null.")
        return self


class SmsUpdatedData(StrictOutput):
    call_id: str
    incident_id: str = Field(pattern=INCIDENT_ID_PATTERN)
    to_number: str = Field(pattern=E164_PATTERN)
    message: str
    mode: Literal["twilio", "mock"]
    provider_message_sid: str
    status: Literal["accepted", "mock_sent"]


class SnapshotData(StrictOutput):
    calls: list[CallRecord]
    incidents: list[Incident]
    twilio_mock_mode: bool


class DashboardEvent(StrictOutput):
    type: DashboardEventType
    data: dict[str, Any]
