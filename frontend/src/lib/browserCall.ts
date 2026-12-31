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

export const BROWSER_CALL_UNAVAILABLE_REASON =
  'Browser calling activates once Twilio API Key & TwiML App SID are configured in live mode.';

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
    const record = error as {
      message?: unknown;
      explanation?: unknown;
      description?: unknown;
      code?: unknown;
    };
    for (const key of ['message', 'explanation', 'description', 'code'] as const) {
      const value = record[key];
      if (typeof value === 'string' && value.trim()) {
        return value.trim();
      }
    }
    if (typeof record.code === 'number' && Number.isFinite(record.code)) {
      return `Twilio error ${record.code}`;
    }
  }
  return fallback;
}

function isNetworkTypeError(error: unknown): boolean {
  if (error instanceof TypeError) return true;
  return (
    typeof error === 'object' &&
    error !== null &&
    (error as { name?: unknown }).name === 'TypeError'
  );
}

function serverDetailFromPayload(payload: unknown): string | null {
  const detail = extractErrorMessage(payload);
  if (detail) return detail;
  if (typeof payload !== 'object' || payload === null) return null;
  const record = payload as { reason?: unknown; message?: unknown; error?: unknown };
  for (const value of [record.reason, record.message, record.error]) {
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  if (typeof record.error === 'object' && record.error !== null) {
    return errorMessage(record.error, '') || null;
  }
  return null;
}

async function readHttpErrorDetail(response: Response): Promise<string | null> {
  try {
    if (typeof response.text === 'function') {
      const raw = await response.text();
      const trimmed = raw.trim();
      if (!trimmed) return null;
      try {
        const parsed: unknown = JSON.parse(trimmed);
        return (
          serverDetailFromPayload(parsed) ??
          (trimmed.startsWith('<') ? null : trimmed.slice(0, 300))
        );
      } catch {
        return trimmed.startsWith('<') ? null : trimmed.slice(0, 300);
      }
    }
    return serverDetailFromPayload(await response.json());
  } catch {
    return null;
  }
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
  private availabilityDisabled = false;

  constructor(options: BrowserCallControllerOptions) {
    this.apiBaseUrl = normalizeBaseUrl(options.apiBaseUrl);
    // Bind through a wrapper so browsers never reject an unbound fetch call.
    this.fetchImpl = options.fetchImpl ?? ((input, init) => globalThis.fetch(input, init));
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

  setAvailability(
    enabled: boolean | null | undefined,
    reason?: string | null,
  ): void {
    if (this.disposed || enabled === null || enabled === undefined) return;
    if (!enabled) {
      this.availabilityDisabled = true;
      if (
        this.state === 'connecting' ||
        this.state === 'connected' ||
        this.state === 'disconnecting'
      ) {
        return;
      }
      this.teardownDevice();
      this.error = null;
      this.muted = false;
      this.connectedAt = null;
      const nextReason =
        typeof reason === 'string' && reason.trim()
          ? reason.trim()
          : BROWSER_CALL_UNAVAILABLE_REASON;
      if (this.state === 'unavailable' && this.reason === nextReason) return;
      this.reason = nextReason;
      this.state = 'unavailable';
      this.emit();
      return;
    }
    this.availabilityDisabled = false;
    if (this.state === 'unavailable') {
      this.reason = null;
      this.error = null;
      this.state = 'idle';
      this.emit();
    }
  }

  async startCall(): Promise<void> {
    if (this.disposed || this.availabilityDisabled) return;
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
    } catch (error) {
      if (isNetworkTypeError(error)) {
        const target =
          this.apiBaseUrl ||
          (typeof window !== 'undefined' ? window.location.origin : 'the server');
        this.fail(
          `Cannot reach the backend at ${target}. Check that the backend is running and that no browser extension is blocking the request.`,
        );
      } else {
        this.fail(errorMessage(error, 'Could not request a browser call token.'));
      }
      return;
    }
    if (this.disposed) return;

    if (!response.ok) {
      const detail = await readHttpErrorDetail(response);
      let fallbackDetail: string | null = null;
      if (response.status === 401) {
        fallbackDetail = 'A valid demo access token is required for browser calling.';
      } else if (response.status === 429) {
        const retryAfter = response.headers.get('Retry-After');
        fallbackDetail = retryAfter
          ? `Too many browser call requests. Try again in ${retryAfter} seconds.`
          : 'Too many browser call requests. Try again shortly.';
      }
      const message =
        detail ?? fallbackDetail ?? 'The browser call token request failed.';
      this.fail(`HTTP ${response.status}: ${message}`);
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

export interface BrowserCallAvailabilityOptions {
  enabled?: boolean | null;
  reason?: string | null;
}

export function useBrowserCall(
  apiBaseUrl: string,
  availability?: BrowserCallAvailabilityOptions,
): UseBrowserCallResult {
  const controllerRef = useRef<BrowserCallController | null>(null);
  const [snapshot, setSnapshot] = useState<BrowserCallSnapshot>(IDLE_BROWSER_CALL);
  const availabilityEnabled = availability?.enabled;
  const availabilityReason = availability?.reason;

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

  useEffect(() => {
    controllerRef.current?.setAvailability(availabilityEnabled, availabilityReason);
  }, [apiBaseUrl, availabilityEnabled, availabilityReason]);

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
