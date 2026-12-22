import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import type { ServiceState } from '../types';
import { extractErrorMessage } from '../lib/format';

const CHAOS_SERVICES = ['payments-worker', 'checkout-api', 'auth-gateway'] as const;

interface ChaosSwitchPanelProps {
  apiBaseUrl: string;
  services: ServiceState[];
  phone: string;
  active: boolean;
  onActionStart: () => void;
}

function statusClasses(status: string): string {
  switch (status) {
    case 'healthy':
      return 'border-emerald-500/50 bg-emerald-500/10 text-emerald-300';
    case 'degraded':
      return 'border-amber-400/50 bg-amber-400/10 text-amber-200';
    case 'outage':
      return 'border-rose-500/60 bg-rose-500/15 text-rose-300';
    default:
      return 'border-slate-600 bg-slate-800/60 text-slate-400';
  }
}

export function ChaosSwitchPanel({
  apiBaseUrl,
  services,
  phone,
  active,
  onActionStart,
}: ChaosSwitchPanelProps) {
  const [serviceName, setServiceName] = useState<string>(CHAOS_SERVICES[0]);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!active) {
      setError(null);
      setNotice(null);
    }
  }, [active]);

  const byName = new Map(services.map((service) => [service.service_name, service]));
  const target = phone.trim();

  async function handleTrigger(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    onActionStart();
    setError(null);
    setNotice(null);
    if (!target) {
      setError('Enter a phone number in Call Me Now first.');
      return;
    }

    setSubmitting(true);
    try {
      const response = await fetch(`${apiBaseUrl}/api/chaos/trigger`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          service_name: serviceName,
          to_number: target,
          fault_type: 'outage',
        }),
      });

      let payload: unknown = null;
      try {
        payload = await response.json();
      } catch {
        payload = null;
      }

      if (response.status === 202) {
        setNotice(
          `Outage triggered on ${serviceName}. Proactive alert call queued for ${target}.`,
        );
      } else {
        setError(
          extractErrorMessage(payload) ?? `Request failed with status ${response.status}.`,
        );
      }
    } catch {
      setError(`Cannot reach the backend at ${apiBaseUrl}.`);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className="shrink-0 rounded-xl border border-rose-500/30 bg-slate-900/60 p-4 shadow-lg shadow-black/20">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h2 className="min-w-0 text-sm font-semibold uppercase tracking-[0.14em] text-rose-200">
          Chaos Switch
        </h2>
        <span className="rounded border border-rose-500/40 px-1.5 py-0.5 font-mono text-[10px] text-rose-300">
          LIVE FAULTS
        </span>
      </div>

      <div className="mb-3 space-y-1.5">
        {CHAOS_SERVICES.map((name) => {
          const state = byName.get(name);
          const status = state?.status ?? 'healthy';
          return (
            <div
              key={name}
              className="flex items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-950/60 px-2.5 py-1.5"
            >
              <div className="min-w-0">
                <p className="truncate font-mono text-[11px] text-slate-200">{name}</p>
                {state && (
                  <p className="truncate font-mono text-[10px] text-slate-500">
                    {state.version} · {state.latency_ms} ms
                  </p>
                )}
              </div>
              <span
                className={`shrink-0 rounded-full border px-2 py-0.5 font-mono text-[10px] uppercase ${statusClasses(status)}`}
              >
                {status}
              </span>
            </div>
          );
        })}
      </div>

      <form onSubmit={handleTrigger} className="space-y-2.5">
        <label htmlFor="chaos-service" className="block text-[11px] text-slate-400">
          Service
        </label>
        <select
          id="chaos-service"
          value={serviceName}
          onChange={(event) => setServiceName(event.target.value)}
          className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-xs text-slate-100 focus:border-rose-400 focus:outline-none focus:ring-1 focus:ring-rose-400"
        >
          {CHAOS_SERVICES.map((name) => (
            <option key={name} value={name}>
              {name}
            </option>
          ))}
        </select>
        <button
          type="submit"
          disabled={submitting}
          className="w-full rounded-lg bg-rose-600 px-3 py-2 text-sm font-semibold text-white transition hover:bg-rose-500 disabled:cursor-not-allowed disabled:bg-slate-700 disabled:text-slate-400"
        >
          {submitting ? 'Triggering…' : 'Trigger Live Outage'}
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
        <div className="mt-3 rounded-lg border border-rose-400/40 bg-rose-400/10 px-3 py-2 text-xs leading-relaxed text-rose-100">
          {notice}
        </div>
      )}
    </section>
  );
}
