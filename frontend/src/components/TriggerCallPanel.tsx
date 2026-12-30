import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import type { CallRecord, Escalation } from '../types';
import {
  callStatusClasses,
  extractErrorMessage,
  formatClock,
  formatDuration,
} from '../lib/format';

interface TriggerCallPanelProps {
  apiBaseUrl: string;
  calls: CallRecord[];
  escalations: Record<string, Escalation>;
  phone: string;
  onPhoneChange: (value: string) => void;
  avgTtftMs: number | null;
  active: boolean;
  onActionStart: () => void;
}

export function TriggerCallPanel({
  apiBaseUrl,
  calls,
  escalations,
  phone,
  onPhoneChange,
  avgTtftMs,
  active,
  onActionStart,
}: TriggerCallPanelProps) {
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    if (!active) {
      setError(null);
      setNotice(null);
    }
  }, [active]);

  const activeCall =
    calls.find((call) => call.status === 'in_progress') ??
    calls.find((call) => call.status === 'queued') ??
    calls[0] ??
    null;
  const activeEscalation = activeCall
    ? escalations[activeCall.provider_call_sid] ?? null
    : null;

  let elapsedSeconds = 0;
  if (activeCall) {
    const start = Date.parse(activeCall.connected_at ?? activeCall.started_at);
    const end = activeCall.ended_at ? Date.parse(activeCall.ended_at) : now;
    if (!Number.isNaN(start) && !Number.isNaN(end)) {
      elapsedSeconds = Math.max(0, Math.floor((end - start) / 1000));
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    onActionStart();

    const toNumber = phone.trim();
    setError(null);
    setNotice(null);
    if (!toNumber) {
      setError('Enter a phone number in E.164 format, for example +15550100001.');
      return;
    }

    setSubmitting(true);
    try {
      const response = await fetch(`${apiBaseUrl}/api/calls/outbound`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ to_number: toNumber }),
      });

      let payload: unknown = null;
      try {
        payload = await response.json();
      } catch {
        payload = null;
      }

      if (response.status === 202) {
        setNotice(`Outbound call queued for ${toNumber}.`);
      } else if (response.status === 429) {
        const retryAfter = response.headers.get('Retry-After');
        const message =
          extractErrorMessage(payload) ?? 'Too many outbound calls to this number.';
        setError(
          retryAfter
            ? `${message} Rate limit resets in ${retryAfter} seconds.`
            : message,
        );
      } else if (response.status === 422) {
        setError('Enter a valid E.164 phone number, for example +15550100001.');
      } else {
        setError(extractErrorMessage(payload) ?? `Request failed with status ${response.status}.`);
      }
    } catch {
      setError(`Cannot reach the backend at ${apiBaseUrl}.`);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="flex shrink-0 flex-col gap-4">
      <section className="shrink-0 rounded-xl border border-slate-800 bg-slate-900/60 p-4 shadow-lg shadow-black/20">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h2 className="min-w-0 text-sm font-semibold uppercase tracking-[0.14em] text-slate-200">
            Call Me Now
          </h2>
          <span className="rounded border border-slate-700 px-1.5 py-0.5 font-mono text-[10px] text-slate-400">
            OUTBOUND
          </span>
        </div>

        <form onSubmit={handleSubmit} className="space-y-3">
          <label htmlFor="phone-number" className="block text-xs text-slate-400">
            Phone number (E.164)
          </label>
          <input
            id="phone-number"
            name="to_number"
            type="tel"
            autoComplete="tel"
            placeholder="+15550100001"
            value={phone}
            onChange={(event) => onPhoneChange(event.target.value)}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-sm text-slate-100 placeholder:text-slate-600 focus:border-cyan-400 focus:outline-none focus:ring-1 focus:ring-cyan-400"
          />
          <button
            type="submit"
            disabled={submitting}
            className="w-full rounded-lg bg-cyan-500 px-3 py-2 text-sm font-semibold text-slate-950 transition hover:bg-cyan-400 disabled:cursor-not-allowed disabled:bg-slate-700 disabled:text-slate-400"
          >
            {submitting ? 'Dialing…' : 'Call Me Now'}
          </button>
        </form>

        {active && error && (
          <div
            role="alert"
            className="mt-3 rounded-lg border border-rose-500/50 bg-rose-500/10 px-3 py-2 text-xs leading-relaxed text-rose-200"
          >
            {error}
          </div>
        )}
        {active && notice && !error && (
          <div className="mt-3 rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-3 py-2 text-xs leading-relaxed text-emerald-200">
            {notice}
          </div>
        )}
      </section>

      <section className="flex shrink-0 flex-col rounded-xl border border-slate-800 bg-slate-900/60 p-4 shadow-lg shadow-black/20">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h2 className="min-w-0 text-sm font-semibold uppercase tracking-[0.14em] text-slate-200">
            Active Call
          </h2>
          <div className="flex min-w-0 flex-wrap items-center justify-end gap-1.5">
            {avgTtftMs !== null && (
              <span className="rounded-full border border-sky-400/40 bg-sky-400/10 px-2 py-0.5 font-mono text-[10px] text-sky-200">
                AVG TTFT {avgTtftMs} ms
              </span>
            )}
            {activeCall?.returning_caller && (
              <span className="rounded-full border border-violet-400/40 bg-violet-400/10 px-2 py-0.5 font-mono text-[10px] uppercase text-violet-200">
                Returning caller
                {(activeCall.prior_call_count ?? 0) > 0
                  ? ` · ${(activeCall.prior_call_count ?? 0) + 1}x`
                  : ''}
              </span>
            )}
            {activeCall && (
              <span
                title="Active caller language"
                className="rounded-full border border-cyan-400/30 bg-cyan-400/10 px-2 py-0.5 font-mono text-[10px] font-semibold tracking-wide text-cyan-200"
              >
                {(activeCall.language ?? 'en-US').toUpperCase()}
              </span>
            )}
            {activeCall && (
              <span
                className={`rounded-full border px-2 py-0.5 font-mono text-[10px] uppercase ${callStatusClasses(activeCall.status)}`}
              >
                {activeCall.status}
              </span>
            )}
            {activeEscalation && (
              <span className="rounded-full border border-amber-400/60 bg-amber-400/20 px-2 py-0.5 font-mono text-[10px] font-semibold uppercase text-amber-200">
                ESCALATED
              </span>
            )}
          </div>
        </div>

        {activeEscalation && (
          <div className="mb-3 rounded-lg border border-amber-400/40 bg-amber-400/10 px-3 py-2">
            <p className="text-[10px] font-semibold uppercase tracking-wide text-amber-300">
              Escalated to human
            </p>
            <p className="mt-0.5 break-words text-xs leading-relaxed text-amber-100">
              {activeEscalation.reason}
            </p>
          </div>
        )}

        {activeCall === null ? (
          <p className="text-xs text-slate-500">
            No call yet. Trigger a Live Outage or click Call Me Now.
          </p>
        ) : (
          <div className="space-y-3 text-xs">
            <div className="rounded-lg border border-slate-800 bg-slate-950/70 p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="uppercase tracking-wide text-slate-500">
                  {activeCall.connected_at ? 'Elapsed' : 'Duration'}
                </span>
                <span className="font-mono text-2xl font-semibold text-slate-50">
                  {formatDuration(elapsedSeconds)}
                </span>
              </div>
              <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-slate-800">
                <div
                  className="h-full rounded-full bg-cyan-400 transition-all duration-1000"
                  style={{ width: `${Math.min(100, (elapsedSeconds / 240) * 100)}%` }}
                />
              </div>
              <p className="mt-1 text-right text-[10px] text-slate-500">240 second limit</p>
            </div>

            <dl className="space-y-2">
              <div>
                <dt className="text-[10px] uppercase tracking-wide text-slate-500">callSid</dt>
                <dd className="break-all font-mono text-slate-200">
                  {activeCall.provider_call_sid}
                </dd>
              </div>
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <dt className="text-[10px] uppercase tracking-wide text-slate-500">Direction</dt>
                  <dd className="text-slate-200">
                    {activeCall.direction} · {activeCall.mode}
                  </dd>
                </div>
                <div>
                  <dt className="text-[10px] uppercase tracking-wide text-slate-500">Started</dt>
                  <dd className="font-mono text-slate-200">{formatClock(activeCall.started_at)}</dd>
                </div>
              </div>
              <div>
                <dt className="text-[10px] uppercase tracking-wide text-slate-500">Number</dt>
                <dd className="break-all font-mono text-slate-200">
                  {activeCall.to_number ?? activeCall.from_number ?? '—'}
                </dd>
              </div>
              {activeCall.end_reason && (
                <div>
                  <dt className="text-[10px] uppercase tracking-wide text-slate-500">End reason</dt>
                  <dd className="font-mono text-slate-200">{activeCall.end_reason}</dd>
                </div>
              )}
            </dl>
          </div>
        )}
      </section>
    </div>
  );
}
