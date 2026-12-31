import type {
  CallLanguageChanged,
  CallRecord,
  CallReconnected,
  Incident,
  SmsLogEntryData,
  SmsReceived,
  SmsUpdated,
  ToolCompleted,
  ToolEntry,
  ToolStarted,
  TranscriptChunk,
  TranscriptEntry,
  TranscriptMessageEntry,
} from '../types';

export type SmsLogEntry = SmsLogEntryData;

const MAX_TRANSCRIPT_ENTRIES = 300;
const MAX_SMS_ENTRIES = 100;

function makeId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return `${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function timeValue(value: string): number {
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? 0 : parsed;
}

export function sortCalls(calls: CallRecord[]): CallRecord[] {
  return [...calls].sort((a, b) => timeValue(b.started_at) - timeValue(a.started_at));
}

const DEFAULT_LANGUAGE = 'en-US';

export interface BrowserCallAvailability {
  enabled: boolean;
  reason: string | null;
}

/** Hydrate browser-call availability from a dashboard snapshot or /health payload. */
export function hydrateBrowserCallAvailability(
  data: { browser_call_enabled?: unknown; browser_call_reason?: unknown } | null | undefined,
): BrowserCallAvailability | null {
  if (!data || typeof data !== 'object') return null;
  if (typeof data.browser_call_enabled !== 'boolean') return null;
  const reason =
    typeof data.browser_call_reason === 'string' ? data.browser_call_reason.trim() : '';
  return {
    enabled: data.browser_call_enabled,
    reason: reason.length > 0 ? reason : null,
  };
}

export function normalizeLanguage(value: unknown): string {
  if (typeof value !== 'string') return DEFAULT_LANGUAGE;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : DEFAULT_LANGUAGE;
}

/** Hydrate snapshot/API calls, defaulting a missing active language to en-US. */
export function hydrateCalls(
  calls: readonly CallRecord[] | null | undefined,
): CallRecord[] {
  if (!Array.isArray(calls)) return [];
  return sortCalls(
    calls
      .filter((call): call is CallRecord => Boolean(call) && typeof call === 'object')
      .map((call) => ({
        ...call,
        language: normalizeLanguage(call.language),
      })),
  );
}

/** Apply call.language_changed to the matching call, leaving others untouched. */
export function applyLanguageChanged(
  calls: CallRecord[],
  change: CallLanguageChanged,
): CallRecord[] {
  let changed = false;
  const updated = calls.map((call) => {
    if (call.provider_call_sid !== change.call_sid && call.id !== change.call_sid) {
      return call;
    }
    changed = true;
    return {
      ...call,
      language: normalizeLanguage(change.language),
    };
  });
  return changed ? updated : calls;
}

export function sortIncidents(incidents: Incident[]): Incident[] {
  return [...incidents].sort((a, b) => timeValue(b.updated_at) - timeValue(a.updated_at));
}

export function upsertCall(calls: CallRecord[], call: CallRecord): CallRecord[] {
  const exists = calls.some((item) => item.id === call.id);
  const next = exists
    ? calls.map((item) => (item.id === call.id ? call : item))
    : [call, ...calls];
  return sortCalls(next).slice(0, 100);
}

export function upsertIncident(incidents: Incident[], incident: Incident): Incident[] {
  const exists = incidents.some((item) => item.id === incident.id);
  const next = exists
    ? incidents.map((item) => (item.id === incident.id ? incident : item))
    : [incident, ...incidents];
  return sortIncidents(next);
}

export function addSms(entries: SmsLogEntry[], sms: SmsUpdated): SmsLogEntry[] {
  const entry: SmsLogEntry = { id: makeId(), kind: 'sent', sms };
  return [entry, ...entries].slice(0, MAX_SMS_ENTRIES);
}

export function addReceivedSms(entries: SmsLogEntry[], sms: SmsReceived): SmsLogEntry[] {
  const entry: SmsLogEntry = { id: makeId(), kind: 'received', sms };
  return [entry, ...entries].slice(0, MAX_SMS_ENTRIES);
}

/** Hydrate the SMS log from a dashboard snapshot (newest first, deduped by id). */
export function hydrateSmsLog(
  entries: readonly SmsLogEntryData[] | null | undefined,
): SmsLogEntry[] {
  if (!Array.isArray(entries)) return [];
  const seen = new Set<string>();
  const hydrated: SmsLogEntry[] = [];
  for (const entry of entries) {
    if (!entry || typeof entry !== 'object') continue;
    if (entry.kind !== 'sent' && entry.kind !== 'received') continue;
    if (!entry.sms || typeof entry.sms !== 'object') continue;
    const id = typeof entry.id === 'string' && entry.id.length > 0 ? entry.id : makeId();
    if (seen.has(id)) continue;
    seen.add(id);
    let normalized: SmsLogEntryData;
    if (entry.kind === 'received') {
      normalized = { id, kind: 'received', sms: entry.sms };
    } else {
      normalized = { id, kind: 'sent', sms: entry.sms };
    }
    hydrated.push(normalized);
    if (hydrated.length >= MAX_SMS_ENTRIES) break;
  }
  return hydrated;
}

/** Mark the reconnected call active again once Twilio restores the voice socket. */
export function applyCallReconnected(
  calls: CallRecord[],
  reconnected: CallReconnected,
): CallRecord[] {
  let changed = false;
  const updated = calls.map((call) => {
    if (
      call.id !== reconnected.call_id &&
      call.provider_call_sid !== reconnected.provider_call_sid
    ) {
      return call;
    }
    changed = true;
    return {
      ...call,
      status: 'in_progress' as const,
      ended_at: null,
      end_reason: null,
    };
  });
  return changed ? updated : calls;
}

function finalizeStreamingAgent(entries: TranscriptEntry[], callId?: string): TranscriptEntry[] {
  let changed = false;
  const updated = entries.map((entry) => {
    if (
      entry.kind !== 'message' ||
      entry.role !== 'agent' ||
      entry.final ||
      (callId !== undefined && entry.callId !== callId)
    ) {
      return entry;
    }
    changed = true;
    return { ...entry, final: true };
  });
  return changed ? updated : entries;
}

export function finalizeCallTranscript(
  entries: TranscriptEntry[],
  callId: string,
): TranscriptEntry[] {
  return finalizeStreamingAgent(entries, callId);
}

export function applyTranscript(entries: TranscriptEntry[], chunk: TranscriptChunk): TranscriptEntry[] {
  const interrupted = chunk.interrupted;
  const text = interrupted ? chunk.text.trim() || '[Interrupted]' : chunk.text;
  const last = entries[entries.length - 1];

  if (
    !interrupted &&
    last !== undefined &&
    last.kind === 'message' &&
    last.callId === chunk.call_id &&
    last.turnId === chunk.turn_id &&
    last.role === chunk.role &&
    !last.final
  ) {
    const merged: TranscriptMessageEntry = {
      ...last,
      text: last.role === 'agent' ? `${last.text} ${text}`.trim() : text,
      final: chunk.final,
      interrupted: false,
      llmTtftMs: chunk.llm_ttft_ms ?? last.llmTtftMs ?? null,
    };
    return [...entries.slice(0, -1), merged].slice(-MAX_TRANSCRIPT_ENTRIES);
  }

  const base = chunk.role === 'agent' ? finalizeStreamingAgent(entries) : entries;
  const entry: TranscriptMessageEntry = {
    kind: 'message',
    id: makeId(),
    callId: chunk.call_id,
    turnId: chunk.turn_id,
    role: chunk.role,
    text,
    final: chunk.final,
    interrupted,
    llmTtftMs: chunk.llm_ttft_ms ?? null,
  };
  return [...base, entry].slice(-MAX_TRANSCRIPT_ENTRIES);
}

export function applyToolStarted(entries: TranscriptEntry[], started: ToolStarted): TranscriptEntry[] {
  const entry: ToolEntry = {
    kind: 'tool',
    id: makeId(),
    callId: started.call_id,
    turnId: started.turn_id,
    toolCallId: started.tool_call_id,
    name: started.name,
    arguments: started.arguments ?? {},
    status: 'running',
    result: null,
    error: null,
  };
  return [...finalizeStreamingAgent(entries), entry].slice(-MAX_TRANSCRIPT_ENTRIES);
}

export function applyToolCompleted(
  entries: TranscriptEntry[],
  completed: ToolCompleted,
): TranscriptEntry[] {
  let found = false;
  const updated = entries.map((entry) => {
    if (
      entry.kind !== 'tool' ||
      entry.callId !== completed.call_id ||
      entry.toolCallId !== completed.tool_call_id
    ) {
      return entry;
    }
    found = true;
    return {
      ...entry,
      status: completed.ok ? ('success' as const) : ('error' as const),
      result: completed.result,
      error: completed.error,
      durationMs: completed.duration_ms ?? null,
    };
  });

  if (found) {
    return updated;
  }

  const fallback: ToolEntry = {
    kind: 'tool',
    id: makeId(),
    callId: completed.call_id,
    turnId: completed.turn_id,
    toolCallId: completed.tool_call_id,
    name: completed.name,
    arguments: {},
    status: completed.ok ? 'success' : 'error',
    result: completed.result,
    error: completed.error,
    durationMs: completed.duration_ms ?? null,
  };
  return [...updated, fallback].slice(-MAX_TRANSCRIPT_ENTRIES);
}
