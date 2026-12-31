import { useEffect, useState } from 'react';
import type { BrowserCallState } from '../lib/browserCall';
import { useBrowserCall } from '../lib/browserCall';
import { formatDuration } from '../lib/format';

interface BrowserCallCardProps {
  apiBaseUrl: string;
  enabled?: boolean | null;
  reason?: string | null;
}

const STATUS_LABEL: Record<BrowserCallState, string> = {
  idle: 'Ready · browser audio idle',
  connecting: 'Connecting audio…',
  connected: 'Audio live',
  disconnecting: 'Ending call…',
  unavailable: 'Browser calling unavailable',
  error: 'Call failed',
};

const STATUS_DOT: Record<BrowserCallState, string> = {
  idle: 'bg-slate-500',
  connecting: 'animate-pulse bg-amber-400',
  connected: 'animate-pulse bg-emerald-400',
  disconnecting: 'animate-pulse bg-slate-400',
  unavailable: 'bg-slate-600',
  error: 'bg-rose-500',
};

export function BrowserCallCard({ apiBaseUrl, enabled, reason: unavailableReason }: BrowserCallCardProps) {
  const {
    state,
    muted,
    error,
    reason,
    connectedAt,
    startCall,
    hangUp,
    toggleMute,
    sendDigit,
  } = useBrowserCall(apiBaseUrl, { enabled, reason: unavailableReason });
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (state !== 'connected') return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [state, connectedAt]);

  const elapsedSeconds =
    state === 'connected' && connectedAt !== null
      ? Math.max(0, Math.floor((now - connectedAt) / 1000))
      : 0;
  const inCall = state === 'connected' || state === 'connecting' || state === 'disconnecting';
  const callDisabled = state === 'disconnecting' || state === 'unavailable';

  let primaryLabel = 'Call in Browser';
  if (state === 'disconnecting') primaryLabel = 'Hanging Up…';
  else if (inCall) primaryLabel = 'Hang Up';

  const primaryClasses = inCall
    ? 'bg-rose-600 text-white hover:bg-rose-500'
    : 'bg-cyan-500 text-slate-950 hover:bg-cyan-400';

  return (
    <section className="shrink-0 rounded-xl border border-cyan-500/30 bg-slate-900/60 p-3 shadow-lg shadow-black/20">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <h2 className="min-w-0 text-sm font-semibold uppercase tracking-[0.14em] text-cyan-100">
          Browser Call
        </h2>
        <span className="rounded border border-cyan-500/40 px-1.5 py-0.5 font-mono text-[10px] text-cyan-300">
          WEBRTC
        </span>
      </div>

      <div className="mb-2 flex items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-950/70 px-3 py-1.5">
        <span className="flex min-w-0 items-center gap-2 text-xs text-slate-300">
          <span className={`h-2 w-2 shrink-0 rounded-full ${STATUS_DOT[state]}`} />
          <span className="truncate">{STATUS_LABEL[state]}</span>
        </span>
        {state === 'connected' && (
          <span className="shrink-0 font-mono text-lg font-semibold text-slate-50">
            {formatDuration(elapsedSeconds)}
          </span>
        )}
      </div>

      <button
        type="button"
        onClick={() => {
          if (inCall) {
            void hangUp();
          } else {
            void startCall();
          }
        }}
        disabled={callDisabled}
        className={`w-full rounded-lg px-3 py-2 text-sm font-semibold transition disabled:cursor-not-allowed disabled:bg-slate-700 disabled:text-slate-400 ${primaryClasses}`}
      >
        {primaryLabel}
      </button>

      {state === 'connected' && (
        <div className="mt-3 space-y-2">
          <button
            type="button"
            onClick={() => void toggleMute()}
            aria-pressed={muted}
            className={`w-full rounded-lg border px-3 py-1.5 text-xs font-semibold transition ${
              muted
                ? 'border-amber-400/50 bg-amber-400/10 text-amber-200 hover:bg-amber-400/20'
                : 'border-slate-700 bg-slate-800/70 text-slate-100 hover:border-cyan-400/60 hover:text-cyan-200'
            }`}
          >
            {muted ? 'Unmute' : 'Mute'}
          </button>

          <div className="grid grid-cols-2 gap-2">
            <button
              type="button"
              onClick={() => sendDigit('1')}
              title="Send DTMF 1 to confirm the pending rollback"
              className="inline-flex items-center justify-center gap-1 rounded-md border border-emerald-500/40 bg-emerald-500/10 px-2 py-1.5 text-[11px] font-semibold text-emerald-200 transition hover:bg-emerald-500/20"
            >
              <span className="font-mono">1</span>
              <span>Confirm Rollback</span>
            </button>
            <button
              type="button"
              onClick={() => sendDigit('2')}
              title="Send DTMF 2 to cancel the pending rollback"
              className="inline-flex items-center justify-center gap-1 rounded-md border border-rose-500/40 bg-rose-500/10 px-2 py-1.5 text-[11px] font-semibold text-rose-200 transition hover:bg-rose-500/20"
            >
              <span className="font-mono">2</span>
              <span>Cancel</span>
            </button>
          </div>
          <p className="text-[10px] leading-relaxed text-slate-500">
            Keypad tones go to the live agent: 1 approves a rollback, 2 cancels it.
          </p>
        </div>
      )}

      {error && (
        <div
          role="alert"
          className="mt-3 rounded-lg border border-rose-500/50 bg-rose-500/10 px-3 py-2 text-xs leading-relaxed text-rose-200"
        >
          {error}
        </div>
      )}
      {state === 'unavailable' && reason && (
        <div className="mt-3 rounded-lg border border-slate-700 bg-slate-950/60 px-3 py-2 text-xs leading-relaxed text-slate-400">
          {reason}
        </div>
      )}
      {!inCall && state !== 'unavailable' && (
        <p className="mt-1.5 text-[10px] leading-snug text-slate-500">
          Uses your browser microphone. No phone number or international tolls.
        </p>
      )}
    </section>
  );
}
