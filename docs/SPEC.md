> **Historical Design Spec:** Initial architecture and milestone specification created during development. For current setup, live architecture, and judge testing instructions, see the root [README.md](../README.md).

# SignalRoom SPEC

SignalRoom is a real-time, hands-free voice AI incident and operations commander. Twilio ConversationRelay streams caller speech to our FastAPI voice WebSocket. A voice agent uses an OpenAI-compatible LLM and three server-side tools. A React dashboard receives live call, transcript, tool, SMS, and incident events over `/ws/dashboard`.

This document is the exact contract for the backend MVP. Field names, enum values, constants, and defaults are normative. The frontend is built after the backend.

## 1. Stack and layout

- Python 3.11+, FastAPI, Uvicorn (one worker), Pydantic v2, pydantic-settings.
- LLM: `openai.AsyncOpenAI` with configurable `base_url` and `model`.
- Persistence: SQLite through the standard `sqlite3` module, WAL mode, no ORM.
- Twilio: official `twilio` REST client. Mock gateway when `TWILIO_MOCK_MODE=true`.
- Tests: pytest, FastAPI `TestClient`, httpx.

```text
signalroom/
├── LICENSE
├── .env.example
├── requirements.txt
├── SPEC.md
├── app/
│   ├── __init__.py
│   ├── main.py            # create_app(), lifespan, HTTP and WebSocket routes
│   ├── config.py          # Settings, GuardrailSettings
│   ├── models.py          # strict Pydantic schemas, enums, spoken constants
│   ├── tools.py           # three tools, fixtures, validation, dispatch
│   ├── voice_agent.py     # LLM loop, system prompt, speech policy, cancellation
│   ├── twilio_client.py   # TwiML, relay codec, REST and mock gateways
│   ├── db.py              # SQLite migrations, caller memory, GitHub issues client
│   └── state.py           # SQLite repository, live calls, rate limit, broadcasts
├── tests/
│   ├── conftest.py
│   ├── test_api.py
│   ├── test_tools.py
│   ├── test_voice.py
│   └── test_guardrails.py
└── frontend/              # tomorrow: React + Vite + Tailwind; not scaffolded yet
```

`app/main.py` exposes `create_app(...) -> FastAPI` and module-level `app = create_app()`.

```python
create_app(settings=None, *, db_path=None, llm=None, twilio=None, guardrails=None, github=None)
```

The keyword arguments are test seams. Defaults use `.env` settings, `./signalroom.db`, the real LLM client, the gateway selected by `TWILIO_MOCK_MODE`, and default guardrails.

Run Uvicorn with one worker. Live calls, conversation history, rate-limit buckets, and dashboard subscribers are process memory. SQLite stores call and incident records only. Tests use a temporary database and never call OpenAI or Twilio.

## 2. Configuration

`Settings` loads `.env` through pydantic-settings. Process environment variables override `.env`. Invalid startup configuration fails fast.

| Variable | Required | Rule |
| --- | --- | --- |
| `OPENAI_API_KEY` | Always | Non-empty secret. |
| `LLM_BASE_URL` | Always | Valid `http://` or `https://` URL. |
| `LLM_MODEL` | Always | Non-empty model name. |
| `TWILIO_ACCOUNT_SID` | When `TWILIO_MOCK_MODE=false` | Non-empty. May be blank in mock mode. |
| `TWILIO_AUTH_TOKEN` | When `TWILIO_MOCK_MODE=false` | Non-empty secret. May be blank in mock mode. |
| `TWILIO_PHONE_NUMBER` | When `TWILIO_MOCK_MODE=false` | E.164. May be blank in mock mode. |
| `PUBLIC_DOMAIN` | Always | Hostname or `hostname:port`, optional port. No scheme, path, or trailing slash. Example: `abc.ngrok-free.app`. |
| `TWILIO_MOCK_MODE` | No | Boolean, default `true`. `true` disables all Twilio API calls and uses simulated outbound calls and SMS. |
| `GITHUB_TOKEN` | No | Optional GitHub token. Blank disables GitHub issue sync. |
| `GITHUB_REPO` | No | Optional GitHub repository in `owner/repo` format. Blank disables GitHub issue sync. |
| `PUBLIC_BASE_URL` | No | Optional public `https://` base URL used to rebuild Twilio-signed request URLs. Default `https://{PUBLIC_DOMAIN}`. |
| `TWILIO_TRANSCRIPTION_PROVIDER` | No | Default `Deepgram`. |
| `TWILIO_SPEECH_MODEL` | No | Default `flux`. |
| `TWILIO_EOT_THRESHOLD` | No | Default `0.8`. |
| `TWILIO_SPEECH_TIMEOUT` | No | Default `3000` (milliseconds) or `auto`. |
| `TWILIO_TTS_PROVIDER` | No | Default `ElevenLabs`. |
| `TWILIO_TTS_VOICE` | No | Default `UgBBYS2sOqTuMpoF3BR0-v4_turbo`. ElevenLabs v4/v4_turbo never gets a numeric speed suffix. |
| `TWILIO_INTERRUPT_SENSITIVITY` | No | Default `medium`. |
| `TWILIO_IGNORE_BACKCHANNEL` | No | Boolean, default `true`. |
| `TWILIO_SPEECH_HINTS` | No | Default `payments-worker,checkout-api,auth-gateway,SEV-1,SEV-2,SignalRoom,rollback,INC-001`. |
| `TWILIO_VALIDATE_SIGNATURES` | No | Boolean. Default `true` when `TWILIO_MOCK_MODE=false`, `false` when `TWILIO_MOCK_MODE=true`. |
| `ESCALATION_PHONE_NUMBER` | No | Optional E.164 handoff number. Default blank. |

