import { useCallback, useEffect, useState } from 'react';
import { ActiveCallStrip } from './components/ActiveCallStrip';
import { BrowserCallCard } from './components/BrowserCallCard';
import { ChaosSwitchPanel } from './components/ChaosSwitchPanel';
import { Header } from './components/Header';
import { IncidentPanel } from './components/IncidentPanel';
import { TranscriptPanel } from './components/TranscriptPanel';
import { TriggerCallPanel } from './components/TriggerCallPanel';
import { useDashboard } from './hooks/useDashboard';
import { resolveApiBaseUrl, resolveDashboardSocketUrl } from './lib/urls';
import {
  addReceivedSms,
  addSms,
  applyCallReconnected,
  applyLanguageChanged,
  applyToolCompleted,
  applyToolStarted,
  applyTranscript,
  finalizeCallTranscript,
  hydrateBrowserCallAvailability,
  hydrateCalls,
  hydrateSmsLog,
  sortIncidents,
  upsertCall,
  upsertIncident,
  type SmsLogEntry,
} from './lib/dashboardState';
import type {
  CallRecord,
  DashboardEvent,
  Escalation,
  HealthResponse,
  Incident,
  ServiceState,
  TranscriptEntry,
} from './types';

const API_BASE_URL = resolveApiBaseUrl(import.meta.env, window.location);
// HTTP goes same-origin (Vercel rewrites proxy /api and /health to Render),
// while the live dashboard socket connects directly to Render.
const DASHBOARD_SOCKET_URL = resolveDashboardSocketUrl(import.meta.env, window.location);
const API_DISPLAY_URL = API_BASE_URL || window.location.origin;
const DIAL_IN_NUMBER = import.meta.env.VITE_DIAL_IN_NUMBER?.trim() || 'Not configured';

async function fetchJson<T>(url: string, signal: AbortSignal): Promise<T> {
  const response = await fetch(url, { signal, cache: 'no-store' });
  if (!response.ok) {
    throw new Error(`Request failed with status ${response.status}`);
  }
  return (await response.json()) as T;
}

