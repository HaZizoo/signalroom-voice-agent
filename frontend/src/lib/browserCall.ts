import { Device } from '@twilio/voice-sdk';
import type { Call } from '@twilio/voice-sdk';
import { useCallback, useEffect, useRef, useState } from 'react';
import { extractErrorMessage } from './format';

export type BrowserCallState =
  | 'idle'
  | 'connecting'
  | 'connected'
  | 'disconnecting'
  | 'unavailable'
  | 'error';

export type BrowserCallDigit = '1' | '2';

export interface VoiceTokenResponse {
  enabled: boolean;
  mode: 'live' | 'mock' | 'unconfigured';
  token: string | null;
  identity: string;
  expires_in?: number;
  reason?: string;
}

export interface BrowserCallSnapshot {
  state: BrowserCallState;
  muted: boolean;
  identity: string | null;
  error: string | null;
  reason: string | null;
  connectedAt: number | null;
}

export const IDLE_BROWSER_CALL: BrowserCallSnapshot = {
  state: 'idle',
  muted: false,
  identity: null,
  error: null,
  reason: null,
  connectedAt: null,
};

type BrowserCallListener = (snapshot: BrowserCallSnapshot) => void;

export interface BrowserCallControllerOptions {
  apiBaseUrl: string;
  fetchImpl?: typeof fetch;
  createDevice?: (token: string) => Device;
  now?: () => number;
}

function errorMessage(error: unknown, fallback: string): string {
  if (typeof error === 'string' && error.trim()) return error.trim();
  if (typeof error === 'object' && error !== null) {
    const record = error as { message?: unknown; code?: unknown };
    if (typeof record.message === 'string' && record.message.trim()) {
      return record.message.trim();
    }
    if (typeof record.code === 'string' && record.code.trim()) {
      return record.code.trim();
    }
  }
  return fallback;
}

function normalizeBaseUrl(value: string): string {
  return value.trim().replace(/\/+$/, '');
}

export class BrowserCallController {
  private readonly apiBaseUrl: string;
  private readonly fetchImpl: typeof fetch;
  private readonly createDevice: (token: string) => Device;
  private readonly now: () => number;
  private readonly listeners = new Set<BrowserCallListener>();

  private state: BrowserCallState = 'idle';
  private muted = false;
  private identity: string | null = null;
  private error: string | null = null;
  private reason: string | null = null;
  private connectedAt: number | null = null;
  private device: Device | null = null;
  private call: Call | null = null;
  private disposed = false;

  constructor(options: BrowserCallControllerOptions) {
    this.apiBaseUrl = normalizeBaseUrl(options.apiBaseUrl);
    this.fetchImpl = options.fetchImpl ?? fetch;
    this.createDevice =
      options.createDevice ??
      ((token: string) => new Device(token, { logLevel: 'warn' }));
    this.now = options.now ?? (() => Date.now());
  }

  get snapshot(): BrowserCallSnapshot {
    return {
      state: this.state,
      muted: this.muted,
      identity: this.identity,
      error: this.error,
      reason: this.reason,
      connectedAt: this.connectedAt,
    };
  }

  subscribe(listener: BrowserCallListener): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private emit(): void {
    const snapshot = this.snapshot;
    for (const listener of this.listeners) {
      listener(snapshot);
    }
  }

  private setState(state: BrowserCallState): void {
    this.state = state;
    this.emit();
  }

  private fail(message: string): void {
    if (this.disposed) return;
    this.error = message;
    this.reason = null;
    this.muted = false;
    this.connectedAt = null;
    this.teardownDevice();
    this.setState('error');
  }

  private teardownDevice(): void {
    const device = this.device;
    this.device = null;
    this.call = null;
    if (!device) return;
    try {
      device.disconnectAll();
    } catch {
      // Device cleanup must never throw into the UI.
    }
    try {
      device.destroy();
    } catch {
      // Device cleanup must never throw into the UI.
    }
  }

  private handleDeviceError = (error: unknown): void => {
    if (this.disposed) return;
    this.fail(errorMessage(error, 'Browser calling encountered an error.'));
  };

  private attachCallListeners(call: Call): void {
    call.on('accept', () => {
      if (this.disposed || this.call !== call) return;
      this.connectedAt = this.now();
      this.error = null;
      this.setState('connected');
    });
    call.on('disconnect', () => this.handleCallEnded(call));
    call.on('cancel', () => this.handleCallEnded(call));
    call.on('reject', () => this.handleCallEnded(call));
    call.on('mute', (isMuted: boolean) => {
      if (this.disposed || this.call !== call) return;
      this.muted = Boolean(isMuted);
      this.emit();
    });
    call.on('error', (error: unknown) => {
      if (this.disposed || this.call !== call) return;
      this.fail(errorMessage(error, 'The browser call failed.'));
    });
  }

  private handleCallEnded(call: Call): void {
    if (this.call !== call) return;
    this.call = null;
    this.connectedAt = null;
    this.muted = false;
    this.teardownDevice();
    if (this.disposed) return;
    this.setState('idle');
  }