Guardrail defaults live in `GuardrailSettings` in `app/config.py`. They are not environment variables.

| Setting | Default |
| --- | --- |
| `max_call_seconds` | `240` |
| `outbound_rate_limit` | `3` accepted outbound call attempts |
| `outbound_rate_window_seconds` | `600` |
| `llm_timeout_seconds` | `15` per LLM completion |
| `max_tool_rounds` | `5` |
| `max_tool_calls_per_turn` | `6` |
| `max_spoken_sentences` | `2` per caller turn, acknowledgment included |

## 3. Common data rules

- All JSON field names are `snake_case`. Datetimes are ISO 8601 UTC strings with `Z`, for example `2026-12-19T12:00:00Z`.
- API inputs and tool arguments use strict Pydantic v2 models: `extra="forbid"`, `strict=True`, and listed constraints. API outputs also forbid extra fields. Incoming Twilio frames ignore unknown fields.
- `E164 = ^\+[1-9][0-9]{7,14}$`.
- `SERVICE_NAME = ^[a-z0-9][a-z0-9-]{1,62}$`.
- `INCIDENT_ID = ^INC-[0-9]{3,}$`.

Enums, all lowercase except where shown:

| Name | Values |
| --- | --- |
| `Severity` | `sev1`, `sev2`, `sev3`, `sev4` |
| `IncidentStatus` | `open`, `investigating`, `identified`, `monitoring`, `resolved` |
| `CallDirection` | `inbound`, `outbound` |
| `CallMode` | `twilio`, `mock` |
| `CallStatus` | `queued`, `in_progress`, `completed`, `failed` |
| `EndReason` | `hangup`, `max_duration`, `mock_complete`, `ws_error` |
| `CheckType` | `health`, `latency`, `errors`, `deploy`, `all` |
| `DiagnosticStatus` | `healthy`, `degraded`, `outage`, `unknown` |
| `DeployStatus` | `succeeded`, `failed`, `in_progress` |

### 3.1 Core schemas

```python
class Incident(StrictOutput):
    id: str                         # ^INC-[0-9]{3,}$
    title: str                      # 3..120 chars
    severity: Severity
    service_name: str               # SERVICE_NAME
    summary: str                    # 5..1000 chars
    status: IncidentStatus
    created_at: datetime
    updated_at: datetime
    github_issue_url: str | None     # max 500 chars; null when sync is off
    github_issue_number: int | None  # >= 1; null when sync is off

class CallRecord(StrictOutput):
    id: str                         # internal UUID4 string
    provider_call_sid: str          # unique; Twilio CA... or mock MOCK-CA-...
    direction: CallDirection
    mode: CallMode
    from_number: str | None         # 1..64 chars; null if provider omits it
    to_number: str | None           # 1..64 chars; null if provider omits it
    status: CallStatus
    end_reason: EndReason | None
    started_at: datetime
    connected_at: datetime | None
    ended_at: datetime | None
    returning_caller: bool = False   # true when this number has prior calls
    prior_call_count: int = 0        # completed calls before this one

class OutboundCallRequest(StrictInput):
    to_number: str                  # E164

class HealthResponse(StrictOutput):
    status: Literal["ok"]
    twilio_mock_mode: bool
    service: Literal["signalroom"]

class ErrorDetail(StrictOutput):
    code: str
    message: str

class OutboundCallResponse(StrictOutput):
    call: CallRecord

class IncidentListResponse(StrictOutput):
    incidents: list[Incident]

class CallListResponse(StrictOutput):
    calls: list[CallRecord]
```

Custom errors use `{"detail": {"code": "...", "message": "..."}}`. FastAPI validation errors keep the default `422` shape.

### 3.2 SQLite

Tables created at startup:

- `calls`: all `CallRecord` columns; `id` primary key; `provider_call_sid` unique.
- `incidents`: all `Incident` columns except derived values; `id` primary key; plus internal `caller_number` for caller association.
- `counters`: monotonic incident sequence. IDs are `INC-` plus a zero-padded 3-digit minimum number (`INC-001`, `INC-002`, ...). Numbers are never reused.
- `caller_profiles`: `caller_number` (normalized E.164 primary key), `last_call_at`, `call_count`, `last_summary`, `last_incident_id`.

Startup migrates existing databases with `ALTER TABLE` for new `incidents` and `calls` columns.

Invariant: at most one incident per `service_name` has a status other than `resolved`. Enforce it inside the same `BEGIN IMMEDIATE` transaction that allocates an ID and upserts the incident.

