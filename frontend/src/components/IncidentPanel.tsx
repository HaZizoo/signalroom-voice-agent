import type { Incident } from '../types';
import type { SmsLogEntry } from '../lib/dashboardState';
import {
  formatClock,
  incidentStatusClasses,
  severityClasses,
  severityLabel,
} from '../lib/format';

interface IncidentPanelProps {
  incidents: Incident[];
  smsLog: SmsLogEntry[];
}

export function IncidentPanel({ incidents, smsLog }: IncidentPanelProps) {
  return (
    <div className="flex min-h-0 flex-col gap-4">
      <section className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl border border-slate-800 bg-slate-900/60 shadow-lg shadow-black/20">
        <div className="flex items-center justify-between border-b border-slate-800 px-4 py-3">
          <h2 className="text-sm font-semibold uppercase tracking-[0.14em] text-slate-200">
            Incident Board
          </h2>
          <span className="rounded border border-slate-700 px-1.5 py-0.5 font-mono text-[10px] text-slate-400">
            {incidents.length} {incidents.length === 1 ? 'incident' : 'incidents'}
          </span>
        </div>

        <div className="max-h-[300px] min-h-0 flex-1 space-y-3 overflow-y-auto px-4 py-3 lg:max-h-none">
          {incidents.length === 0 ? (
            <p className="text-xs text-slate-500">No incidents recorded.</p>
          ) : (
            incidents.map((incident) => (
              <article
                key={incident.id}
                className="rounded-lg border border-slate-800 bg-slate-950/60 p-3"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span
                    className={`rounded-full border px-2 py-0.5 font-mono text-[10px] font-semibold ${severityClasses(incident.severity)}`}
                  >
                    {severityLabel(incident.severity)}
                  </span>
                  <span className="font-mono text-xs font-semibold text-slate-200">
                    {incident.id}
                  </span>
                  <span
                    className={`ml-auto rounded-full border px-2 py-0.5 font-mono text-[10px] uppercase ${incidentStatusClasses(incident.status)}`}
                  >
                    {incident.status}
                  </span>
                </div>

                <h3 className="mt-2 text-sm font-medium leading-snug text-slate-100">
                  {incident.title}
                </h3>

                <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[11px] text-slate-400">
                  <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-slate-300">
                    {incident.service_name}
                  </span>
                  <span>Updated {formatClock(incident.updated_at)}</span>
                  {incident.github_issue_url &&
                    /^https?:\/\//i.test(incident.github_issue_url) && (
                      <a
                        href={incident.github_issue_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center gap-1 rounded-full border border-slate-600 bg-slate-800/80 px-2 py-0.5 font-mono text-[10px] text-slate-200 transition hover:border-cyan-400/60 hover:text-cyan-200"
                      >
                        GitHub #{incident.github_issue_number ?? 'issue'} ↗
                      </a>
                    )}
                </div>

                <p className="mt-2 break-words text-xs leading-relaxed text-slate-300">
                  {incident.summary}
                </p>
              </article>
            ))
          )}
        </div>
      </section>

      <section className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl border border-slate-800 bg-slate-900/60 shadow-lg shadow-black/20">
        <div className="flex items-center justify-between border-b border-slate-800 px-4 py-3">
          <h2 className="text-sm font-semibold uppercase tracking-[0.14em] text-slate-200">
            SMS Log
          </h2>
          <span className="rounded border border-slate-700 px-1.5 py-0.5 font-mono text-[10px] text-slate-400">
            {smsLog.length} sent
          </span>
        </div>

        <div className="max-h-[280px] min-h-0 flex-1 space-y-3 overflow-y-auto px-4 py-3 lg:max-h-none">
          {smsLog.length === 0 ? (
            <p className="text-xs text-slate-500">No SMS summaries sent yet.</p>
          ) : (
            smsLog.map(({ id, sms }) => {
              const mocked = sms.status === 'mock_sent';
              return (
                <article
                  key={id}
                  className="rounded-lg border border-slate-800 bg-slate-950/60 p-3"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span
                      className={`rounded-full border px-2 py-0.5 font-mono text-[10px] font-semibold uppercase ${
                        mocked
                          ? 'border-amber-400/50 bg-amber-400/10 text-amber-200'
                          : 'border-emerald-500/50 bg-emerald-500/10 text-emerald-300'
                      }`}
                    >
                      {mocked ? 'MOCKED' : 'SENT'}
                    </span>
                    <span className="font-mono text-xs font-semibold text-slate-200">
                      {sms.incident_id}
                    </span>
                    <span className="ml-auto font-mono text-[11px] text-slate-400">
                      {sms.to_number}
                    </span>
                  </div>
                  <p className="mt-2 break-words text-xs leading-relaxed text-slate-200">
                    {sms.message}
                  </p>
                  <p className="mt-1.5 break-all font-mono text-[10px] text-slate-500">
                    {sms.provider_message_sid} · {sms.mode}
                  </p>
                </article>
              );
            })
          )}
        </div>
      </section>
    </div>
  );
}