  async startCall(): Promise<void> {
    if (this.disposed) return;
    if (
      this.state === 'connecting' ||
      this.state === 'connected' ||
      this.state === 'disconnecting'
    ) {
      return;
    }

    this.error = null;
    this.reason = null;
    this.muted = false;
    this.connectedAt = null;
    this.setState('connecting');

    let response: Response;
    try {
      response = await this.fetchImpl(`${this.apiBaseUrl}/api/voice/token`, {
        method: 'POST',
        headers: { Accept: 'application/json' },
        cache: 'no-store',
      });
    } catch {
      const target = this.apiBaseUrl || (typeof window !== 'undefined' ? window.location.origin : 'the server');
      this.fail(`Cannot reach the backend at ${target}.`);
      return;
    }
    if (this.disposed) return;

    if (!response.ok) {
      let detail: string | null = null;
      try {
        detail = extractErrorMessage(await response.json());
      } catch {
        detail = null;
      }
      if (response.status === 401) {
        detail = detail ?? 'A valid demo access token is required for browser calling.';
      } else if (response.status === 429) {
        const retryAfter = response.headers.get('Retry-After');
        detail =
          detail ??
          (retryAfter
            ? `Too many browser call requests. Try again in ${retryAfter} seconds.`
            : 'Too many browser call requests. Try again shortly.');
      }
      this.fail(detail ?? `Voice token request failed with status ${response.status}.`);
      return;
    }

    let payload: VoiceTokenResponse;
    try {
      payload = (await response.json()) as VoiceTokenResponse;
    } catch {
      this.fail('Browser calling returned an invalid response.');
      return;
    }
    if (this.disposed) return;

    if (typeof payload.identity === 'string' && payload.identity.trim()) {
      this.identity = payload.identity.trim();
    }
    if (!payload.enabled || typeof payload.token !== 'string' || !payload.token) {
      this.reason =
        typeof payload.reason === 'string' && payload.reason.trim()
          ? payload.reason.trim()
          : 'Browser calling is not available right now.';
      this.error = null;
      this.setState('unavailable');
      return;
    }

    let device: Device;
    try {
      device = this.createDevice(payload.token);
    } catch (error) {
      this.fail(errorMessage(error, 'Could not start browser calling.'));
      return;
    }
    this.device = device;
    device.on('error', this.handleDeviceError);

    try {
      const call = await device.connect();
      if (this.disposed || this.device !== device) {
        try {
          call.disconnect();
        } catch {
          // The call was already abandoned by hangUp/dispose.
        }
        return;
      }
      this.call = call;
      this.attachCallListeners(call);
    } catch (error) {
      if (this.disposed || this.device !== device) return;
      this.fail(errorMessage(error, 'Could not connect the browser call.'));
    }
  }

  async hangUp(): Promise<void> {
    if (this.disposed) return;
    if (this.state !== 'connecting' && this.state !== 'connected') return;

    this.setState('disconnecting');
    const call = this.call;
    if (call) {
      try {
        call.disconnect();
      } catch (error) {
        this.call = null;
        this.teardownDevice();
        this.error = errorMessage(error, 'Could not hang up the browser call.');
        this.connectedAt = null;
        this.muted = false;
        this.setState('error');
      }
      return;
    }

    this.teardownDevice();
    this.setState('idle');
  }

  async toggleMute(): Promise<void> {
    const call = this.call;
    if (this.disposed || !call || this.state !== 'connected') return;
    const next = !this.muted;
    try {
      call.mute(next);
    } catch (error) {
      this.error = errorMessage(error, 'Could not change mute.');
      this.emit();
      return;
    }
    this.error = null;
    this.muted = next;
    this.emit();
  }

  sendDigit(digit: BrowserCallDigit): void {
    const call = this.call;
    if (this.disposed || !call || this.state !== 'connected') return;
    try {
      call.sendDigits(digit);
    } catch (error) {
      this.error = errorMessage(error, 'Could not send the keypad digit.');
      this.emit();
    }
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.teardownDevice();
    this.listeners.clear();
    this.state = 'idle';
    this.muted = false;
    this.connectedAt = null;
    this.error = null;
    this.reason = null;
  }
}

export interface UseBrowserCallResult extends BrowserCallSnapshot {
  startCall: () => Promise<void>;
  hangUp: () => Promise<void>;
  toggleMute: () => Promise<void>;
  sendDigit: (digit: BrowserCallDigit) => void;
}

export function useBrowserCall(apiBaseUrl: string): UseBrowserCallResult {
  const controllerRef = useRef<BrowserCallController | null>(null);
  const [snapshot, setSnapshot] = useState<BrowserCallSnapshot>(IDLE_BROWSER_CALL);

  useEffect(() => {
    const controller = new BrowserCallController({ apiBaseUrl });
    controllerRef.current = controller;
    setSnapshot(controller.snapshot);
    const unsubscribe = controller.subscribe(setSnapshot);
    return () => {
      unsubscribe();
      controller.dispose();
      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
    };
  }, [apiBaseUrl]);

  const startCall = useCallback(() => {
    const controller = controllerRef.current;
    return controller ? controller.startCall() : Promise.resolve();
  }, []);

  const hangUp = useCallback(() => {
    const controller = controllerRef.current;
    return controller ? controller.hangUp() : Promise.resolve();
  }, []);

  const toggleMute = useCallback(() => {
    const controller = controllerRef.current;
    return controller ? controller.toggleMute() : Promise.resolve();
  }, []);

  const sendDigit = useCallback((digit: BrowserCallDigit) => {
    controllerRef.current?.sendDigit(digit);
  }, []);

  return {
    ...snapshot,
    startCall,
    hangUp,
    toggleMute,
    sendDigit,
  };
}