export default function App() {
  const [calls, setCalls] = useState<CallRecord[]>([]);
  const [incidents, setIncidents] = useState<Incident[]>([]);
  const [transcript, setTranscript] = useState<TranscriptEntry[]>([]);
  const [smsLog, setSmsLog] = useState<SmsLogEntry[]>([]);
  const [services, setServices] = useState<ServiceState[]>([]);
  const [escalations, setEscalations] = useState<Record<string, Escalation>>({});
  const [phone, setPhone] = useState('');
  const [mockMode, setMockMode] = useState<boolean | null>(null);
  const [browserCallEnabled, setBrowserCallEnabled] = useState<boolean | null>(null);
  const [browserCallReason, setBrowserCallReason] = useState<string | null>(null);
  const [sidebarAction, setSidebarAction] = useState<'call' | 'chaos' | null>(null);
  const [reconnectNotice, setReconnectNotice] = useState<string | null>(null);

  const handleEvent = useCallback((event: DashboardEvent) => {
    switch (event.type) {
      case 'snapshot': {
        setCalls(hydrateCalls(event.data.calls));
        setIncidents(sortIncidents(event.data.incidents ?? []));
        if (Array.isArray(event.data.services)) {
          setServices(event.data.services);
        }
        if (Array.isArray(event.data.escalations)) {
          const next: Record<string, Escalation> = {};
          // Snapshot order is newest first, so fill oldest first to keep the latest.
          for (const escalation of [...event.data.escalations].reverse()) {
            next[escalation.call_sid] = escalation;
          }
          setEscalations(next);
        }
        if (Array.isArray(event.data.sms_log)) {
          setSmsLog(hydrateSmsLog(event.data.sms_log));
        }
        const snapshotMode = event.data.twilio_mock_mode;
        if (typeof snapshotMode === 'boolean') {
          setMockMode(snapshotMode);
        }
        const browserCall = hydrateBrowserCallAvailability(event.data);
        if (browserCall) {
          setBrowserCallEnabled(browserCall.enabled);
          setBrowserCallReason(browserCall.reason);
        }
        break;
      }
      case 'call.updated':
        setCalls((previous) => upsertCall(previous, event.data));
        if (event.data.status === 'completed' || event.data.status === 'failed') {
          setTranscript((previous) => finalizeCallTranscript(previous, event.data.id));
        }
        break;
      case 'call.language_changed':
        setCalls((previous) => applyLanguageChanged(previous, event.data));
        break;
      case 'call.reconnected': {
        const reconnected = event.data;
        setCalls((previous) => applyCallReconnected(previous, reconnected));
        const restored = reconnected.restored_history_messages;
        const restoredLabel =
          restored > 0
            ? ` · ${restored} history ${restored === 1 ? 'message' : 'messages'} restored`
            : '';
        const rollbackLabel = reconnected.pending_rollback
          ? ` · rollback awaiting confirmation on ${reconnected.pending_rollback}`
          : '';
        setReconnectNotice(
          `Call ${reconnected.provider_call_sid} reconnected${restoredLabel}${rollbackLabel}`,
        );
        break;
      }
      case 'incident.updated':
        setIncidents((previous) => upsertIncident(previous, event.data));
        break;
      case 'escalation.created':
        setEscalations((previous) => ({
          ...previous,
          [event.data.call_sid]: event.data,
        }));
        break;
      case 'sms.updated':
        setSmsLog((previous) => addSms(previous, event.data));
        break;
      case 'sms.received':
        setSmsLog((previous) => addReceivedSms(previous, event.data));
        break;
      case 'transcript.chunk':
        setTranscript((previous) => applyTranscript(previous, event.data));
        break;
      case 'tool.started':
        setTranscript((previous) => applyToolStarted(previous, event.data));
        break;
      case 'tool.completed':
        setTranscript((previous) => applyToolCompleted(previous, event.data));
        break;
      case 'service.updated':
        setServices((previous) => {
          const exists = previous.some(
            (item) => item.service_name === event.data.service_name,
          );
          return exists
            ? previous.map((item) =>
                item.service_name === event.data.service_name ? event.data : item,
              )
            : [...previous, event.data];
        });
        break;
    }
  }, []);

  const { status: connection, epoch: connectionEpoch } = useDashboard(
    DASHBOARD_SOCKET_URL,
    handleEvent,
  );

  useEffect(() => {
    if (!reconnectNotice) return;
    const timer = window.setTimeout(() => setReconnectNotice(null), 12000);
    return () => window.clearTimeout(timer);
  }, [reconnectNotice]);

  useEffect(() => {
    const controller = new AbortController();

    async function hydrate() {
      const [incidentsResult, callsResult, servicesResult, healthResult] =
        await Promise.allSettled([
          fetchJson<{ incidents: Incident[] }>(
            `${API_BASE_URL}/api/incidents`,
            controller.signal,
          ),
          fetchJson<{ calls: CallRecord[] }>(`${API_BASE_URL}/api/calls`, controller.signal),
          fetchJson<{ services: ServiceState[] }>(
            `${API_BASE_URL}/api/services`,
            controller.signal,
          ),
          fetchJson<HealthResponse>(`${API_BASE_URL}/health`, controller.signal),
        ]);
      if (controller.signal.aborted) return;

      if (incidentsResult.status === 'fulfilled') {
        setIncidents(sortIncidents(incidentsResult.value.incidents ?? []));
      }
      if (callsResult.status === 'fulfilled') {
        setCalls(hydrateCalls(callsResult.value.calls));
      }
      if (servicesResult.status === 'fulfilled') {
        setServices(servicesResult.value.services ?? []);
      }
      if (healthResult.status === 'fulfilled') {
        const mock = healthResult.value.twilio_mock_mode;
        if (typeof mock === 'boolean') {
          setMockMode(mock);
        } else {
          console.warn(
            'Health response has no boolean twilio_mock_mode; keeping the dashboard snapshot mode.',
          );
        }
        const browserCall = hydrateBrowserCallAvailability(healthResult.value);
        if (browserCall) {
          setBrowserCallEnabled(browserCall.enabled);
          setBrowserCallReason(browserCall.reason);
        }
      } else {
        console.warn(
          'Health request failed; keeping the dashboard snapshot mode.',
          healthResult.reason,
        );
      }
    }

    void hydrate();
    return () => controller.abort();
  }, [connectionEpoch]);

  const ttftValues = transcript.flatMap((entry) =>
    entry.kind === 'message' &&
    entry.role === 'agent' &&
    typeof entry.llmTtftMs === 'number'
      ? [entry.llmTtftMs]
      : [],
  );
  const avgTtftMs =
    ttftValues.length > 0
      ? Math.round(ttftValues.reduce((sum, value) => sum + value, 0) / ttftValues.length)
      : null;

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <Header connection={connection} mockMode={mockMode} dialInNumber={DIAL_IN_NUMBER} />

      {connection === 'reconnecting' && (
        <div className="border-b border-amber-400/20 bg-amber-400/5 px-4 py-1.5 text-center text-xs text-amber-200 sm:px-6">
          Dashboard stream is reconnecting to {API_DISPLAY_URL}. Start the backend if it is not running.
        </div>
      )}

      {reconnectNotice && (
        <div
          role="status"
          className="border-b border-emerald-400/20 bg-emerald-400/5 px-4 py-1.5 text-center text-xs text-emerald-200 sm:px-6"
        >
          {reconnectNotice}
        </div>
      )}

      <main className="mx-auto grid max-w-[1600px] grid-cols-1 gap-4 px-4 py-4 sm:px-6 lg:h-[calc(100vh-4rem)] lg:grid-cols-12 lg:overflow-hidden">
        <div className="flex min-h-0 min-w-0 flex-col gap-2.5 lg:col-span-3 lg:overflow-y-auto lg:pr-1">
          <BrowserCallCard
            apiBaseUrl={API_BASE_URL}
            enabled={browserCallEnabled}
            reason={browserCallReason}
          />
          <ChaosSwitchPanel
            apiBaseUrl={API_BASE_URL}
            services={services}
            phone={phone}
            active={sidebarAction === 'chaos'}
            onActionStart={() => setSidebarAction('chaos')}
          />
          <TriggerCallPanel
            apiBaseUrl={API_BASE_URL}
            phone={phone}
            onPhoneChange={setPhone}
            active={sidebarAction === 'call'}
            onActionStart={() => setSidebarAction('call')}
          />
        </div>

        <div className="flex min-h-0 min-w-0 flex-col gap-3 lg:col-span-6">
          <ActiveCallStrip calls={calls} escalations={escalations} avgTtftMs={avgTtftMs} />
          <TranscriptPanel entries={transcript} />
        </div>

        <div className="flex min-h-0 min-w-0 flex-col gap-4 lg:col-span-3 lg:overflow-y-auto lg:pr-1">
          <IncidentPanel
            incidents={incidents}
            smsLog={smsLog}
            apiBaseUrl={API_BASE_URL}
            mockMode={mockMode === true}
            phone={phone}
          />
        </div>
      </main>
    </div>
  );
}