Every database change commits before its dashboard broadcast. All incident records are returned newest `updated_at` first. Calls are returned newest `started_at` first and capped at 100.

## 4. Tool contracts

Tool arguments are validated with their Pydantic argument model. The model receives the JSON envelope below as the tool result, never an exception or stack trace:

```json
{"ok": true, "result": {}}
{"ok": false, "error": {"code": "error_code", "message": "Short safe message."}}
```

Error codes: `invalid_arguments`, `unknown_tool`, `tool_limit_exceeded`, `incident_not_found`, `sms_send_failed`, `tool_error` (unexpected failure, generic message). Tool JSON schemas come from `Args.model_json_schema()`.

Every tool call emits `tool.started` before execution and `tool.completed` after execution. Successful state changes persist and broadcast before `tool.completed`.

### 4.1 `run_service_diagnostic(service_name, check_type)`

```python
class RunServiceDiagnosticArgs(StrictInput):
    service_name: str               # SERVICE_NAME
    check_type: CheckType

class DeployInfo(StrictOutput):
    version: str
    deployed_at: datetime
    deployed_by: str
    commit: str
    status: DeployStatus

class RunServiceDiagnosticResult(StrictOutput):
    service_name: str
    check_type: CheckType
    status: DiagnosticStatus
    latency_ms: int | None          # >= 0
    error_rate: float | None        # 0.0..1.0
    recent_deploy: DeployInfo | None
    checked_at: datetime
```

The tool returns simulated but deterministic telemetry. `check_type` is echoed and does not filter fields. All fields below are returned for every recognized service. `checked_at` is the current UTC time. `deployed_at = checked_at - deploy_age_minutes`; every fixture deploy has status `succeeded`.

| `service_name` | `status` | `latency_ms` | `error_rate` | `version` | `deploy_age_minutes` | `deployed_by` | `commit` |
| --- | --- | ---: | ---: | --- | ---: | --- | --- |
| `checkout-api` | `degraded` | 842 | 0.064 | `v2.18.0` | 14 | `priya.nair` | `9f3c2a1` |
| `payments-api` | `healthy` | 128 | 0.002 | `v4.7.3` | 2880 | `liam.chen` | `c81d4e2` |
| `auth-service` | `healthy` | 73 | 0.001 | `v6.1.2` | 720 | `ana.silva` | `4be7f10` |
| `notifications-worker` | `degraded` | 410 | 0.031 | `v1.12.1` | 36 | `omar.haddad` | `d2a55c9` |
| `search-api` | `healthy` | 96 | 0.003 | `v3.4.0` | 7200 | `mei.tanaka` | `7af091c` |

For any other valid `service_name`, return `status="unknown"` and `latency_ms=error_rate=recent_deploy=null`. This is the only successful null case.

### 4.2 `create_or_update_incident(title, severity, service_name, summary, status)`

```python
class CreateOrUpdateIncidentArgs(StrictInput):
    title: str                      # 3..120 chars
    severity: Severity
    service_name: str               # SERVICE_NAME
    summary: str                    # 5..1000 chars
    status: IncidentStatus
```

Result: `Incident`. Upsert key is `service_name`; there is no `incident_id` argument.

- If a non-`resolved` incident exists for the service, update `title`, `severity`, and `summary`, set `status`, and set `updated_at` to now. Keep `id` and `created_at`.
- Otherwise, if requested `status == "resolved"`, return `incident_not_found`.
- Otherwise, create a new incident with the next ID and both timestamps set to now.

On success, commit, then broadcast `incident.updated` with the returned `Incident`.

GitHub sync when `GITHUB_TOKEN` and `GITHUB_REPO` are set, using async `httpx` with a 5-second timeout:

- New incident: `POST https://api.github.com/repos/{owner}/{repo}/issues` with title `[SEV-X] INC-XXX: <title>`, a Markdown body (service, severity, status, summary, timestamp), and labels `[severity, service_name]`. Store and return `github_issue_url` and `github_issue_number`.
- Existing incident with `github_issue_number`: `POST .../issues/{num}/comments` with the update. If `status == "resolved"`, also `PATCH .../issues/{num}` with `{"state": "closed"}`.
- Missing credentials or GitHub API failures log a warning and never fail the tool. `github_issue_url` stays null when issue creation fails.

Caller memory: `create_or_update_incident` associates the active call's normalized caller number with the incident.

### 4.3 `send_sms_summary(to_number, incident_id, message)`

```python
class SendSmsSummaryArgs(StrictInput):
    to_number: str                  # E164
    incident_id: str                # INCIDENT_ID
    message: str                    # 1..320 chars, plain text

class SendSmsSummaryResult(StrictOutput):
    to_number: str
    incident_id: str
    mode: Literal["twilio", "mock"]
    provider_message_sid: str       # Twilio SM... or MOCK-SM-...
    status: Literal["accepted", "mock_sent"]
```

