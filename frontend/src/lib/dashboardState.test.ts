import { describe, expect, it } from 'vitest';
import {
  addReceivedSms,
  addSms,
  applyCallReconnected,
  applyLanguageChanged,
  applyToolCompleted,
  applyToolStarted,
  applyTranscript,
  hydrateCalls,
  hydrateSmsLog,
  type SmsLogEntry,
} from './dashboardState';
import type {
  CallLanguageChanged,
  CallRecord,
  CallReconnected,
  SmsLogEntryData,
  SmsReceived,
  SmsUpdated,
  ToolCompleted,
  ToolStarted,
  TranscriptChunk,
} from '../types';

const CALL_ID = 'call-1';

function chunk(overrides: Partial<TranscriptChunk> = {}): TranscriptChunk {
  return {
    call_id: CALL_ID,
    turn_id: 'turn-1',
    role: 'agent',
    text: 'Hello',
    final: false,
    interrupted: false,
    ...overrides,
  };
}

function started(overrides: Partial<ToolStarted> = {}): ToolStarted {
  return {
    call_id: CALL_ID,
    turn_id: 'turn-1',
    tool_call_id: 'tool-1',
    name: 'run_service_diagnostic',
    arguments: { service_name: 'payments-worker' },
    ...overrides,
  };
}

function completed(overrides: Partial<ToolCompleted> = {}): ToolCompleted {
  return {
    call_id: CALL_ID,
    turn_id: 'turn-1',
    tool_call_id: 'tool-1',
    name: 'run_service_diagnostic',
    ok: true,
    result: { status: 'healthy' },
    error: null,
    duration_ms: 42,
    ...overrides,
  };
}

function sentSms(overrides: Partial<SmsUpdated> = {}): SmsUpdated {
  return {
    call_id: CALL_ID,
    incident_id: 'INC-001',
    to_number: '+15550100002',
    message: 'Incident INC-001 opened for payments-worker.',
    mode: 'mock',
    provider_message_sid: 'SM1',
    status: 'mock_sent',
    ...overrides,
  };
}

function receivedSms(overrides: Partial<SmsReceived> = {}): SmsReceived {
  return {
    from_number: '+15550100001',
    body: 'STATUS',
    command: 'status',
    incident_id: null,
    reply: 'You have no open incidents.',
    received_at: '2026-12-29T16:00:00Z',
    ...overrides,
  };
}

function callRecord(overrides: Partial<CallRecord> = {}): CallRecord {
  return {
    id: CALL_ID,
    provider_call_sid: 'CA111',
    direction: 'outbound',
    mode: 'mock',
    from_number: null,
    to_number: '+15550100002',
    status: 'in_progress',
    end_reason: null,
    started_at: '2026-12-29T16:00:00Z',
    connected_at: '2026-12-29T16:00:01Z',
    ended_at: null,
    ...overrides,
  };
}

describe('applyTranscript', () => {
  it('streams agent chunks into one entry and finalizes it on the next turn', () => {
    let entries = applyTranscript([], chunk({ text: 'Checking', llm_ttft_ms: 120 }));
    entries = applyTranscript(entries, chunk({ text: 'payments worker.' }));

    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({
      kind: 'message',
      callId: CALL_ID,
      turnId: 'turn-1',
      role: 'agent',
      text: 'Checking payments worker.',
      final: false,
      llmTtftMs: 120,
    });

    entries = applyTranscript(
      entries,
      chunk({ turn_id: 'turn-2', role: 'caller', text: 'Roll it back', final: true }),
    );

    expect(entries).toHaveLength(2);
    expect(entries[1]).toMatchObject({
      role: 'caller',
      turnId: 'turn-2',
      text: 'Roll it back',
      final: true,
      interrupted: false,
    });

    // The next agent turn finalizes the earlier streaming agent entry.
    entries = applyTranscript(
      entries,
      chunk({ turn_id: 'turn-3', text: 'Rolling back now.', final: true }),
    );

    expect(entries).toHaveLength(3);
    expect(entries[0]).toMatchObject({ role: 'agent', final: true });
    expect(entries[2]).toMatchObject({
      role: 'agent',
      turnId: 'turn-3',
      text: 'Rolling back now.',
      final: true,
    });
  });

  it('merges same-turn caller chunks and records interrupted agent speech', () => {
    let entries = applyTranscript([], chunk({ role: 'caller', text: 'Check', final: false }));
    entries = applyTranscript(
      entries,
      chunk({ role: 'caller', text: 'payments-worker', final: true }),
    );
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({
      role: 'caller',
      text: 'payments-worker',
      final: true,
    });

    const interrupted = applyTranscript(
      entries,
      chunk({ turn_id: 'turn-2', text: '   ', interrupted: true }),
    );
    expect(interrupted).toHaveLength(2);
    expect(interrupted[1]).toMatchObject({
      role: 'agent',
      text: '[Interrupted]',
      interrupted: true,
    });
  });
});

