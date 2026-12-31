# SignalRoom Frontend

React 19 + Vite + TypeScript + Tailwind CSS dashboard for SignalRoom, with browser calling via `@twilio/voice-sdk` and Vitest unit tests. It streams live calls, transcripts, tool activity, incidents, and SMS summaries from the FastAPI backend.

## Local commands

```bash
npm install
npm run dev        # http://127.0.0.1:5173
npm test -- --run  # Vitest
npm run build      # TypeScript check + production build
```

## Environment variables

- `VITE_API_BASE_URL` — backend origin for HTTP requests; blank on `*.vercel.app`, where relative URLs are proxied to Render by `vercel.json`.
- `VITE_USE_SAME_ORIGIN_API` — set `true` to force same-origin `/api/...` and `/health` URLs (the Vite dev server proxies them to `http://127.0.0.1:8000`).
- `VITE_WS_URL` — direct WebSocket URL for `/ws/dashboard`; blank derives it from `VITE_API_BASE_URL`.
- `VITE_DIAL_IN_NUMBER` — dial-in number shown in the dashboard header.

`vercel.json` rewrites `/api/:path*`, `/health`, and `/sms/inbound` to the Render backend so browser HTTP calls stay same-origin on Vercel; the dashboard WebSocket connects directly. See the root [README.md](../README.md) for architecture, full setup, and judge testing steps.