- `incident_id` must exist in SQLite, regardless of incident status. Otherwise return `incident_not_found`.
- When the incident has `github_issue_url`, append `Issue: <url>` to the SMS text and keep it within 320 characters.
- Mock mode: make no network call. Log the SMS at INFO. Use SID `MOCK-SM-` plus 12 uppercase hex characters and status `mock_sent`.
- Real mode: send through the Twilio gateway. On success return its SID with status `accepted`. On failure return `sms_send_failed`.
- On success, emit `sms.updated` (see section 6) for both modes, then return the result.

## 5. HTTP and Voice WebSocket API

### 5.1 HTTP endpoints

| Method and path | Success | Response |
| --- | --- | --- |
| `GET /health` | `200` | `HealthResponse`. Liveness only; no external calls. |
| `POST /twiml` | `200` | `application/xml` ConversationRelay TwiML. |
| `POST /api/calls/outbound` | `202` | `OutboundCallResponse`. |
| `GET /api/incidents` | `200` | `IncidentListResponse`. |
| `GET /api/calls` | `200` | `CallListResponse`; newest 100. |

No authentication, pagination, or filters in the MVP.

**`POST /twiml`** accepts Twilio form data or an empty body and ignores the content. Return exactly this structure, with `PUBLIC_DOMAIN` inserted:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Connect>
    <ConversationRelay url="wss://{PUBLIC_DOMAIN}/ws/voice" welcomeGreeting="SignalRoom here. Tell me what is happening." />
  </Connect>
