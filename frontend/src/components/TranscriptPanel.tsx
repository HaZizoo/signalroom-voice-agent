import { useEffect, useRef } from 'react';
import type { ReactNode } from 'react';
import type { ToolEntry, TranscriptEntry } from '../types';
import { formatMetric, formatPercent, severityLabel } from '../lib/format';

interface TranscriptPanelProps {
  entries: TranscriptEntry[];
}

function summarizeArguments(entry: ToolEntry): string {
  const pairs = Object.entries(entry.arguments);
  if (pairs.length === 0) return 'No arguments';
  return pairs
    .map(([key, value]) => `${key}: ${typeof value === 'string' ? value : JSON.stringify(value)}`)
    .join(' · ');
}

function summarizeResult(entry: ToolEntry): string {
  if (entry.status === 'running') return 'Running…';
  if (entry.error) return `${entry.error.code}: ${entry.error.message}`;
  const result = entry.result;
  if (!result) return entry.status === 'success' ? 'Completed.' : 'Failed.';

  switch (entry.name) {
    case 'run_service_diagnostic': {
      const service = String(result.service_name ?? 'service');
      const status = String(result.status ?? 'unknown');
      const latency = formatMetric(result.latency_ms, 'ms');
      const errorRate = formatPercent(result.error_rate);
      const deploy =
        typeof result.recent_deploy === 'object' && result.recent_deploy !== null
          ? (result.recent_deploy as Record<string, unknown>).version
          : null;
      const deployText = typeof deploy === 'string' ? `, deploy ${deploy}` : '';
      return `${service} is ${status}. Latency ${latency}, error rate ${errorRate}${deployText}.`;
    }
    case 'create_or_update_incident': {
      const severity = String(result.severity ?? '');
      const label = ['sev1', 'sev2', 'sev3', 'sev4'].includes(severity)
        ? severityLabel(severity as 'sev1' | 'sev2' | 'sev3' | 'sev4')
        : severity;
      return `${String(result.id ?? '')} ${label} ${String(result.status ?? '')} for ${String(result.service_name ?? '')}.`;
    }
    case 'send_sms_summary':
      return `${String(result.status ?? '')} to ${String(result.to_number ?? '')} · ${String(result.provider_message_sid ?? '')}.`;
    case 'escalate_to_human': {
      const rawBrief = result.handoff_brief;
      if (typeof rawBrief === 'object' && rawBrief !== null) {
        const brief = rawBrief as Record<string, unknown>;
        const incident =
          typeof brief.incident_id === 'string' && brief.incident_id
            ? brief.incident_id
            : 'no incident';
        const service =
          typeof brief.service_name === 'string' && brief.service_name
            ? brief.service_name
            : 'service unknown';
        const handle = typeof brief.caller_handle === 'string' ? brief.caller_handle : '';
        const target =
          typeof brief.escalation_target === 'string'
            ? brief.escalation_target
            : 'human on-call engineer';
        const briefSummary = typeof brief.summary === 'string' ? brief.summary : '';
        const actions = Array.isArray(brief.actions_taken)
          ? brief.actions_taken.filter((item): item is string => typeof item === 'string')
          : [];
        const actionsText = actions.length > 0 ? ` · Actions: ${actions.join('; ')}` : '';
        return `Warm handoff · ${incident} · ${service} · ${handle} → ${target}. ${briefSummary}${actionsText}`;
      }
      const reason = typeof result.reason === 'string' ? result.reason : '';
      const summary = typeof result.summary === 'string' ? result.summary : '';
      const phone =
        typeof result.handoff_phone_number === 'string' ? result.handoff_phone_number : '';
      const base =
        reason && summary && summary !== reason
          ? `${reason} · ${summary}`
          : reason || summary || 'Handed off to a human engineer.';
      return phone ? `${base} · Handoff ${phone}` : base;
    }
    default:
      return JSON.stringify(result);
  }
}

function ToolCard({ entry }: { entry: ToolEntry }) {
  const running = entry.status === 'running';
  const succeeded = entry.status === 'success';
  const isEscalation = entry.name === 'escalate_to_human';
  const escalationDone = isEscalation && succeeded;

  return (
    <div
      className={`rounded-lg border px-3 py-2.5 text-xs ${
        escalationDone
          ? 'border-amber-400/50 bg-amber-400/10'
          : running
            ? 'border-cyan-500/40 bg-cyan-500/5'
            : succeeded
              ? 'border-emerald-500/30 bg-emerald-500/5'
              : 'border-rose-500/40 bg-rose-500/5'
      }`}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] uppercase text-slate-300">
          Tool
        </span>
        <span className="font-mono font-semibold text-slate-100">{entry.name}</span>
        {escalationDone && (
          <span className="rounded border border-amber-400/60 bg-amber-400/20 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-amber-200">
            ESCALATED
          </span>
        )}
        <span
          className={`ml-auto inline-flex items-center gap-1.5 font-mono text-[10px] uppercase ${
            running ? 'text-cyan-300' : succeeded ? 'text-emerald-300' : 'text-rose-300'
          }`}
        >
          <span
            className={`h-1.5 w-1.5 rounded-full ${
              running ? 'animate-pulse bg-cyan-400' : succeeded ? 'bg-emerald-400' : 'bg-rose-400'
            }`}
          />
          {running ? 'Running' : succeeded ? 'Completed' : 'Failed'}
        </span>
        {entry.durationMs != null && (
          <span className="rounded border border-slate-700 bg-slate-800/70 px-1.5 py-0.5 font-mono text-[10px] text-slate-400">
            {entry.durationMs} ms
          </span>
        )}
      </div>
      <p className="mt-1.5 break-words font-mono text-[11px] leading-relaxed text-slate-400">
        {summarizeArguments(entry)}
      </p>
      <p
        className={`mt-1 break-words text-[11px] leading-relaxed ${
          escalationDone
            ? 'text-amber-100'
            : running
              ? 'text-slate-400'
              : succeeded
                ? 'text-emerald-100'
                : 'text-rose-200'
        }`}
      >
        {summarizeResult(entry)}
      </p>
    </div>
  );
}

