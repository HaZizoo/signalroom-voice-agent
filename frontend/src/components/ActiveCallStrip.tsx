import { useEffect, useState } from 'react';
import type { CallRecord, Escalation } from '../types';
import { callStatusClasses, formatDuration } from '../lib/format';

const CALL_LIMIT_SECONDS = 240;

interface ActiveCallStripProps {
  calls: CallRecord[];
  escalations: Record<string, Escalation>;
  avgTtftMs: number | null;
}

export function ActiveCallStrip({ calls, escalations, avgTtftMs }: ActiveCallStripProps) {
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);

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
  const elapsedPercent = Math.min(100, (elapsedSeconds / CALL_LIMIT_SECONDS) * 100);

  const ttftBadge = avgTtftMs !== null && (
    <span
      title="Average time to first token across agent replies"
      className="shrink-0 rounded-full border border-sky-400/40 bg-sky-400/10 px-2 py-0.5 font-mono text-[10px] text-sky-200"
    >
      AVG TTFT {avgTtftMs} ms
    </span>
  );

  return (
    <section className="shrink-0 rounded-xl border border-slate-800 bg-slate-900/60 px-4 py-2 shadow-lg shadow-black/20">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
        <h2 className="shrink-0 text-xs font-semibold uppercase tracking-[0.14em] text-slate-200">
          Active Call
        </h2>

        {activeCall === null ? (
          <>
            <p className="min-w-0 flex-1 text-xs text-slate-500">
              No call yet. Trigger a Live Outage or click Call Me Now.
            </p>
            {ttftBadge}
          </>
        ) : (
          <>
            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
              <span
                className={`shrink-0 rounded-full border px-2 py-0.5 font-mono text-[10px] uppercase ${callStatusClasses(activeCall.status)}`}
              >
                {activeCall.status}
              </span>
              <span
                title="Active caller language"
                className="shrink-0 rounded-full border border-cyan-400/30 bg-cyan-400/10 px-2 py-0.5 font-mono text-[10px] font-semibold tracking-wide text-cyan-200"
              >
                {(activeCall.language ?? 'en-US').toUpperCase()}
              </span>
              {activeCall.returning_caller && (
                <span className="shrink-0 rounded-full border border-violet-400/40 bg-violet-400/10 px-2 py-0.5 font-mono text-[10px] uppercase text-violet-200">
                  Returning caller
                  {(activeCall.prior_call_count ?? 0) > 0
                    ? ` · ${(activeCall.prior_call_count ?? 0) + 1}x`
                    : ''}
                </span>
              )}
              {activeEscalation && (
                <span
                  title={activeEscalation.reason}
                  className="shrink-0 rounded-full border border-amber-400/60 bg-amber-400/20 px-2 py-0.5 font-mono text-[10px] font-semibold uppercase text-amber-200"
                >
                  ESCALATED
                </span>
              )}
            </div>

            <div className="ml-auto flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1.5">
              {ttftBadge}
              <span
                title={`240 second limit · ${formatDuration(CALL_LIMIT_SECONDS)}`}
                className="inline-flex shrink-0 items-center gap-2 rounded-full border border-slate-700 bg-slate-950/70 px-2 py-0.5 font-mono text-[11px] text-slate-100"
              >
                <span className="inline-block h-1 w-14 overflow-hidden rounded-full bg-slate-800">
                  <span
                    className="block h-full rounded-full bg-cyan-400 transition-all duration-1000"
                    style={{ width: `${elapsedPercent}%` }}
                  />
                </span>
                <span className="font-semibold text-slate-50">{formatDuration(elapsedSeconds)}</span>
                <span className="text-[10px] text-slate-500">
                  / {formatDuration(CALL_LIMIT_SECONDS)} limit
                </span>
              </span>
              {activeCall.provider_call_sid && (
                <span
                  title={activeCall.provider_call_sid}
                  className="min-w-0 max-w-full flex-1 truncate font-mono text-[10px] text-slate-500 sm:max-w-[16rem]"
                >
                  Call SID <span className="text-slate-300">{activeCall.provider_call_sid}</span>
                </span>
              )}
            </div>
          </>
        )}
      </div>
    </section>
  );
}
