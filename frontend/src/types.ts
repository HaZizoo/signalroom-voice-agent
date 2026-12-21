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
export type EndReason = 'hangup' | 'max_duration' | 'mock_complete' | 'ws_error';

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
}

export interface HealthResponse {
  status: string;
  twilio_mock_mode: boolean;
  llm_model: string;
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

export interface SnapshotData {
  calls: CallRecord[];
  incidents: Incident[];
  twilio_mock_mode?: boolean;
}

export type DashboardEvent =
  | { type: 'snapshot'; data: SnapshotData }
  | { type: 'call.updated'; data: CallRecord }
  | { type: 'transcript.chunk'; data: TranscriptChunk }
  | { type: 'tool.started'; data: ToolStarted }
  | { type: 'tool.completed'; data: ToolCompleted }
  | { type: 'incident.updated'; data: Incident }
  | { type: 'sms.updated'; data: SmsUpdated };

export interface TranscriptMessageEntry {
  kind: 'message';
  id: string;
  callId: string;
  turnId: string;
  role: 'caller' | 'agent';
  text: string;
  final: boolean;
  interrupted: boolean;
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
}

export type TranscriptEntry = TranscriptMessageEntry | ToolEntry;
