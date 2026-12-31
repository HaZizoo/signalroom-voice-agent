# SignalRoom — Voice-First AI SRE Incident Commander

[![CI](https://github.com/HaZizoo/signalroom-voice-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/HaZizoo/signalroom-voice-agent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Live Dashboard](https://img.shields.io/badge/Live_Dashboard-signalroom--voice--agent.vercel.app-0ea5e9)](https://signalroom-voice-agent.vercel.app)

SignalRoom is a voice-first AI SRE incident commander that answers and places real phone calls, diagnoses production incidents out loud, opens and updates GitHub issues, and confirms service rollbacks by keypad. Every call, transcript line, tool call, SMS, and incident streams live into the Ops Commander dashboard with no login wall.

- **Live dashboard:** [signalroom-voice-agent.vercel.app](https://signalroom-voice-agent.vercel.app)
- **Demo video (<3 min):** _link pending_ <!-- Add YouTube demo URL before submission -->
- **License:** [MIT](LICENSE)
- **Stack:** Twilio ConversationRelay (Deepgram Flux + ElevenLabs v4 Turbo) · Groq LLM · FastAPI · SQLite · React 19 + Vite · Vercel + Render

## 30-Second Judge Testing Guide

Both paths run against the live dashboard with **no account, no signup, and no login wall**. The keep-alive workflow pings the Render backend every 10 minutes so it stays warm during judging.

### Path A — 1-Click Browser Call (WebRTC)

1. Open **[signalroom-voice-agent.vercel.app](https://signalroom-voice-agent.vercel.app)** and wait for the green **Connected** badge in the header (the live `wss://` dashboard stream).
2. Click **Call in Browser** in the left sidebar and allow microphone access. The dashboard mints a short-lived token from `POST /api/voice/token` and places a WebRTC call with `@twilio/voice-sdk`: no phone number, no PSTN toll, no install.
3. Say **"payments-worker is down."** The agent checks service health, opens an incident, creates or updates the GitHub issue, sends the SMS summary, and proposes a rollback. Click **1 Confirm Rollback** (or press keypad `1`) to restore the service, or **2 Cancel** to exercise the guardrail.
4. Watch **Live Transcript & Tool Activity** for caller/agent turns, tool cards, and TTFT timings, and **Incident Board** for the GitHub issue link. Browser callers have no phone number, so the SMS summary lands in the dashboard Activity/SMS log instead of going out over PSTN.

### Path B — Proactive Chaos Switch Outbound Call + Two-Way SMS

1. Enter your mobile number in E.164 format (for example `+15550100001`) in **Call Me Now**. Chaos Switch reuses this same number.
2. In **Chaos Switch**, select `payments-worker`, `checkout-api`, or `auth-gateway`, then click **Trigger Live Outage**. The service flips to an outage and SignalRoom calls you proactively, before any user reports the problem.
3. Answer the call and ask what is failing. Follow the diagnosis; when the agent asks to roll back, press `2` to test the cancel path or `1` to confirm and restore the service.
4. Text **`STATUS`** to the Twilio number shown under **Dial-in** in the dashboard header to list your open incidents. Text **`RESOLVE`** (or `RESOLVE INC-001`) to close the incident: SignalRoom replies by SMS, restores the service, and auto-closes the linked GitHub issue.
5. **No phone handy?** With `TWILIO_MOCK_MODE=true` (the local default), outbound calls and SMS are simulated end to end in the dashboard, the **SMS Log** exposes `STATUS` / `RESOLVE` buttons, and the Browser Call card explains that browser calling needs live Twilio credentials.

## Architecture

```mermaid
flowchart LR
    Caller["Caller<br/>PSTN Phone / WebRTC Browser Call<br/>via @twilio/voice-sdk"]
    Relay["Twilio &lt;ConversationRelay&gt;<br/>Deepgram Flux STT + ElevenLabs v4 TTS<br/>Multilingual multi · DTMF · Barge-In"]
    Backend["FastAPI Backend on Render<br/>/twiml · /ws/voice · /api/voice/token<br/>/sms/inbound · /ws/dashboard"]
    Agent["Voice Agent Orchestrator<br/>Groq LLM + Deterministic Non-LLM Fallback<br/>PII HMAC Isolation + Spoken Normalizer"]
    Side["Real Side Effects &amp; Persistence<br/>GitHub Issues REST API · Two-Way Twilio SMS<br/>Live Fault-Injection Target · SQLite Caller Memory"]
    Console["React 19 / Vite Ops Console on Vercel<br/>Same-origin REST proxy via vercel.json<br/>Direct wss:// live dashboard stream"]

    Caller -->|"PSTN call / WebRTC audio"| Relay
    Relay -->|"wss:// /ws/voice"| Backend
    Backend -->|"transcript, tool calls"| Agent
    Agent -->|"validated tools"| Side
    Side -->|"incidents, service state, SMS, calls"| Backend
    Backend -->|"events over /ws/dashboard"| Console
    Console -->|"REST + /api/voice/token via vercel.json"| Backend
```

## Production Engineering Highlights

- **Deepgram Flux turn-taking + ElevenLabs v4 spoken normalization.** `/twiml` emits Flux-only turn-taking attributes (`eotThreshold=0.8`, `speechTimeout=3000`, `ignoreBackchannel=true`), barge-in sensitivity, echo prompt filtering, service/domain speech hints, and a `v4_turbo` ElevenLabs voice with no speed suffix. Before anything is spoken, the spoken normalizer expands service names (`payments-worker` → "payments worker"), turns digits into words, and collapses repeated text.
- **DTMF `1` / `2` rollback guardrail.** The agent never rolls back unprompted: the model's first `rollback_service` call only arms a pending confirmation server-side. DTMF `1` (or spoken approval) executes the rollback; DTMF `2` cancels it. Any other digit is ignored, and WebSocket reconnects restore both history and the pending confirmation.
- **Caller PII isolation with HMAC handles.** Phone numbers stay in SQLite. The LLM only ever sees an opaque HMAC-SHA256 caller handle (`CALLER_HASH_SALT`) and a non-PII memory summary; raw numbers are redacted from prompts and tool arguments, and SMS destinations are resolved server-side from the verified session caller.
- **Multilingual mid-call switching.** `transcriptionLanguage="multi"` and `ttsLanguage="multi"` plus per-language `<Language>` children (default `en-US, de-DE, es-ES, fr-FR`) let callers speak and switch languages without hanging up. Incident records, tool arguments, and GitHub issues stay in English, and the Active Call card shows the live language badge.
- **Deterministic non-LLM outage fallback.** If the primary model and the optional `LLM_FALLBACK_MODEL` both fail or rate-limit, a rules-based responder answers from live state: it reports degraded services, arms or confirms rollbacks, cancels them, and escalates to a human without calling an LLM.
- **Warm human handoff brief.** `escalate_to_human` stores the reason and summary, shows an amber `ESCALATED` badge on the Active Call card and transcript tool card, comments the brief on the linked GitHub issue, and records the optional `ESCALATION_PHONE_NUMBER`. It never hangs up on the caller.
- **Real GitHub Issues + two-way SMS.** With `GITHUB_TOKEN` and `GITHUB_REPO` set, incidents create real GitHub issues, append status comments, and auto-close on resolve (by voice or by SMS). `send_sms_summary` sends through Twilio; `STATUS` and `RESOLVE` replies on `/sms/inbound` close incidents and restore the faulted service.
- **Automated tests and CI.** **112 pytest tests** (backend) and **37 Vitest tests across 3 files** (frontend), currently all passing. GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs `ruff check .`, `mypy app`, `python -m pytest -q` on Python 3.12 and `npm ci`, `npm test -- --run`, `npm run build` on Node 22 for every push and pull request to `main`.

## Live Twilio Go-Live Checklist & Local Setup

### Run locally

Requires Python 3.11+ (CI uses 3.12) and Node 20+ (CI uses 22).

```bash
python -m venv .venv
# Linux or macOS:
source .venv/bin/activate
# Windows (Git Bash):
# source .venv/Scripts/activate

pip install -r requirements.txt
pip install -e ".[dev]"     # pytest, pytest-asyncio, httpx, ruff, mypy

cp .env.example .env
# Edit .env: set OPENAI_API_KEY, LLM_BASE_URL, LLM_MODEL
# (any OpenAI-compatible endpoint works; point LLM_BASE_URL at Groq in production).
# Keep TWILIO_MOCK_MODE=true for local testing.

python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

```bash
cd frontend
npm install
cp .env.example .env
npm run dev
```

Open **http://127.0.0.1:5173**. In mock mode the dashboard runs the full call and SMS flow without any Twilio credentials.

### Run the checks

```bash
python -m ruff check .
mypy app
python -m pytest -q

cd frontend
npm test -- --run
npm run build
```

### Twilio go-live checklist

- [ ] **Deploy the backend (Render)** with `OPENAI_API_KEY` (Groq key), `LLM_BASE_URL=https://api.groq.com/openai/v1`, `LLM_MODEL`, `PUBLIC_DOMAIN=<render-host>`, `TWILIO_MOCK_MODE=false`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER` (E.164), and `CORS_ORIGINS` including the Vercel origin. `PUBLIC_DOMAIN` is the Render host, not the Vercel host: it is embedded in the `wss://<host>/ws/voice` URL inside the ConversationRelay TwiML. Data persists at `SIGNALROOM_DB_PATH` (`/data/signalroom.db` in Docker; attach a persistent disk on Render).
- [ ] **Voice webhook on the Twilio number:** `POST https://<render-host>/twiml`. Inbound dial-in calls hit it, and outbound calls from `/api/calls/outbound` and `/api/chaos/trigger` dial the same URL. It returns `<Connect><ConversationRelay ...>` with Deepgram Flux STT, ElevenLabs v4 Turbo TTS, and the `<Language>` children.
- [ ] **Messaging webhook on the same number:** `POST https://<render-host>/sms/inbound` handles `STATUS` / `RESOLVE` replies and answers with TwiML SMS.
- [ ] **Browser Call (WebRTC):** in the Twilio Console create an **API Key** (Standard) and a **TwiML App** whose Voice Request URL is `POST https://<render-host>/twiml`. Set `TWILIO_API_KEY_SID`, `TWILIO_API_KEY_SECRET`, and `TWILIO_TWIML_APP_SID`. `POST /api/voice/token` then mints a short-lived `VoiceGrant` JWT (default 15 minutes, `VOICE_TOKEN_TTL_SECONDS=900`) for a server-assigned `judge_<uuid>` identity; if credentials are missing it returns HTTP 200 with `enabled: false` and a reason so the card degrades cleanly.
- [ ] **Signature validation:** leave `TWILIO_VALIDATE_SIGNATURES` unset in live mode so it defaults to `true` and validates `X-Twilio-Signature` on `/twiml`, form `/sms/inbound`, and `/ws/voice`. Set `PUBLIC_BASE_URL` if the public HTTPS origin differs from what Render forwards.
- [ ] **Deploy the frontend (Vercel, root directory `frontend`):** `frontend/vercel.json` rewrites `/api/*`, `/health`, and `/sms/inbound` to the Render backend, while the dashboard WebSocket connects directly. Set `VITE_WS_URL=wss://<render-host>/ws/dashboard` and `VITE_DIAL_IN_NUMBER=<Twilio E.164 number>`.
- [ ] **Optional services:** `GITHUB_TOKEN` + `GITHUB_REPO` (`owner/repo`) for real GitHub issues, `ESCALATION_PHONE_NUMBER` for handoff notes, `CALLER_HASH_SALT` for production HMAC handles. Leave `DEMO_ACCESS_TOKEN` blank for a public judge demo: when set, `/api/calls/outbound`, `/api/chaos/trigger`, and `/api/voice/token` require `X-Demo-Token` or `Authorization: Bearer`, which the dashboard does not send.

## Screenshots

![SignalRoom Ops Commander dashboard overview](docs/screenshots/dashboard-overview.png)

*Ops Commander dashboard with live calls, transcript, tool activity, and the incident board.*

![GitHub issue sync shown in the SignalRoom incident board](docs/screenshots/github-issue-sync.png)

*GitHub issue sync reflected in the SignalRoom incident board.*

## Environment Reference

Full defaults and examples live in [`.env.example`](.env.example) and [`frontend/.env.example`](frontend/.env.example).

### Backend

| Variable | Default / example | Purpose |
| --- | --- | --- |
| `OPENAI_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | required | OpenAI-compatible LLM. Use Groq in production. |
| `LLM_FALLBACK_MODEL` | empty | Optional model for one immediate retry on a 429 or primary-model failure. |
| `PUBLIC_DOMAIN` | required | Public host used to build `wss://<host>/ws/voice` in TwiML. |
| `PUBLIC_BASE_URL` | empty (`https://{PUBLIC_DOMAIN}`) | Public HTTPS origin used to rebuild signed Twilio request URLs. |
| `TWILIO_MOCK_MODE` | `true` | `true` simulates calls and SMS. `false` sends real Twilio traffic. |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER` | empty | Required when `TWILIO_MOCK_MODE=false`. |
| `TWILIO_API_KEY_SID`, `TWILIO_API_KEY_SECRET` | empty | Twilio API Key used to mint browser Voice SDK tokens. |
| `TWILIO_TWIML_APP_SID` | empty | TwiML App whose Voice Request URL is `https://<render-host>/twiml`. |
| `VOICE_TOKEN_TTL_SECONDS` | `900` | Lifetime of minted browser voice tokens. |
| `TWILIO_TRANSCRIPTION_PROVIDER`, `TWILIO_SPEECH_MODEL` | `Deepgram`, `flux` | Streaming STT provider and model. |
| `TWILIO_EOT_THRESHOLD`, `TWILIO_SPEECH_TIMEOUT` | `0.8`, `3000` | Flux end-of-turn confidence (0.5–0.9) and speech timeout in ms. |
| `TWILIO_TTS_PROVIDER`, `TWILIO_TTS_VOICE` | `ElevenLabs`, `UgBBYS2sOqTuMpoF3BR0-v4_turbo` | ElevenLabs v4 Turbo voice. Never append a speed suffix. |
| `TWILIO_INTERRUPT_SENSITIVITY`, `TWILIO_IGNORE_BACKCHANNEL`, `TWILIO_SPEECH_HINTS` | `medium`, `true`, service hints | Barge-in sensitivity, backchannel filtering, recognition hints. |
| `CONVERSATION_RELAY_ECHO_FILTERING` | `true` | Suppresses speakerphone echo so it cannot trigger false barge-in. |
| `CONVERSATION_RELAY_MULTILINGUAL` | `true` | Enables `multi` TwiML and mid-call switching; `false` is a single-language kill-switch. |
| `CONVERSATION_RELAY_LANGUAGE_HINTS` | `en-US,de-DE,es-ES,fr-FR` | BCP-47 codes exposed as `<Language>` children and allowed for live switching. |
| `TWILIO_VALIDATE_SIGNATURES` | `true` live, `false` mock | Validates `X-Twilio-Signature` on `/twiml`, form `/sms/inbound`, and `/ws/voice`. |
| `CALL_SILENCE_PROMPT_SECONDS` | `14.0` | App-level silence check-in delay; `<= 0` disables the silence timer. |
| `ESCALATION_PHONE_NUMBER` | empty | Optional E.164 handoff number recorded with `escalate_to_human`. |
| `GITHUB_TOKEN`, `GITHUB_REPO` | empty | GitHub issue sync; `GITHUB_REPO` uses `owner/repo`. |
| `CALLER_HASH_SALT` | empty (dev fallback) | HMAC-SHA256 salt for opaque caller handles sent to the LLM. Set a private value in production. |
| `CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | Browser origins allowed to call the API. |
| `SIGNALROOM_DB_PATH` | `<project root>/signalroom.db` | SQLite database file. The Docker image uses `/data/signalroom.db`. |
| `OUTBOUND_GLOBAL_RPM` | `5` | Global outbound calls per minute shared by `/api/calls/outbound` and `/api/chaos/trigger`. |
| `OUTBOUND_DAILY_CAP` | `50` | Maximum outbound calls per UTC day across both outbound entry points. |
| `ALLOWED_PHONE_PREFIXES` | empty (all prefixes) | Comma-separated E.164 country prefixes allowed for outbound calls, e.g. `+1,+49`. |
| `DEMO_ACCESS_TOKEN` | empty (disabled) | When set, outbound actions and `/api/voice/token` require `X-Demo-Token` or `Authorization: Bearer`. Leave blank for public demos. |

### Frontend

| Variable | Default | Purpose |
| --- | --- | --- |
| `VITE_API_BASE_URL` | `http://localhost:8000` (blank on `*.vercel.app`) | Backend origin for HTTP requests. On `*.vercel.app` it defaults to same-origin relative URLs proxied to Render by `frontend/vercel.json`. |
| `VITE_USE_SAME_ORIGIN_API` | `false` | Force same-origin relative HTTP URLs (`/api/...`, `/health`); the Vite dev server proxies them to `http://127.0.0.1:8000`. |
| `VITE_WS_URL` | blank | Full direct WebSocket URL for `/ws/dashboard` (for example `wss://<render-host>/ws/dashboard`). Blank derives it from `VITE_API_BASE_URL`, falling back to the Render `wss://` URL on `*.vercel.app`. |
| `VITE_DIAL_IN_NUMBER` | `Not configured` | Dial-in number shown in the header. |

## Docker

```bash
cp .env.example .env   # fill in required values; keep TWILIO_MOCK_MODE=true to start
docker compose up --build
```

The image installs only `requirements.txt`, runs `uvicorn app.main:app` as the unprivileged `signalroom` user, and stores SQLite at `/data/signalroom.db` on the `signalroom-data` volume. Set `PORT` to change the listening port.

```bash
docker build -t signalroom .
docker run --rm -p 8000:8000 --env-file .env -v signalroom-data:/data signalroom
```

## Keep-Alive

[`.github/workflows/keep-alive.yml`](.github/workflows/keep-alive.yml) calls `GET /health` every 10 minutes on the default branch to keep the Render free-tier backend warm during judging. It targets `https://signalroom-voice-agent.onrender.com/health`; set the repository variable `SIGNALROOM_HEALTH_URL` to override it.

MIT licensed. See [LICENSE](LICENSE).