describe('tool activity', () => {
  it('adds a running tool entry, finalizes streaming speech, and completes it', () => {
    let entries = applyTranscript([], chunk({ text: 'Checking now.' }));
    entries = applyToolStarted(entries, started());

    expect(entries).toHaveLength(2);
    expect(entries[0]).toMatchObject({ kind: 'message', final: true });
    expect(entries[1]).toMatchObject({
      kind: 'tool',
      callId: CALL_ID,
      toolCallId: 'tool-1',
      name: 'run_service_diagnostic',
      arguments: { service_name: 'payments-worker' },
      status: 'running',
      result: null,
      error: null,
    });

    entries = applyToolCompleted(entries, completed());
    expect(entries).toHaveLength(2);
    expect(entries[1]).toMatchObject({
      kind: 'tool',
      toolCallId: 'tool-1',
      status: 'success',
      result: { status: 'healthy' },
      error: null,
      durationMs: 42,
    });
  });

  it('marks failed tools as errors and creates a fallback entry for orphan completions', () => {
    let entries = applyToolStarted([], started());
    entries = applyToolCompleted(
      entries,
      completed({
        ok: false,
        result: null,
        error: { code: 'tool_error', message: 'Rollback failed.' },
        duration_ms: 7,
      }),
    );
    expect(entries[0]).toMatchObject({
      status: 'error',
      result: null,
      error: { code: 'tool_error', message: 'Rollback failed.' },
      durationMs: 7,
    });

    entries = applyToolCompleted(entries, completed({ tool_call_id: 'tool-orphan' }));
    expect(entries).toHaveLength(2);
    expect(entries[1]).toMatchObject({
      kind: 'tool',
      toolCallId: 'tool-orphan',
      status: 'success',
      arguments: {},
      durationMs: 42,
    });
  });
});

describe('SMS log', () => {
  it('prepends sent and received SMS newest first with distinct ids', () => {
    let log: SmsLogEntry[] = [];
    log = addSms(log, sentSms());
    log = addReceivedSms(
      log,
      receivedSms({
        command: 'resolve',
        body: 'RESOLVE INC-001',
        incident_id: 'INC-001',
        reply: 'Incident INC-001 on payments-worker is resolved.',
      }),
    );

    expect(log).toHaveLength(2);
    expect(log[0]).toMatchObject({
      kind: 'received',
      sms: {
        from_number: '+15550100001',
        body: 'RESOLVE INC-001',
        command: 'resolve',
        incident_id: 'INC-001',
      },
    });
    expect(log[1]).toMatchObject({
      kind: 'sent',
      sms: { provider_message_sid: 'SM1', status: 'mock_sent' },
    });
    expect(log[0].id).not.toBe(log[1].id);
  });

  it('caps the log at the 100 most recent entries', () => {
    let log: SmsLogEntry[] = [];
    for (let index = 0; index < 105; index += 1) {
      log = addReceivedSms(log, receivedSms({ body: `STATUS ${index}` }));
    }
    expect(log).toHaveLength(100);
    expect(log[0]).toMatchObject({ sms: { body: 'STATUS 104' } });
    expect(log[99]).toMatchObject({ sms: { body: 'STATUS 5' } });
  });
});

describe('call.reconnected', () => {
  it('marks the reconnected call active again and leaves other calls untouched', () => {
    const disconnected = callRecord({
      status: 'completed',
      end_reason: 'hangup',
      ended_at: '2026-12-29T16:01:00Z',
    });
    const other = callRecord({
      id: 'call-2',
      provider_call_sid: 'CA222',
      status: 'completed',
      end_reason: 'hangup',
      ended_at: '2026-12-29T16:01:00Z',
    });
    const reconnected: CallReconnected = {
      call_id: CALL_ID,
      provider_call_sid: 'CA111',
      session_id: 'VX1',
      restored_history_messages: 4,
      pending_rollback: 'payments-worker',
      reconnected_at: '2026-12-29T16:01:05Z',
    };

    const next = applyCallReconnected([disconnected, other], reconnected);
    expect(next[0]).toMatchObject({
      id: CALL_ID,
      status: 'in_progress',
      ended_at: null,
      end_reason: null,
      connected_at: '2026-12-29T16:00:01Z',
    });
    expect(next[1]).toBe(other);

    const untouched = [other];
    expect(applyCallReconnected(untouched, reconnected)).toBe(untouched);
  });
});

