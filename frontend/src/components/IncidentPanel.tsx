import { useState } from 'react';
import type { FormEvent } from 'react';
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
  apiBaseUrl: string;
  mockMode: boolean;
  phone: string;
}

function decodeXmlText(value: string): string {
  return value
    .replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .trim();
}

export function IncidentPanel({
  incidents,
  smsLog,
  apiBaseUrl,
  mockMode,
  phone,
}: IncidentPanelProps) {
  const [replyBody, setReplyBody] = useState('');
  const [sendingReply, setSendingReply] = useState(false);
  const [replyError, setReplyError] = useState<string | null>(null);
  const [replyNotice, setReplyNotice] = useState<string | null>(null);
  const fromNumber = phone.trim() || '+15550100001';

  async function sendReply(body: string) {
    const text = body.trim();
    if (!text || sendingReply) return;
    setReplyError(null);
    setReplyNotice(null);
    setSendingReply(true);
    try {
      const response = await fetch(`${apiBaseUrl}/sms/inbound`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ From: fromNumber, Body: text }),
      });
      const raw = await response.text();
      if (!response.ok) {
        setReplyError(`Request failed with status ${response.status}.`);
        return;
      }
      const match = raw.match(/<Message>([\s\S]*?)<\/Message>/i);
      setReplyNotice(
        match ? decodeXmlText(match[1]) : `Reply sent from ${fromNumber}.`,
      );
      setReplyBody('');
    } catch {
      const target = apiBaseUrl || window.location.origin;
      setReplyError(`Cannot reach the backend at ${target}.`);
    } finally {
      setSendingReply(false);
    }
  }

  function handleReplySubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void sendReply(replyBody);
  }

  const sentCount = smsLog.filter((entry) => entry.kind === 'sent').length;
  const receivedCount = smsLog.length - sentCount;

  return (
    <div className="flex shrink-0 flex-col gap-4">
      <section className="flex shrink-0 flex-col overflow-hidden rounded-xl border border-slate-800 bg-slate-900/60 shadow-lg shadow-black/20">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 px-4 py-3">
          <h2 className="min-w-0 text-sm font-semibold uppercase tracking-[0.14em] text-slate-200">
            Incident Board
          </h2>
          <span className="shrink-0 rounded border border-slate-700 px-1.5 py-0.5 font-mono text-[10px] text-slate-400">
            {incidents.length} {incidents.length === 1 ? 'incident' : 'incidents'}
          </span>
        </div>

        <div className="max-h-[300px] min-h-0 flex-1 space-y-3 overflow-y-auto px-4 py-3 lg:max-h-none lg:flex-none lg:overflow-visible">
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

                <h3 className="mt-2 break-words text-sm font-medium leading-snug text-slate-100">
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

      <section className="flex shrink-0 flex-col overflow-hidden rounded-xl border border-slate-800 bg-slate-900/60 shadow-lg shadow-black/20">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 px-4 py-3">
          <h2 className="min-w-0 text-sm font-semibold uppercase tracking-[0.14em] text-slate-200">
            SMS Log
          </h2>
          <span className="shrink-0 rounded border border-slate-700 px-1.5 py-0.5 font-mono text-[10px] text-slate-400">
            {receivedCount > 0 ? `${sentCount} sent · ${receivedCount} received` : `${sentCount} sent`}
          </span>
        </div>

        {mockMode && (
          <div className="border-b border-slate-800 px-4 py-3">
            <p className="mb-1.5 break-all text-[10px] uppercase tracking-wide text-slate-500">
              Simulate SMS Reply from {fromNumber}
            </p>
            <form onSubmit={handleReplySubmit} className="flex gap-1.5">
              <input
                type="text"
                aria-label="Simulate SMS reply"
                placeholder="RESOLVE or STATUS"
                value={replyBody}
                onChange={(event) => setReplyBody(event.target.value)}
                className="min-w-0 flex-1 rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-slate-100 placeholder:text-slate-600 focus:border-cyan-400 focus:outline-none focus:ring-1 focus:ring-cyan-400"
              />
              <button
                type="submit"
                disabled={sendingReply || !replyBody.trim()}
                className="shrink-0 rounded-lg bg-cyan-500 px-2.5 py-1.5 text-xs font-semibold text-slate-950 transition hover:bg-cyan-400 disabled:cursor-not-allowed disabled:bg-slate-700 disabled:text-slate-400"
              >
                {sendingReply ? '…' : 'Send'}
              </button>
            </form>
            <div className="mt-1.5 flex flex-wrap gap-1.5">
              <button
                type="button"
                onClick={() => void sendReply('RESOLVE')}
                disabled={sendingReply}
                className="rounded-md border border-emerald-500/40 bg-emerald-500/10 px-2 py-1 font-mono text-[10px] text-emerald-200 transition hover:bg-emerald-500/20 disabled:opacity-50"
              >
                RESOLVE
              </button>
              <button
                type="button"
                onClick={() => void sendReply('STATUS')}
                disabled={sendingReply}
                className="rounded-md border border-sky-500/40 bg-sky-500/10 px-2 py-1 font-mono text-[10px] text-sky-200 transition hover:bg-sky-500/20 disabled:opacity-50"
              >
                STATUS
              </button>
            </div>
            {replyError && (
              <p role="alert" className="mt-2 text-xs text-rose-300">
                {replyError}
              </p>
            )}
            {replyNotice && !replyError && (
              <p className="mt-2 break-words text-xs text-emerald-200">{replyNotice}</p>
            )}
          </div>
        )}

        <div className="max-h-[280px] min-h-0 flex-1 space-y-3 overflow-y-auto px-4 py-3 lg:max-h-none lg:flex-none lg:overflow-visible">
          {smsLog.length === 0 ? (
            <p className="text-xs text-slate-500">No SMS activity yet.</p>
          ) : (
            smsLog.map((entry) => {
              if (entry.kind === 'received') {
                const sms = entry.sms;
                return (
                  <article
                    key={entry.id}
                    className="rounded-lg border border-slate-800 bg-slate-950/60 p-3"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="rounded-full border border-sky-500/50 bg-sky-500/10 px-2 py-0.5 font-mono text-[10px] font-semibold uppercase text-sky-200">
                        RECEIVED
                      </span>
                      {sms.command && sms.command !== 'unknown' && (
                        <span className="font-mono text-xs font-semibold text-slate-200">
                          {sms.command.toUpperCase()}
                        </span>
                      )}
                      {sms.incident_id && (
                        <span className="font-mono text-[11px] text-slate-400">
                          {sms.incident_id}
                        </span>
                      )}
                      <span className="ml-auto font-mono text-[11px] text-slate-400">
                        {sms.from_number}
                      </span>
                    </div>
                    <p className="mt-2 whitespace-pre-wrap break-words text-xs leading-relaxed text-slate-200 [overflow-wrap:anywhere]">
                      {sms.body}
                    </p>
                    {sms.reply && (
                      <p className="mt-1.5 break-words text-[11px] leading-relaxed text-slate-400">
                        Reply: {sms.reply}
                      </p>
                    )}
                    <p className="mt-1.5 break-all font-mono text-[10px] text-slate-500">
                      {formatClock(sms.received_at)}
                    </p>
                  </article>
                );
              }

              const sms = entry.sms;
              const mocked = sms.status === 'mock_sent';
              return (
                <article
                  key={entry.id}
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
                  <p className="mt-2 whitespace-pre-wrap break-words text-xs leading-relaxed text-slate-200 [overflow-wrap:anywhere]">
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
