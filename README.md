# SignalRoom

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Live Dashboard](https://img.shields.io/badge/Live_Dashboard-signalroom--voice--agent.vercel.app-0ea5e9)](https://signalroom-voice-agent.vercel.app)

**Autonomous Voice AI Incident Commander powered by Twilio ConversationRelay, Deepgram Flux, ElevenLabs v4 Turbo, and Groq.**

SignalRoom answers and places real phone calls, diagnoses production incidents out loud, opens and updates GitHub issues, and confirms service rollbacks by keypad. Every call, transcript line, tool call, SMS, and incident appears live in the Ops Commander dashboard: **[signalroom-voice-agent.vercel.app](https://signalroom-voice-agent.vercel.app)**.

## Architecture

```mermaid
flowchart LR
    Engineer["On-Call Engineer<br/>PSTN Phone / SMS"]
    Relay["Twilio ConversationRelay<br/>Deepgram Flux STT · ElevenLabs v4 Turbo TTS · DTMF"]
    Backend["FastAPI Backend<br/>Groq LLM Tool Loop · Silence Timer<br/>Reconnect Manager · Signature Validator"]
    SQLite[("SQLite Persistence<br/>Caller Memory + Service Fault Registry")]
    GitHub["GitHub REST API<br/>Live Issues / Comments / Auto-Close"]
    Dashboard["React Ops Commander Dashboard<br/>wss:// live telemetry"]

    Engineer <-->|"voice + SMS"| Relay
    Relay <-->|"wss:// /ws/voice"| Backend
    Backend <--> SQLite
    Backend <-->|"issues, comments, close"| GitHub
    Backend <-->|"live events + controls"| Dashboard
```

## Key Innovations & Voice-First Engineering

- **Proactive Chaos Switch alerting**: Trigger a live outage and SignalRoom queues an alert call to the on-call engineer before users report the problem.
- **Call in Browser (WebRTC)**: A mission-control card in the dashboard lets judges place a live voice call from the browser with the Twilio Voice SDK: no phone number entry and no PSTN tolls. Mute, live call timer, and DTMF `1` / `2` rollback buttons are built in; callers appear in the Activity/SMS log without sending an SMS to a phone.
- **DTMF `1` / `2` rollback guardrails**: The agent asks before every rollback. Press `1` to confirm or `2` to cancel; spoken approval also works.
- **Deepgram Flux + ElevenLabs v4 Turbo tuning**: End-of-turn threshold, speech timeout, interruption sensitivity, backchannel filtering, and speech hints are tuned in TwiML, with a valid `v4_turbo` voice and no speed suffix.
- **Multilingual mid-call switching**: Callers can speak and switch between English, German, Spanish, and French without hanging up. The agent replies in the caller's active language while incident records, tool arguments, and GitHub issues stay in English; the Active Call card shows the live language badge.
- **Persistent E.164 caller memory with LLM PII isolation**: SQLite remembers prior calls and incidents for each number, so returning callers get context and a `Returning caller` badge. The LLM only sees an opaque HMAC caller handle and non-PII memory summary; raw numbers are redacted from prompts and tool arguments, and SMS destinations resolve server-side.
- **Warm human handoff**: `escalate_to_human` stores the reason and summary, shows an amber `ESCALATED` badge on the Active Call card and transcript tool card, comments on the linked GitHub issue, and adds the optional handoff number.
- **Two-way SMS `RESOLVE` / `STATUS`**: Reply by text to check open incidents or resolve one. Resolving restores the service and auto-closes the linked GitHub issue.
- **Live TTFT and tool latency telemetry**: LLM replies show time to first token in the transcript, and every tool card shows its duration.
- **Resilient real-time transport**: The backend validates Twilio's `X-Twilio-Signature` on `/twiml`, form `/sms/inbound`, and `/ws/voice`. WebSocket reconnects restore conversation history and any pending rollback.

## 30-Second Judge Testing Guide

### Test on the live dashboard

In mock mode (`TWILIO_MOCK_MODE=true`, no Twilio credentials needed), outbound calls and SMS are simulated end-to-end.

1. Open **[signalroom-voice-agent.vercel.app](https://signalroom-voice-agent.vercel.app)** and check that the header shows **Connected**.
2. Enter your E.164 phone number in **Call Me Now**. Chaos Switch and the SMS simulator use the same number.
3. In **Chaos Switch**, pick `payments-worker`, `checkout-api`, or `auth-gateway`, then click **Trigger Live Outage**. A proactive call is queued. In live mode, Twilio calls the number you entered.
4. Watch **Live Transcript & Tool Activity** for caller and agent turns, tool cards, and TTFT timings.
5. In **Incident Board**, open the `GitHub #...` link when GitHub sync is configured. The issue is created, updated with comments, and auto-closed on resolve.
6. In mock mode, use **SMS Log** to click `STATUS` or `RESOLVE` (or type `RESOLVE INC-001`). In live mode, text `STATUS` or `RESOLVE` to the Twilio number; the simulator panel appears only in mock mode. The incident closes and the faulted service returns to healthy.

### Call in Browser (WebRTC, live Twilio mode)

1. Configure Twilio browser calling once (see [Browser calling setup](#browser-calling-setup)).
2. Open the dashboard and click **Call in Browser** in the left sidebar, then allow microphone access.
3. Talk to the agent as usual: the live timer runs while audio is connected, **Mute** silences your mic, and **1 Confirm Rollback** / **2 Cancel** send DTMF tones to the agent.
4. Because browser callers have no phone number, the SMS summary is recorded in the dashboard Activity/SMS log instead of being sent over PSTN.

In mock mode or before the API Key and TwiML App SID are set, the card shows an unobtrusive "Browser calling unavailable" note with the reason; nothing throws.

### Dial in by PSTN (live Twilio mode)

Call the number shown under **Dial-in** in the dashboard header (`VITE_DIAL_IN_NUMBER`). Tell the agent which service is failing. It checks health, opens or updates the incident, sends an SMS summary, and asks you to press `1` to confirm a rollback or `2` to cancel. Press `2` to test the guardrail; press `1` to restore the service.

## Screenshots

![SignalRoom Ops Commander dashboard overview](docs/screenshots/dashboard-overview.png)

![GitHub issue sync shown in the SignalRoom incident board](docs/screenshots/github-issue-sync.png)

## Local Setup

### Backend

```bash
python -m venv .venv
# Linux or macOS:
source .venv/bin/activate
# Windows (Git Bash):
# source .venv/Scripts/activate

pip install -r requirements.txt
cp .env.example .env
# Edit .env and set OPENAI_API_KEY, LLM_BASE_URL, and LLM_MODEL.
# Keep TWILIO_MOCK_MODE=true for local testing.

python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Runtime dependencies live in `requirements.txt` (mirrored in `pyproject.toml`). Test and lint tooling (`pytest`, `pytest-asyncio`, `httpx`, `ruff`, `mypy`) is declared in `pyproject.toml` under `[project.optional-dependencies].dev`:

```bash
pip install -e ".[dev]"
```

### Browser calling setup

1. In the Twilio Console, create an **API Key** (type: Standard) under Account > API keys & tokens. Note the SID (`SK...`) and secret; the secret is shown only once.
2. Create a **TwiML App** under Voice > TwiML > TwiML Apps, set its **Voice Request URL** to `https://<your-render-domain>/twiml` (HTTP POST), and note the App SID (`AP...`).
3. Set `TWILIO_MOCK_MODE=false`, `TWILIO_API_KEY_SID`, `TWILIO_API_KEY_SECRET`, and `TWILIO_TWIML_APP_SID` in the backend environment.
4. Optional: set `DEMO_ACCESS_TOKEN` and send it as `X-Demo-Token` when calling `POST /api/voice/token`.
5. In live mode, `POST /api/voice/token` mints a short-lived JWT (default 15 minutes, `VOICE_TOKEN_TTL_SECONDS`) with the `VoiceGrant` for that TwiML App and a server-assigned identity like `judge_<uuid>`. In mock mode or if a credential is missing, it returns HTTP 200 with `enabled: false` and a reason so the dashboard degrades cleanly.

### Frontend

```bash
cd frontend
npm install
cp .env.example .env
npm run dev
```

Open `http://127.0.0.1:5173`.

### Tests and build

```bash
pip install -e ".[dev]"
ruff check .
mypy app
python -m pytest -q

cd frontend
npm ci
npm test -- --run
npm run build
```

The same checks run in GitHub Actions on every push and pull request to `main` (`.github/workflows/ci.yml`):

- **Backend (Python 3.12):** `ruff check .`, `mypy app`, `python -m pytest -q`.
- **Frontend (Node 22):** `npm ci`, `npm test -- --run`, `npm run build`.

### Docker

```bash
cp .env.example .env   # fill in the required values, keep TWILIO_MOCK_MODE=true to start
docker compose up --build
```

The image installs only `requirements.txt`, runs `uvicorn app.main:app` as the unprivileged `signalroom` user, and stores SQLite at `/data/signalroom.db` on the `signalroom-data` volume. Set `PORT` to change the listening port. To run without Compose:

```bash
docker build -t signalroom .
docker run --rm -p 8000:8000 --env-file .env -v signalroom-data:/data signalroom
```

### Environment variables

Full defaults and examples are in [`.env.example`](.env.example).

**Backend**

| Variable | Default / example | Purpose |
| --- | --- | --- |
| `OPENAI_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | required | OpenAI-compatible LLM. Use Groq for production. |
| `LLM_FALLBACK_MODEL` | empty | Optional model for one immediate retry when a 429 rate limit hits. |
| `PUBLIC_DOMAIN` | required | Public host used to build `wss://<host>/ws/voice` in TwiML. |
| `PUBLIC_BASE_URL` | empty (`https://{PUBLIC_DOMAIN}`) | Public HTTPS origin used to rebuild signed Twilio request URLs. |
| `TWILIO_MOCK_MODE` | `true` | `true` simulates calls and SMS. `false` sends real Twilio traffic. |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER` | empty | Required when `TWILIO_MOCK_MODE=false`. |
| `TWILIO_API_KEY_SID`, `TWILIO_API_KEY_SECRET` | empty | Twilio API Key used to mint browser Voice SDK tokens. |
| `TWILIO_TWIML_APP_SID` | empty | TwiML App whose Voice Request URL is `https://<your-render-domain>/twiml`. |
| `VOICE_TOKEN_TTL_SECONDS` | `900` | Lifetime of minted browser voice tokens. |
| `TWILIO_TRANSCRIPTION_PROVIDER`, `TWILIO_SPEECH_MODEL` | `Deepgram`, `flux` | Streaming STT provider and model. |
| `TWILIO_EOT_THRESHOLD`, `TWILIO_SPEECH_TIMEOUT` | `0.8`, `3000` | End-of-turn confidence threshold and speech timeout in ms. |
| `TWILIO_TTS_PROVIDER`, `TWILIO_TTS_VOICE` | `ElevenLabs`, `UgBBYS2sOqTuMpoF3BR0-v4_turbo` | ElevenLabs v4 Turbo voice. Never append a speed suffix. |
| `TWILIO_INTERRUPT_SENSITIVITY`, `TWILIO_IGNORE_BACKCHANNEL`, `TWILIO_SPEECH_HINTS` | `medium`, `true`, service and domain hints | Barge-in sensitivity, backchannel filtering, and recognition hints. |
| `CONVERSATION_RELAY_MULTILINGUAL` | `true` | Enables multilingual TwiML and mid-call language switching when Deepgram STT + ElevenLabs TTS are configured; `false` is an instant single-language kill-switch. |
| `CONVERSATION_RELAY_LANGUAGE_HINTS` | `en-US,de-DE,es-ES,fr-FR` | Comma-separated BCP-47 language codes exposed as `<Language>` children and allowed for live switching. |
| `TWILIO_VALIDATE_SIGNATURES` | `true` when live, `false` in mock | Validate `X-Twilio-Signature` on `/twiml`, form `/sms/inbound`, and `/ws/voice`. |
| `ESCALATION_PHONE_NUMBER` | empty | Optional E.164 handoff number for `escalate_to_human`. |
| `GITHUB_TOKEN`, `GITHUB_REPO` | empty | GitHub issue sync. `GITHUB_REPO` uses `owner/repo`. |
| `CALLER_HASH_SALT` | empty (built-in dev fallback) | Optional HMAC-SHA256 salt for opaque caller handles sent to the LLM. Set a private value in production. |
| `CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | Comma-separated browser origins allowed to call the API. |
| `SIGNALROOM_DB_PATH` | `./signalroom.db` | SQLite database file. The Docker image sets `/data/signalroom.db`. |
| `OUTBOUND_GLOBAL_RPM` | `5` | Global outbound calls per minute, shared by `/api/calls/outbound` and `/api/chaos/trigger`. |
| `OUTBOUND_DAILY_CAP` | `50` | Maximum outbound calls per UTC day across both outbound entry points. |
| `ALLOWED_PHONE_PREFIXES` | empty (all prefixes) | Comma-separated E.164 country prefixes allowed for outbound calls, e.g. `+1,+49`. Other destinations return `403 phone_prefix_not_allowed`. |
| `DEMO_ACCESS_TOKEN` | empty (disabled) | When set, `/api/calls/outbound`, `/api/chaos/trigger`, and `/api/voice/token` require `X-Demo-Token: <token>` or `Authorization: Bearer <token>`. |

**Frontend** ([`frontend/.env.example`](frontend/.env.example))

| Variable | Default | Purpose |
| --- | --- | --- |
| `VITE_API_BASE_URL` | `http://localhost:8000` (blank on `*.vercel.app`) | Backend origin for HTTP requests. On `*.vercel.app` it defaults to same-origin relative URLs proxied to Render by `frontend/vercel.json`. |
| `VITE_USE_SAME_ORIGIN_API` | `false` | Set to `true` to force same-origin relative HTTP URLs (`/api/...`, `/health`) in any environment; the Vite dev server proxies them to `http://127.0.0.1:8000`. |
| `VITE_WS_URL` | blank | Full direct WebSocket URL for `/ws/dashboard` (e.g. `wss://signalroom-voice-agent.onrender.com/ws/dashboard`). Blank derives it from `VITE_API_BASE_URL`, falling back to Render `wss://` on `*.vercel.app`. |
| `VITE_DIAL_IN_NUMBER` | `Not configured` | Dial-in number shown in the header. |

### Keep-alive

`.github/workflows/keep-alive.yml` calls `GET /health` every 10 minutes on the default branch to keep the Render free-tier backend warm during judging. It uses `https://signalroom-voice-agent.onrender.com/health` by default. Set the repository variable `SIGNALROOM_HEALTH_URL` to override the URL.

MIT licensed. See [LICENSE](LICENSE).
