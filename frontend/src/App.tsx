import { useCallback, useEffect, useState } from 'react';
import { Header } from './components/Header';
import { IncidentPanel } from './components/IncidentPanel';
import { TranscriptPanel } from './components/TranscriptPanel';
import { TriggerCallPanel } from './components/TriggerCallPanel';
import { useDashboard } from './hooks/useDashboard';
import {
  addSms,
  applyToolCompleted,
  applyToolStarted,
  applyTranscript,
  finalizeCallTranscript,
  sortCalls,
  sortIncidents,
  upsertCall,
  upsertIncident,
  type SmsLogEntry,
} from './lib/dashboardState';
import type {
  CallRecord,
  DashboardEvent,
  HealthResponse,
  Incident,
  TranscriptEntry,
} from './types';

const API_BASE_URL = (
  import.meta.env.VITE_API_BASE_URL?.trim() || 'http://localhost:8000'
).replace(/\/+$/, '');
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
  const [mockMode, setMockMode] = useState<boolean | null>(null);

  const handleEvent = useCallback((event: DashboardEvent) => {
    switch (event.type) {
      case 'snapshot': {
        setCalls(sortCalls(event.data.calls ?? []));
        setIncidents(sortIncidents(event.data.incidents ?? []));
        const snapshotMode = event.data.twilio_mock_mode;
        if (typeof snapshotMode === 'boolean') {
          setMockMode(snapshotMode);
        }
        break;
      }
      case 'call.updated':
        setCalls((previous) => upsertCall(previous, event.data));
        if (event.data.status === 'completed' || event.data.status === 'failed') {
          setTranscript((previous) => finalizeCallTranscript(previous, event.data.id));
        }
        break;
      case 'incident.updated':
        setIncidents((previous) => upsertIncident(previous, event.data));
        break;
      case 'sms.updated':
        setSmsLog((previous) => addSms(previous, event.data));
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
    }
  }, []);

  const { status: connection, epoch: connectionEpoch } = useDashboard(
    API_BASE_URL,
    handleEvent,
  );

  useEffect(() => {
    const controller = new AbortController();

    async function hydrate() {
      const [incidentsResult, callsResult, healthResult] = await Promise.allSettled([
        fetchJson<{ incidents: Incident[] }>(
          `${API_BASE_URL}/api/incidents`,
          controller.signal,
        ),
        fetchJson<{ calls: CallRecord[] }>(`${API_BASE_URL}/api/calls`, controller.signal),
        fetchJson<HealthResponse>(`${API_BASE_URL}/health`, controller.signal),
      ]);
      if (controller.signal.aborted) return;

      if (incidentsResult.status === 'fulfilled') {
        setIncidents(sortIncidents(incidentsResult.value.incidents ?? []));
      }
      if (callsResult.status === 'fulfilled') {
        setCalls(sortCalls(callsResult.value.calls ?? []));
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

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <Header connection={connection} mockMode={mockMode} dialInNumber={DIAL_IN_NUMBER} />

      {connection === 'reconnecting' && (
        <div className="border-b border-amber-400/20 bg-amber-400/5 px-4 py-1.5 text-center text-xs text-amber-200 sm:px-6">
          Dashboard stream is reconnecting to {API_BASE_URL}. Start the backend if it is not running.
        </div>
      )}

      <main className="mx-auto grid max-w-[1600px] grid-cols-1 gap-4 px-4 py-4 sm:px-6 lg:h-[calc(100vh-4.5rem)] lg:grid-cols-12 lg:overflow-hidden">
        <div className="flex min-h-0 flex-col lg:col-span-3">
          <TriggerCallPanel apiBaseUrl={API_BASE_URL} calls={calls} />
        </div>

        <div className="flex min-h-0 flex-col lg:col-span-6">
          <TranscriptPanel entries={transcript} />
        </div>

        <div className="flex min-h-0 flex-col lg:col-span-3">
          <IncidentPanel incidents={incidents} smsLog={smsLog} />
        </div>
      </main>
    </div>
  );
}