</Response>
```

No `action` attribute. The welcome greeting is the only greeting; the voice WebSocket sends none on `setup`.

**`POST /api/calls/outbound`** takes `OutboundCallRequest`.

1. Validate the body. Return default `422` on failure; a `422` does not consume rate limit.
2. Check and record the attempt in the per-number rate limiter. Return `429` with `Retry-After` and code `outbound_rate_limited` when blocked. A blocked request creates no record and makes no call.
3. Mock mode: create a `queued` call with `mode="mock"`, random `MOCK-CA-` plus 12 uppercase hex for `provider_call_sid`, `direction="outbound"`, `from_number=null`, `to_number` from the request, and `started_at=now`. Commit, broadcast `call.updated`, start the simulation task below, and return `202`.
4. Real mode: call Twilio `Calls.create(to=to_number, from_=TWILIO_PHONE_NUMBER, url=f"https://{PUBLIC_DOMAIN}/twiml", method="POST", time_limit=240)`. On success, create a `queued` call with `mode="twilio"`, Twilio's SID, `direction="outbound"`, `from_number=TWILIO_PHONE_NUMBER`, `to_number` from the request, and `started_at=now`. Commit, broadcast `call.updated`, and return `202`. On Twilio failure, create no record, broadcast nothing, and return `502` with code `twilio_error`.

Rate-limit attempts count once accepted at step 2, including mock calls and real Twilio failures. Real outbound records stay `queued` until their voice WebSocket sends `setup`; there is no Twilio status callback in the MVP.

**Mock call simulation** runs as an `asyncio` background task after the `202` response. It produces no audio.

1. Move the call to `in_progress`, set `connected_at=now`, commit, and broadcast `call.updated`.
2. Run one normal voice-agent turn for the caller text `Diagnose payments-worker, open a SEV-1 incident for it, and send an SMS summary to <requested number>.` Broadcast the caller transcript. Use a simulated relay sink that records but discards Twilio text frames. Agent tokens, tool events, incidents, SMS, and fallbacks use the normal code path and dashboard broadcasts.
3. After the turn and any in-flight tool finish, set status `completed`, `end_reason="mock_complete"`, `ended_at=now`, commit, and broadcast `call.updated`. An LLM timeout still ends the call this way after the fallback.

### 5.2 `WS /ws/voice`

This endpoint serves Twilio ConversationRelay. The first received frame must be a valid JSON `setup`; otherwise close with code `1008` and create no call. After setup, malformed frames and unknown event types are logged and ignored.

| Inbound `type` | Fields used | Behavior |
| --- | --- | --- |
| `setup` | `sessionId`, `callSid`, `from`, `to`, optional `direction` | Bind this socket to the call. If `callSid` exists in `calls`, update it to `in_progress`, set `connected_at=now`, and broadcast. Otherwise insert a call with `mode="twilio"`, `direction="outbound"` when `direction` starts with `outbound`, else `inbound`, `status="in_progress"`, `started_at=connected_at=now`, and the provided `from`/`to`. Broadcast `call.updated`. Start the 240-second timer. Repeated `setup` frames are ignored. |
| `prompt` | `voicePrompt`, `last` | Process only when `last` is `true` and the trimmed `voicePrompt` is non-empty. Broadcast the caller `transcript.chunk` with the full text and start a turn. Before starting, cancel any still-active turn as if interrupted. |
| `interrupt` | optional `utteranceUntilInterrupt`, `durationUntilInterruptMs` | Cancel the active turn as described in section 7.4. Ignore when there is no active turn, including during the welcome greeting. Never starts a new turn. |
| `dtmf` | `digit` | Log and ignore. No reply, no turn, no dashboard event. DTMF detection is not enabled in TwiML. |

Server-to-Twilio frames contain only these fields:

```json
{"type": "text", "token": "Checking that now.", "last": false}
{"type": "text", "token": "Checkout API is degraded after its latest deploy.", "last": true}
{"type": "end"}
```

- `text` frames carry one complete sanitized spoken sentence. `last=false` means another sentence follows in the same reply; `last=true` closes the reply.
- `end` is sent only by the maximum-duration close.
- No server greeting is sent on `setup`.

On caller hangup or socket disconnect, cancel the turn and timer, set `status="completed"`, `end_reason="hangup"`, `ended_at=now`, commit, and broadcast `call.updated`. On an unhandled server error after setup, try to set `status="failed"`, `end_reason="ws_error"`, commit, broadcast, and close with `1011`. A close initiated by the duration timer keeps its own status and reason.

## 6. `WS /ws/dashboard`

On connect, accept and immediately send a `snapshot`. No inbound messages are required; ignore any. Every frame is one JSON object:

```json
{"type": "event_name", "data": {}}
```

| `type` | `data` |
| --- | --- |
| `snapshot` | `{"calls": CallRecord[], "incidents": Incident[], "twilio_mock_mode": bool}`. Calls are newest 100 by `started_at`; incidents are newest `updated_at` first. |
| `call.updated` | `CallRecord`, after commit. |
| `transcript.chunk` | `{"call_id": str, "turn_id": str, "role": "caller" \| "agent", "text": str, "final": bool, "interrupted": bool}`. |
| `tool.started` | `{"call_id": str, "turn_id": str, "tool_call_id": str, "name": str, "arguments": object}`. |
| `tool.completed` | `{"call_id": str, "turn_id": str, "tool_call_id": str, "name": str, "ok": bool, "result": object \| null, "error": {"code": str, "message": str} \| null}`. Exactly one of `result` and `error` is non-null. |
| `incident.updated` | `Incident`, after commit. |
| `sms.updated` | `{"call_id": str, "incident_id": str, "to_number": str, "message": str, "mode": "twilio" \| "mock", "provider_message_sid": str, "status": "accepted" \| "mock_sent"}`. Success only. |

Transcript rules:

- A caller prompt sends one chunk: `role="caller"`, full trimmed text, `final=true`, `interrupted=false`. Ignored partial prompts send nothing.
- Each agent sentence frame sends one chunk with `role="agent"`, the same sentence as `text`, `final` equal to the frame's `last`, and `interrupted=false`.
- An interrupted turn that already sent at least one agent sentence without `last=true` sends one terminal marker: `role="agent"`, `text=""`, `final=true`, `interrupted=true`. If no agent sentence was sent, send no marker.
- `ack` is a normal agent chunk and is always sent before the first `tool.started` of that turn.
- A fallback sentence is a normal agent chunk with `final=true`, `interrupted=false`.

State broadcasts are ordered per call and never block tool execution. Each dashboard client has its own bounded send queue; a slow or dead client is removed and dropped. Reconnecting gets a fresh snapshot only; transcripts and tool history are not persisted.

## 7. Voice agent behavior

### 7.1 Spoken text constants

```text
WELCOME_GREETING      = "SignalRoom here. Tell me what is happening."
ACK_DIAGNOSTIC        = "Checking that now."
ACK_INCIDENT          = "Updating the incident now."
ACK_SMS               = "Sending that message now."
ACK_MIXED             = "Working on that now."
FALLBACK_MESSAGE      = "Sorry, I cannot reach the assistant right now, so please try again."
MAX_DURATION_MESSAGE  = "The four minute call limit is reached, so goodbye."
```

Each constant is one sentence except `WELCOME_GREETING`, which is the two-sentence TwiML greeting. `MAX_DURATION_MESSAGE` is control speech, not an LLM turn.

### 7.2 System prompt

The prompt is rebuilt for every completion and tells the model to:

- Act as SignalRoom, a concise voice incident and operations commander.
- Use tools for telemetry, incident changes, and SMS. Never invent metrics, deploy data, phone numbers, or incident IDs. Use the exact lowercase service names `checkout-api`, `payments-api`, `auth-service`, `notifications-worker`, and `search-api`.
- Use only the caller's E.164 number supplied in system context as `to_number`, unless the caller gives another explicit E.164 number. Ask when it is missing or unclear.
- Use an incident ID returned by the incident tool when calling the SMS tool. Report a tool error briefly and do not retry the same failing call in a loop.
- Return plain spoken text: at most two short sentences, ideally no more than 20 words each. No markdown, bullets, lists, code blocks, URLs, or emojis.
- Spell out acronyms and symbols: `API` becomes `A P I`, `SMS` becomes `S M S`, `SEV1` becomes `severity one`, `P95` becomes `P ninety five`, `INC-001` becomes `incident one`, `ms` becomes `milliseconds`, `%` becomes `percent`.
- When a tool is needed, emit only the tool call with no spoken preamble. The server sends the acknowledgment.
- If a tool was used, the final answer is one sentence. Without a tool, it may be two.
- Include the incident's `github_issue_url` in SMS tool messages, but never speak a URL aloud.
- When `CALLER MEMORY` shows open incidents for a returning caller, greet the caller as returning and mention the open incident first.

System context includes call ID, caller number, call direction, current UTC time, the known service list, and a compact `CALLER MEMORY` block (prior call count, last call summary, and open incidents for that caller). Tool-call rounds and tool results are normal OpenAI chat messages.

When a voice session starts (`setup` or mock outbound call), SignalRoom loads caller memory for the normalized caller number. When the call finishes (`hangup`, `max_duration`, or `mock_complete`), it stores a one-sentence `last_summary`, increments `call_count`, and records `last_incident_id`.

### 7.3 Turn flow

A turn starts at a final `prompt` and has one UUID4 `turn_id`. The caller chunk is broadcast first.

1. Call the LLM with the three tool schemas. Up to five tool rounds occur per turn, so one turn can chain `run_service_diagnostic`, `create_or_update_incident`, `send_sms_summary`, and a spoken summary. After the fifth tool round, the next completion is requested with `tool_choice="none"` and a short instruction to give a spoken summary. If a provider returns `BadRequestError` or `tool_use_failed`, retry once with `tool_choice="none"`; if that produces no content, speak a one-sentence summary built from completed tool results. Use the fallback in section 7.5 only when no speakable summary is available. At most six tool calls execute per turn; each call beyond that gets `tool_limit_exceeded` without execution.
2. Execute requested tools sequentially in the order received. Recognize only the three tool names. Unknown names and invalid arguments become tool error envelopes. Tool exceptions become `tool_error`.
3. Before the first recognized tool call executes, send exactly one acknowledgment for the whole turn. Choose by recognized names in that first batch: only diagnostic → `ACK_DIAGNOSTIC`; only incident → `ACK_INCIDENT`; only SMS → `ACK_SMS`; any mix → `ACK_MIXED`. If no name is recognized, send no acknowledgment.
4. Content in any completion that contains tool calls is discarded and never spoken.
5. When a completion contains no tool calls, its content is the final answer. When tool rounds are exhausted, returned tool calls are ignored and the content, or a one-sentence summary built from completed tool results, is spoken. If no content survives sanitization, use the fallback path in section 7.5.
6. Append normal messages to in-memory history only when the turn completes. On interrupt, roll back every message added by that turn; persisted tool side effects remain. On LLM timeout, keep the caller prompt and append the fallback as the assistant message.

LLM calls use streaming chat completions. Accumulate streamed tool-call deltas into complete calls before validation. Each completion has a hard 15-second deadline from start through stream end and no automatic retries.

### 7.4 Speech policy and interruption

A turn has a speech budget of two sentences. The acknowledgment consumes one slot when present. Extra sentences from the model are dropped; never cut inside a sentence.

All speech is emitted only after sanitization and sentence framing:

- Strip markdown markers, list bullets, code blocks, URLs, and emojis. Apply the spoken-form rules from section 7.2. Spell any other 2–5 letter uppercase acronym letter by letter. Replace `&` with `and` and `%` with `percent`. Never emit raw symbols or markdown.
- A sentence ends at `.`, `?`, or `!` followed by whitespace or end of text. Add a period to a final fragment that lacks terminal punctuation. One sanitized sentence is one Twilio `text` frame.
- Acknowledgments are sent immediately with `last=false` before the first `tool.started`.
- A final-answer sentence that is not the last allowed sentence may be sent with `last=false` as soon as a following sentence begins. The last allowed sentence is held until the LLM stream ends, then sent with `last=true`. This always leaves one sentence slot for the fallback when a stream fails.
- A turn that produced speech always ends with either `last=true` or an interrupt.

On `interrupt` for an active turn:

1. Cancel the active LLM stream immediately. Send no token or `last=true` for the interrupted turn, including from buffered text.
2. If a tool call is already executing, await that one call so its persistence and `tool.completed` stay consistent. Do not speak its result and do not start any further tool or LLM call.
3. Emit the interrupted transcript marker if section 6 requires it, roll back the turn's history, clear the active turn, and wait for the next final `prompt`.

An interrupt after a turn has already sent `last=true` is ignored.

### 7.5 LLM timeout, provider failure, and empty output

The same fallback applies to a 15-second LLM deadline, an LLM provider exception (after the `BadRequestError` / `tool_use_failed` tool-free retry in section 7.3), an invalid stream, or a final answer with no speakable sentence.

1. Cancel and close the LLM stream. Start no further LLM or tool call for that turn.
2. Discard any buffered sentence that was not sent.
3. Send `FALLBACK_MESSAGE` as the next sentence with `last=true`, and broadcast its normal final agent transcript chunk.
4. Commit the fallback as the assistant message, end the turn, and keep the call open for the next prompt.

Do not include provider error text, stack traces, or secrets in speech, dashboard events, or API errors.

## 8. Guardrails

- **Call duration:** Each voice call has a timer of 240 seconds starting at `setup`. When it fires, immediately cancel the active turn and any in-flight tool work, send `MAX_DURATION_MESSAGE` with `last=true`, send `{"type":"end"}`, close the WebSocket with `1000`, set `status="completed"`, `end_reason="max_duration"`, `ended_at=now`, commit, and broadcast `call.updated`. Disable the hangup handler from overwriting this result. Real outbound creation also passes `time_limit=240` to Twilio.
- **Outbound rate limit:** At most three accepted attempts per exact E.164 number in a rolling 600-second window. Hold a lock while checking and recording the attempt. On block, return `429` with `Retry-After: <whole seconds, minimum 1>` and code `outbound_rate_limited`. Mock calls count; `422` requests and `429` requests do not. Buckets are in memory and reset on restart.
- **LLM timeout:** 15 seconds per completion, with the fallback in section 7.5. The call is not ended.
- **Tool bounds:** Five tool rounds and six tool executions per turn.

## 9. Twilio boundary and `twilio-agent-connect` hook

`app/twilio_client.py` is the only module that imports `twilio` or names ConversationRelay wire types. It exports:

- `parse_relay_event(raw_json) -> RelaySetup | RelayPrompt | RelayInterrupt | RelayDtmf | RelayIgnored`
- `encode_text(token: str, last: bool) -> dict` returning only `type`, `token`, `last`
- `encode_end() -> dict`
- `build_twiml(public_domain: str) -> str`
- `TwilioGateway` protocol with async `place_call(to_number) -> ProviderCall` and async `send_sms(to_number, body) -> ProviderMessage`
- `RestTwilioGateway` using the Twilio REST client, and `MockTwilioGateway` making no network calls

The gateway returns provider SIDs and maps provider failures to internal errors. `MockTwilioGateway` returns `MOCK-CA-...` and `MOCK-SM-...` SIDs. Logging and dashboard broadcasts stay in tools/state, not in the gateway.

To adopt `twilio-agent-connect[server]` after real credentials exist: add that dependency, then replace the codec and gateway implementations in `app/twilio_client.py` while preserving these interfaces and internal event types. `main.py` route logic, `voice_agent.py`, `tools.py`, `state.py`, and the frontend must not change. Do not import or install it now.

## 10. Tests and acceptance

Run `pytest -q` from the repository root. All tests use an injected fake LLM, the mock gateway or a fake gateway, a temporary database, and short guardrail limits where time matters. No test requires network access.

Required coverage:

- **API:** health shape; exact TwiML URL and greeting; outbound mock returns `202`, creates a call, completes it with `mock_complete`, and broadcasts only after commits; list endpoints and ordering; `422` on extra fields or malformed phone numbers.
- **Tools:** all five diagnostic fixtures; unknown service nulls; incident create, update, resolve, ID sequence, and the one-active-per-service rule; resolving a missing incident fails; SMS mock logs and emits `sms.updated`; missing incident fails.
- **Voice:** invalid first frame closes `1008`; setup, prompt, and `last=false` handling; sanitized speech with at most two sentences and correct `last` flags; ack before first tool; diagnostic, incident, and SMS tool flow; interrupt cancels the LLM stream, suppresses later tokens, leaves no new tool calls, and emits the interrupted marker only when required.
- **Guardrails:** fourth outbound attempt in the window returns `429` with `Retry-After`; max-duration sends the closing sentence, `end`, close `1000`, and `completed`/`max_duration`; LLM delay longer than the timeout sends `FALLBACK_MESSAGE` with `last=true` and keeps the call open; mock and real-failure attempts count toward the limit.

## 11. Week 3: Telephony prep, reconnect, and escalation

### 11.1 ConversationRelay tuning

`Settings` adds the `TWILIO_*` tuning variables listed in section 2. Defaults target Deepgram Flux transcription and ElevenLabs v4 Turbo (`UgBBYS2sOqTuMpoF3BR0-v4_turbo`). ElevenLabs v4/v4_turbo rejects numeric speed multipliers other than 1.0, so SignalRoom never appends a speed suffix to `voice`.

`POST /twiml` renders `<ConversationRelay>` with these attributes (this supersedes the minimal snippet in section 5.1):

```xml
<ConversationRelay url="wss://{PUBLIC_DOMAIN}/ws/voice"
  welcomeGreeting="SignalRoom here. Tell me what is happening."
  transcriptionProvider="Deepgram" speechModel="flux"
  eotThreshold="0.8" speechTimeout="3000"
  ttsProvider="ElevenLabs" voice="UgBBYS2sOqTuMpoF3BR0-v4_turbo"
  interruptSensitivity="medium" ignoreBackchannel="true"
  hints="payments-worker,checkout-api,auth-gateway,SEV-1,SEV-2,SignalRoom,rollback,INC-001"
  dtmfDetection="true" reportInputDuringAgentSpeech="dtmf"
  echoPromptFiltering="true" applicationReconnect="true" />
