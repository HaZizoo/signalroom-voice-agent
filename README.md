# SignalRoom

SignalRoom is a hands-free Voice AI Incident and Ops Commander. Call it on the phone. It checks service health, opens or updates incidents, and sends SMS updates while a live dashboard shows everything in real time.

## Architecture

```
Twilio ConversationRelay  ->  FastAPI (voice WebSocket /ws/voice)
                                   |
                                   v
                            LLM + Tools (diagnostics, incident board, SMS)
                                   |
                  +----------------+----------------+
                  v                                 v
            Twilio SMS / calls              React Dashboard
                                     (WebSocket /ws/dashboard)
```

- **Twilio ConversationRelay** sends caller speech to `/ws/voice` and reads replies back.
- **FastAPI** runs the voice agent loop, guardrails, and mock or live Twilio gateways.
- **LLM + Tools** checks service health, records incidents, and sends SMS messages.
- **React Dashboard** (`frontend/`) loads state from `/api/incidents` and `/api/calls`, then listens on `/ws/dashboard` for live events.

## Local run

### 1. Backend (repository root)

```bash
python -m venv .venv
# Windows (Git Bash):
source .venv/Scripts/activate
# macOS or Linux:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
# Edit .env and set OPENAI_API_KEY, LLM_BASE_URL, and LLM_MODEL.
# Keep TWILIO_MOCK_MODE=true for local testing.

python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 2. Frontend (second terminal)

```bash
cd frontend
npm install
cp .env.example .env
npm run dev
```

Open `http://127.0.0.1:5173`.

### 3. Voice CLI (no phone needed)

```bash
python scripts/simulate_call.py
```

The CLI connects to `ws://localhost:8000/ws/voice`. Type a prompt to talk to the agent. Use `/interrupt` to test barge-in and `/quit` to exit.

## Environment variables

### Backend

| Variable | Default | Purpose |
| --- | --- | --- |
| `OPENAI_API_KEY` | (required) | API key for the OpenAI-compatible LLM. |
| `LLM_BASE_URL` | (required) | Base URL of the OpenAI-compatible API. |
| `LLM_MODEL` | (required) | Model name. |
| `PUBLIC_DOMAIN` | (required) | Public host for TwiML. Must be reachable by Twilio. |
| `TWILIO_MOCK_MODE` | `true` | `true` simulates calls and SMS locally. `false` uses real Twilio. |
| `TWILIO_ACCOUNT_SID` | empty | Required when `TWILIO_MOCK_MODE=false`. |
| `TWILIO_AUTH_TOKEN` | empty | Required when `TWILIO_MOCK_MODE=false`. |
| `TWILIO_PHONE_NUMBER` | empty | E.164 number. Required when `TWILIO_MOCK_MODE=false`. |
| `CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | Comma-separated browser origins allowed to call the API. |
| `GITHUB_TOKEN` | empty | Optional GitHub token for incident issue sync. |
| `GITHUB_REPO` | empty | Optional GitHub repository in `owner/repo` format for incident issue sync. |

### Frontend

| Variable | Default | Purpose |
| --- | --- | --- |
| `VITE_API_BASE_URL` | `http://localhost:8000` | Backend origin. The dashboard WebSocket URL is derived from it. It uses `wss://` when the origin starts with `https://`. |
| `VITE_DIAL_IN_NUMBER` | `Not configured` | Number shown in the header as the dial-in line. |

## Deployment

### Backend on Render or Railway

1. Create a new Web Service from this repository.
2. Set the build command to `pip install -r requirements.txt`.
3. Set the start command to `python -m uvicorn app.main:app --host 0.0.0.0 --port $PORT`. On Render, use `$PORT`. On Railway, the platform sets `PORT` too.
4. Add the backend environment variables from the table above.
5. Set `CORS_ORIGINS` to your Vercel URL, for example `https://signalroom.vercel.app`.
6. Set `PUBLIC_DOMAIN` to your backend host without a scheme, for example `signalroom-api.onrender.com`. Twilio uses this host for `wss://<host>/ws/voice`.
7. Set `TWILIO_MOCK_MODE=false` only after you add real Twilio credentials.

### Frontend on Vercel

1. Import the repository in Vercel.
2. Set the root directory to `frontend`.
3. Use the Vite preset. Build command: `npm run build`. Output directory: `dist`.
4. Set `VITE_API_BASE_URL` to your backend `https://` URL, for example `https://signalroom-api.onrender.com`.
5. Optionally set `VITE_DIAL_IN_NUMBER`.

When `VITE_API_BASE_URL` starts with `https://`, the dashboard opens `wss://<backend-host>/ws/dashboard` automatically.

## Tests and checks

```bash
python -m pytest -q
cd frontend && npm run build
```
