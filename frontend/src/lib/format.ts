import type { CallStatus, IncidentStatus, Severity } from '../types';

export function formatDuration(totalSeconds: number): string {
  const safe = Math.max(0, Math.floor(totalSeconds));
  const minutes = Math.floor(safe / 60);
  const seconds = safe % 60;
  return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
}

export function formatClock(value: string | null | undefined): string {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleTimeString([], {
    hour12: false,
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

export function formatPercent(value: unknown): string {
  if (typeof value !== 'number' || Number.isNaN(value)) return '—';
  return `${(value * 100).toFixed(1)}%`;
}

export function formatMetric(value: unknown, suffix: string): string {
  if (typeof value !== 'number' || Number.isNaN(value)) return '—';
  return `${value.toLocaleString('en-US')} ${suffix}`;
}

export function severityLabel(severity: Severity): string {
  switch (severity) {
    case 'sev1':
      return 'SEV-1';
    case 'sev2':
      return 'SEV-2';
    case 'sev3':
      return 'SEV-3';
    case 'sev4':
      return 'SEV-4';
  }
}

export function severityClasses(severity: Severity): string {
  switch (severity) {
    case 'sev1':
      return 'border-rose-500/60 bg-rose-500/15 text-rose-300';
    case 'sev2':
      return 'border-orange-500/60 bg-orange-500/15 text-orange-300';
    case 'sev3':
      return 'border-amber-400/60 bg-amber-400/15 text-amber-200';
    case 'sev4':
      return 'border-slate-500/60 bg-slate-500/20 text-slate-300';
  }
}

export function incidentStatusClasses(status: IncidentStatus): string {
  switch (status) {
    case 'open':
      return 'border-rose-500/50 bg-rose-500/10 text-rose-300';
    case 'investigating':
      return 'border-amber-400/50 bg-amber-400/10 text-amber-200';
    case 'identified':
      return 'border-orange-500/50 bg-orange-500/10 text-orange-300';
    case 'monitoring':
      return 'border-cyan-400/50 bg-cyan-400/10 text-cyan-200';
    case 'resolved':
      return 'border-emerald-500/50 bg-emerald-500/10 text-emerald-300';
  }
}

export function callStatusClasses(status: CallStatus): string {
  switch (status) {
    case 'queued':
      return 'border-slate-500/60 bg-slate-500/15 text-slate-300';
    case 'in_progress':
      return 'border-emerald-500/60 bg-emerald-500/15 text-emerald-300';
    case 'completed':
      return 'border-cyan-500/50 bg-cyan-500/10 text-cyan-200';
    case 'failed':
      return 'border-rose-500/60 bg-rose-500/15 text-rose-300';
  }
}

export function extractErrorMessage(payload: unknown): string | null {
  if (typeof payload !== 'object' || payload === null) return null;
  const detail = (payload as { detail?: unknown }).detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (typeof detail === 'object' && detail !== null) {
    const message = (detail as { message?: unknown }).message;
    if (typeof message === 'string' && message.trim()) return message;
  }
  return null;
}