```

Empty `hints` omits the `hints` attribute. No `action` attribute is rendered.

### 11.2 `X-Twilio-Signature` validation

`app/twilio_security.py` validates `X-Twilio-Signature` with `twilio.request_validator.RequestValidator(TWILIO_AUTH_TOKEN)` using the full public URL and the Twilio form params or empty WS params:

- `POST /twiml`: signature checked over `PUBLIC_BASE_URL` (or `https://{PUBLIC_DOMAIN}`) + request path + query string and parsed form params. Invalid or missing signature returns `403` with code `invalid_signature`.
- `POST /sms/inbound`: form-encoded Twilio webhooks are validated the same way in live mode. When signature validation is enabled, JSON replies are rejected with `403` `invalid_signature` so unsigned JSON cannot resolve incidents. JSON replies still work in mock mode or when `TWILIO_VALIDATE_SIGNATURES=false`.
- `WebSocket /ws/voice`: `X-Twilio-Signature` is checked against the exact `wss://{PUBLIC_DOMAIN}/ws/voice` URL configured in TwiML, with no trailing slash mismatch. Invalid or missing signature closes the socket with code `1008` before any setup frame is processed.

Checks are bypassed when `TWILIO_MOCK_MODE=true` or `TWILIO_VALIDATE_SIGNATURES=false`. `TWILIO_VALIDATE_SIGNATURES` defaults to `true` in live mode and `false` in mock mode.

