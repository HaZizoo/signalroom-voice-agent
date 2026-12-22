import type { ConnectionStatus } from '../hooks/useDashboard';

interface HeaderProps {
  connection: ConnectionStatus;
  mockMode: boolean | null;
  dialInNumber: string;
}

export function Header({ connection, mockMode, dialInNumber }: HeaderProps) {
  const connected = connection === 'connected';

  return (
    <header className="sticky top-0 z-20 border-b border-slate-800 bg-slate-950/95 backdrop-blur">
      <div className="mx-auto flex max-w-[1600px] flex-wrap items-center gap-3 px-4 py-3 sm:px-6">
        <div className="flex items-center gap-3">
          <span className="flex h-9 w-9 items-center justify-center rounded-lg border border-cyan-400/40 bg-cyan-500/10 font-mono text-sm font-bold text-cyan-300">
            SR
          </span>
          <div>
            <h1 className="text-base font-semibold tracking-wide text-slate-50">SignalRoom</h1>
            <p className="text-[10px] uppercase tracking-[0.2em] text-slate-500">
              Ops Commander
            </p>
          </div>
        </div>

        <div className="ml-auto flex min-w-0 max-w-full flex-wrap items-center gap-2 text-xs">
          <span
            className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 font-medium ${
              connected
                ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
                : 'border-amber-400/40 bg-amber-400/10 text-amber-200'
            }`}
          >
            <span
              className={`h-1.5 w-1.5 rounded-full ${
                connected ? 'bg-emerald-400' : 'animate-pulse bg-amber-400'
              }`}
            />
            {connected ? 'Connected' : 'Reconnecting'}
          </span>

          <span
            className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 font-mono font-semibold tracking-wide ${
              mockMode === null
                ? 'border-slate-600 bg-slate-800/60 text-slate-400'
                : mockMode
                  ? 'border-amber-400/40 bg-amber-400/10 text-amber-200'
                  : 'border-rose-500/50 bg-rose-500/15 text-rose-300'
            }`}
          >
            {mockMode === null ? 'MODE …' : mockMode ? 'MOCK' : 'LIVE TWILIO'}
          </span>

          <span className="inline-flex min-w-0 max-w-full items-center gap-2 rounded-full border border-slate-700 bg-slate-900 px-3 py-1 text-slate-400">
            <span className="shrink-0 uppercase tracking-wide">Dial-in</span>
            <span className="break-all font-mono text-slate-100">{dialInNumber}</span>
          </span>
        </div>
      </div>
    </header>
  );
}
