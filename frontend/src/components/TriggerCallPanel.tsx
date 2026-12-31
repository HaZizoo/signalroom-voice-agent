import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { extractErrorMessage } from '../lib/format';

interface TriggerCallPanelProps {
  apiBaseUrl: string;
  phone: string;
  onPhoneChange: (value: string) => void;
  active: boolean;
  onActionStart: () => void;
}

export function TriggerCallPanel({
  apiBaseUrl,
  phone,
  onPhoneChange,
  active,
  onActionStart,
}: TriggerCallPanelProps) {
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!active) {
      setError(null);
      setNotice(null);
    }
  }, [active]);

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
    <section className="shrink-0 rounded-xl border border-slate-800 bg-slate-900/60 p-3 shadow-lg shadow-black/20">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <h2 className="min-w-0 text-sm font-semibold uppercase tracking-[0.14em] text-slate-200">
          Call Me Now
        </h2>
        <span className="rounded border border-slate-700 px-1.5 py-0.5 font-mono text-[10px] text-slate-400">
          OUTBOUND
        </span>
      </div>

      <form onSubmit={handleSubmit} className="space-y-2">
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
          className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-sm text-slate-100 placeholder:text-slate-600 focus:border-cyan-400 focus:outline-none focus:ring-1 focus:ring-cyan-400"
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
  );
}