### 11.3 WebSocket reconnect

`setup` frames may include `connectionType`. When it equals `reconnect` and a live session for `callSid` is still held, SignalRoom restores the prior conversation history and pending rollback state, keeps the original `connected_at` for the duration budget, logs the reconnect, and broadcasts `call.reconnected` to `/ws/dashboard`:

```json
{"call_id": "...", "provider_call_sid": "CA...", "session_id": "VX...", "restored_history_messages": 4, "pending_rollback": "payments-worker", "reconnected_at": "2026-12-22T12:00:00.000Z"}
```

A clean disconnect still marks the call `completed`/`hangup` (or `failed`/`ws_error` on server error) and broadcasts `call.updated`, but the `LiveCall` session and pending rollback stay in memory for a 300-second grace window. When the window expires, the session is removed and pending rollback is cleared. A reconnect setup cancels the grace timer, preserves the original `returning_caller` and `prior_call_count`, and resumes with no duplicate greeting (the TwiML `welcomeGreeting` is sent only by Twilio on the first connect). Caller memory is recorded once per call: the reconnect completion updates the summary without incrementing `call_count` again. Calls ended by max-duration or silence timeout are not parked for reconnect.

### 11.4 Warm human handoff (`escalate_to_human`)

New tool `escalate_to_human(reason, incident_id?, summary)`:

```python
class EscalateToHumanArgs(StrictInput):
    reason: str                     # 1..300 chars
    incident_id: str | None         # optional INC-...; defaults to caller's open incident
    summary: str = ""               # optional, max 1000 chars; defaults to reason

class EscalateToHumanResult(StrictOutput):
    status: Literal["escalated"]
    call_sid: str
    caller_number: str | None
    incident_id: str | None
    reason: str
    summary: str
    handoff_phone_number: str | None   # from ESCALATION_PHONE_NUMBER when set
    created_at: datetime
```

The system prompt tells SignalRoom to invoke `escalate_to_human` when a caller asks for a human engineer, expresses frustration, or hits a policy guardrail. Hand off, never hang up: the tool never ends the call.

- Persists a row in the `escalations` table (`call_sid`, `caller_number`, `incident_id`, `reason`, `summary`, `created_at`), created for new and existing databases.
- Links to the explicit `incident_id`, or the caller's latest open incident when omitted. An explicit unknown `incident_id` returns `incident_not_found`.
- Broadcasts `escalation.created` with the `Escalation` fields `call_sid`, `caller_number`, `incident_id`, `reason`, `summary`, `created_at` after commit.
- When `ESCALATION_PHONE_NUMBER` is set, includes it as `handoff_phone_number` in the tool result and adds a **Handoff number** line to the GitHub comment.
- When the linked incident has a `github_issue_number` and GitHub is configured, posts an escalation handoff comment to that issue in an asynchronous background task. Failures log a warning and never fail the tool.
- `snapshot` on `/ws/dashboard` also includes recent `escalations` (`list` newest first, capped at 100).
- Frontend: the Active Call card shows an amber `ESCALATED` badge and the handoff reason; the live transcript tool card for `escalate_to_human` uses amber styling, an `ESCALATED` badge, and shows the handoff reason and summary.

Dashboard event types added in Week 3: `call.reconnected` and `escalation.created`.

### 11.5 Week 3 tests

`tests/test_telephony_integration.py` covers: tuning defaults and toggles; `/twiml` Deepgram `flux`, `eotThreshold`, `speechTimeout=3000`, ElevenLabs `-v4_turbo` voice, `ignoreBackchannel`, and `hints`; `X-Twilio-Signature` rejecting missing/invalid signatures with `403` on `/twiml`, form and JSON `/sms/inbound`, and WS close `1008`, and accepting valid signatures in live mode while bypassing mock mode or disabled validation; `/ws/voice` reconnect preserving conversation turns, caller identity, and pending rollback, broadcasting `call.reconnected`, continuing without a duplicate greeting, and counting the call once in caller memory; reconnect grace-window expiry clearing the session and pending rollback; `escalate_to_human` persisting the handoff brief in SQLite, broadcasting `escalation.created`, including the configured handoff number, and posting the mocked GitHub issue comment.
