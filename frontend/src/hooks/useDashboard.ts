import { useEffect, useRef, useState } from 'react';
import type { DashboardEvent } from '../types';
export { dashboardSocketUrl } from '../lib/urls';

export type ConnectionStatus = 'connected' | 'reconnecting';

export interface DashboardConnection {
  status: ConnectionStatus;
  epoch: number;
}

export function useDashboard(
  socketUrl: string,
  onEvent: (event: DashboardEvent) => void,
): DashboardConnection {
  const [status, setStatus] = useState<ConnectionStatus>('reconnecting');
  const [epoch, setEpoch] = useState(0);
  const onEventRef = useRef(onEvent);

  useEffect(() => {
    onEventRef.current = onEvent;
  }, [onEvent]);

  useEffect(() => {
    let disposed = false;
    let socket: WebSocket | null = null;
    let retryTimer: number | undefined;
    let attempt = 0;

    function scheduleReconnect(): void {
      if (disposed) return;
      const delay = Math.min(8000, 500 * 2 ** attempt);
      attempt += 1;
      retryTimer = window.setTimeout(connect, delay);
    }

    function connect(): void {
      if (disposed) return;
      try {
        socket = new WebSocket(socketUrl);
      } catch {
        setStatus('reconnecting');
        scheduleReconnect();
        return;
      }

      socket.onopen = () => {
        if (disposed) return;
        attempt = 0;
        setStatus('connected');
        setEpoch((value) => value + 1);
      };

      socket.onmessage = (message: MessageEvent) => {
        if (disposed || typeof message.data !== 'string') return;
        try {
          const event = JSON.parse(message.data) as DashboardEvent;
          if (event && typeof event.type === 'string') {
            onEventRef.current(event);
          }
        } catch {
          // Ignore malformed frames and keep the stream open.
        }
      };

      socket.onerror = () => {
        socket?.close();
      };

      socket.onclose = () => {
        if (disposed) return;
        setStatus('reconnecting');
        scheduleReconnect();
      };
    }

    setStatus('reconnecting');
    connect();

    return () => {
      disposed = true;
      if (retryTimer !== undefined) {
        window.clearTimeout(retryTimer);
      }
      if (socket) {
        socket.onopen = null;
        socket.onmessage = null;
        socket.onerror = null;
        socket.onclose = null;
        socket.close();
      }
    };
  }, [socketUrl]);

  return { status, epoch };
}