const STRONG = 'font-semibold text-slate-200';
const KEY =
  'rounded border border-slate-700 bg-slate-900 px-1 py-0.5 font-mono text-[10px] text-slate-300';

const QUICK_START_STEPS: { title: string; body: ReactNode }[] = [
  {
    title: 'Break a Service',
    body: (
      <>
        Pick a service in <strong className={STRONG}>Chaos Switch</strong> and click{' '}
        <strong className={STRONG}>Trigger Live Outage</strong> to fault a live health endpoint.
      </>
    ),
  },
  {
    title: 'Talk to SignalRoom',
    body: (
      <>
        Click <strong className={STRONG}>Call in Browser</strong> (1-click WebRTC, no phone number
        needed) or use <strong className={STRONG}>Call Me Now</strong> for a proactive alert call.
      </>
    ),
  },
  {
    title: 'Test Real Guardrails',
    body: (
      <>
        Interrupt mid-sentence, press <kbd className={KEY}>1</kbd> to approve rollback (or{' '}
        <kbd className={KEY}>2</kbd> to cancel), and watch{' '}
        <strong className={STRONG}>Incident Board</strong> (real GitHub Issues) and{' '}
        <strong className={STRONG}>SMS Log</strong> (<kbd className={KEY}>RESOLVE</kbd> /{' '}
        <kbd className={KEY}>STATUS</kbd>) update live.
      </>
    ),
  },
];

function QuickStartCard() {
  return (
    <div className="mx-auto w-full max-w-xl rounded-xl border border-slate-800 bg-slate-950/50 px-4 py-3.5 shadow-inner shadow-black/20 sm:px-5">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-slate-300">
          Judge Quick-Start
        </p>
        <span className="font-mono text-[10px] uppercase tracking-wide text-slate-500">
          3 steps
        </span>
      </div>
      <ol className="space-y-2.5">
        {QUICK_START_STEPS.map((step, index) => (
          <li key={step.title} className="flex gap-3">
            <span className="mt-px flex h-5 w-5 shrink-0 items-center justify-center rounded-full border border-cyan-400/40 bg-cyan-500/10 font-mono text-[10px] font-semibold text-cyan-300">
              {index + 1}
            </span>
            <p className="min-w-0 text-xs leading-relaxed text-slate-400">
              <span className="font-semibold text-slate-100">{step.title}</span>
              <span className="text-slate-600"> — </span>
              {step.body}
            </p>
          </li>
        ))}
      </ol>
    </div>
  );
}

export function TranscriptPanel({ entries }: TranscriptPanelProps) {
  const bottomRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ block: 'end' });
  }, [entries]);

  return (
    <section className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl border border-slate-800 bg-slate-900/60 shadow-lg shadow-black/20">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 px-4 py-3">
        <h2 className="min-w-0 text-xs font-semibold uppercase tracking-[0.12em] text-slate-200 sm:text-sm sm:tracking-[0.14em]">
          Live Transcript &amp; Tool Activity
        </h2>
        <span className="shrink-0 rounded border border-slate-700 px-1.5 py-0.5 font-mono text-[10px] text-slate-400">
          {entries.length} events
        </span>
      </div>

      <div className="max-h-[520px] min-h-0 flex-1 space-y-3 overflow-y-auto px-4 py-4 lg:max-h-none">
        {entries.length === 0 ? (
          <div className="flex h-full w-full items-center justify-center">
            <QuickStartCard />
          </div>
        ) : (
          entries.map((entry) => {
            if (entry.kind === 'tool') {
              return <ToolCard key={entry.id} entry={entry} />;
            }

            const isCaller = entry.role === 'caller';
            const interrupted = entry.interrupted;

            return (
              <div
                key={entry.id}
                className={`rounded-lg border px-3 py-2.5 ${
                  interrupted
                    ? 'border-amber-400/50 bg-amber-400/10'
                    : isCaller
                      ? 'border-cyan-500/25 bg-cyan-500/5'
                      : 'border-emerald-500/25 bg-emerald-500/5'
                }`}
              >
                <div className="mb-1 flex flex-wrap items-center gap-2 text-[10px] uppercase tracking-[0.14em]">
                  <span
                    className={
                      interrupted
                        ? 'font-semibold text-amber-300'
                        : isCaller
                          ? 'font-semibold text-cyan-300'
                          : 'font-semibold text-emerald-300'
                    }
                  >
                    {isCaller ? 'Caller' : 'SignalRoom'}
                  </span>
                  {interrupted && (
                    <span className="rounded border border-amber-400/50 bg-amber-400/15 px-1.5 py-0.5 font-mono text-[10px] normal-case text-amber-200">
                      [Interrupted]
                    </span>
                  )}
                  {!entry.final && !interrupted && (
                    <span className="font-mono text-[10px] normal-case text-slate-500">
                      streaming
                    </span>
                  )}
                  {!isCaller && entry.llmTtftMs != null && (
                    <span className="font-mono text-[10px] normal-case text-slate-500">
                      TTFT {entry.llmTtftMs} ms
                    </span>
                  )}
                </div>
                <p
                  className={`whitespace-pre-wrap break-words text-sm leading-relaxed ${
                    interrupted ? 'italic text-amber-200' : 'text-slate-100'
                  }`}
                >
                  {entry.text}
                </p>
              </div>
            );
          })
        )}
        <div ref={bottomRef} />
      </div>
    </section>
  );
}
