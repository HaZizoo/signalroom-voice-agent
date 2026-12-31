export type Severity = 'sev1' | 'sev2' | 'sev3' | 'sev4';

export type IncidentStatus =
  | 'open'
  | 'investigating'
  | 'identified'
  | 'monitoring'
  | 'resolved';

export type CallDirection = 'inbound' | 'outbound';
export type CallMode = 'twilio' | 'mock';
export type CallStatus = 'queued' | 'in_progress' | 'completed' | 'failed';
export type EndReason =
  | 'hangup'
  | 'max_duration'
  | 'silence_timeout'
  | 'mock_complete'
  | 'ws_error';

export type DiagnosticStatus = 'healthy' | 'degraded' | 'outage' | 'unknown';
export type FaultType = 'outage' | 'degraded';

export interface ServiceState {
  service_name: string;
  status: DiagnosticStatus;
  latency_ms: number;
  error_rate: number;
  version: string;
  healthy_version: string;
  fault_type: FaultType | null;
  updated_at: string;
}

export interface Incident {
  id: string;
  title: string;
  severity: Severity;
  service_name: string;
  summary: string;
  status: IncidentStatus;
  created_at: string;
  updated_at: string;
  github_issue_url?: string | null;
  github_issue_number?: number | null;
}

export interface CallRecord {
  id: string;
  provider_call_sid: string;
  direction: CallDirection;
  mode: CallMode;
  from_number: string | null;
  to_number: string | null;
  status: CallStatus;
  end_reason: EndReason | null;
  started_at: string;
  connected_at: string | null;
  ended_at: string | null;
  returning_caller?: boolean;
  prior_call_count?: number;
  language?: string;
}

export interface HealthResponse {
  status: string;
  twilio_mock_mode: boolean;
  browser_call_enabled?: boolean;
  browser_call_reason?: string | null;
  service: string;
}

export interface ToolError {
  code: string;
  message: string;
}

export interface TranscriptChunk {
  call_id: string;
  turn_id: string;
  role: 'caller' | 'agent';
  text: string;
  final: boolean;
  interrupted: boolean;
  llm_ttft_ms?: number | null;
}

export interface ToolStarted {
  call_id: string;
  turn_id: string;
  tool_call_id: string;
  name: string;
  arguments: Record<string, unknown>;
}

export interface ToolCompleted {
  call_id: string;
  turn_id: string;
  tool_call_id: string;
  name: string;
  ok: boolean;
  result: Record<string, unknown> | null;
  error: ToolError | null;
  duration_ms?: number;
}

export interface SmsUpdated {
  call_id: string;
  incident_id: string;
  to_number: string;
  message: string;
  mode: CallMode;
  provider_message_sid: string;
  status: 'accepted' | 'mock_sent';
}

export interface SmsReceived {
  from_number: string;
  body: string;
  command: string;
  incident_id: string | null;
  reply: string;
  received_at: string;
}

export interface Escalation {
  call_sid: string;
  caller_number: string | null;
  incident_id: string | null;
  reason: string;
  summary: string;
  created_at: string;
}

export interface CallLanguageChanged {
  call_sid: string;
  language: string;
  previous_language: string;
}

export interface CallReconnected {
  call_id: string;
  provider_call_sid: string;
  session_id: string | null;
  restored_history_messages: number;
  pending_rollback: string | null;
  reconnected_at: string;
}

export type SmsLogEntryData =
  | { id: string; kind: 'sent'; sms: SmsUpdated }
  | { id: string; kind: 'received'; sms: SmsReceived };

export interface SnapshotData {
  calls: CallRecord[];
  incidents: Incident[];
  services?: ServiceState[];
  escalations?: Escalation[];
  twilio_mock_mode?: boolean;
  browser_call_enabled?: boolean;
  browser_call_reason?: string | null;
  sms_log?: SmsLogEntryData[];
}

export type DashboardEvent =
  | { type: 'snapshot'; data: SnapshotData }
  | { type: 'call.updated'; data: CallRecord }
  | { type: 'call.reconnected'; data: CallReconnected }
  | { type: 'call.language_changed'; data: CallLanguageChanged }
  | { type: 'transcript.chunk'; data: TranscriptChunk }
  | { type: 'tool.started'; data: ToolStarted }
  | { type: 'tool.completed'; data: ToolCompleted }
  | { type: 'incident.updated'; data: Incident }
  | { type: 'sms.updated'; data: SmsUpdated }
  | { type: 'sms.received'; data: SmsReceived }
  | { type: 'service.updated'; data: ServiceState }
  | { type: 'escalation.created'; data: Escalation };

export interface TranscriptMessageEntry {
  kind: 'message';
  id: string;
  callId: string;
  turnId: string;
  role: 'caller' | 'agent';
  text: string;
  final: boolean;
  interrupted: boolean;
  llmTtftMs?: number | null;
}

export interface ToolEntry {
  kind: 'tool';
  id: string;
  callId: string;
  turnId: string;
  toolCallId: string;
  name: string;
  arguments: Record<string, unknown>;
  status: 'running' | 'success' | 'error';
  result: Record<string, unknown> | null;
  error: ToolError | null;
  durationMs?: number | null;
}

export type TranscriptEntry = TranscriptMessageEntry | ToolEntry;