describe('snapshot hydration', () => {
  it('hydrates sms_log from the snapshot newest first and drops duplicates', () => {
    const snapshotLog: SmsLogEntryData[] = [
      { id: 'sms-3', kind: 'sent', sms: sentSms({ provider_message_sid: 'SM3' }) },
      {
        id: 'sms-2',
        kind: 'received',
        sms: receivedSms({
          body: 'RESOLVE INC-001',
          command: 'resolve',
          incident_id: 'INC-001',
        }),
      },
      { id: 'sms-2', kind: 'received', sms: receivedSms({ body: 'duplicate' }) },
    ];

    const hydrated = hydrateSmsLog(snapshotLog);
    expect(hydrated.map((entry) => entry.id)).toEqual(['sms-3', 'sms-2']);
    expect(hydrated[0]).toMatchObject({
      kind: 'sent',
      sms: { provider_message_sid: 'SM3', incident_id: 'INC-001' },
    });
    expect(hydrated[1]).toMatchObject({
      kind: 'received',
      sms: { body: 'RESOLVE INC-001', command: 'resolve', incident_id: 'INC-001' },
    });

    // Further live events keep stacking on top of the hydrated log.
    const withLive = addReceivedSms(hydrated, receivedSms({ body: 'STATUS' }));
    expect(withLive.map((entry) => entry.kind)).toEqual(['received', 'sent', 'received']);
  });

  it('tolerates missing or malformed snapshot payloads', () => {
    expect(hydrateSmsLog(undefined)).toEqual([]);
    expect(hydrateSmsLog(null)).toEqual([]);

    const malformed = [
      { id: 'bad-kind', kind: 'bogus', sms: {} },
      { id: '', kind: 'sent', sms: sentSms() },
    ] as unknown as SmsLogEntryData[];

    const hydrated = hydrateSmsLog(malformed);
    expect(hydrated).toHaveLength(1);
    expect(hydrated[0].kind).toBe('sent');
    expect(hydrated[0].id).toBeTruthy();
  });
});

describe('call.language_changed', () => {
  it('updates only the matching call language', () => {
    const first = callRecord({ language: 'en-US' });
    const other = callRecord({ id: 'call-2', provider_call_sid: 'CA222', language: 'fr-FR' });
    const change: CallLanguageChanged = {
      call_sid: 'CA111',
      language: 'de-DE',
      previous_language: 'en-US',
    };

    const next = applyLanguageChanged([first, other], change);
    expect(next[0]).toMatchObject({ id: CALL_ID, language: 'de-DE' });
    expect(next[1]).toBe(other);

    const missing: CallLanguageChanged = {
      call_sid: 'CA999',
      language: 'es-ES',
      previous_language: 'en-US',
    };
    const unchanged = [first, other];
    expect(applyLanguageChanged(unchanged, missing)).toBe(unchanged);
  });
});

describe('snapshot language hydration', () => {
  it('keeps snapshot language and defaults missing or blank values to en-US', () => {
    const active = callRecord({ language: 'de-DE', started_at: '2026-12-29T16:02:00Z' });
    const missing = callRecord({ id: 'call-2', provider_call_sid: 'CA222' });
    const blank = callRecord({ id: 'call-3', provider_call_sid: 'CA333', language: '  ' });

    const hydrated = hydrateCalls([missing, active, blank]);
    expect(hydrated.map((call) => call.id)).toEqual([CALL_ID, 'call-2', 'call-3']);
    expect(hydrated[0]).toMatchObject({ id: CALL_ID, language: 'de-DE' });
    expect(hydrated[1]).toMatchObject({ id: 'call-2', language: 'en-US' });
    expect(hydrated[2]).toMatchObject({ id: 'call-3', language: 'en-US' });
    expect(hydrateCalls(undefined)).toEqual([]);
  });
});
