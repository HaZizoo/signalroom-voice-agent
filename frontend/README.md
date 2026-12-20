# SignalRoom Frontend

React + Vite + TypeScript + Tailwind CSS dashboard for SignalRoom. It shows live calls, transcripts, tool activity, incidents, and SMS summaries from the FastAPI backend.

## Run backend and frontend together

### 1. Start the backend (repository root)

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

### 2. Start the frontend (second terminal)

```bash
cd frontend
npm install
cp .env.example .env
npm run dev
```

Open `http://127.0.0.1:5173`.

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `VITE_API_BASE_URL` | `http://localhost:8000` | Backend origin. The dashboard WebSocket URL is derived from it (`ws://.../ws/dashboard`, or `wss://.../ws/dashboard` when the origin starts with `https://`). |
| `VITE_DIAL_IN_NUMBER` | `Not configured` | Number shown in the header as the dial-in line. |

## Checks

```bash
npm run build
```

This runs the TypeScript check and the Vite production build. The output goes to `frontend/dist/`.

## How it works

- On load, the app hydrates from `GET /api/incidents`, `GET /api/calls`, and `GET /health`.
- It opens `ws://<backend>/ws/dashboard` (or `wss://` for an `https://` backend) and reconnects automatically with backoff if the socket closes.
- `snapshot` replaces calls and incidents. Live events update calls, incidents, the transcript, tool cards, and the SMS log.
- "Call Me Now" posts to `POST /api/calls/outbound` and shows validation, rate-limit (`429`), and backend errors.
