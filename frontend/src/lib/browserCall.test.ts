import { afterEach, describe, expect, it, vi } from 'vitest';
import type { Call, Device } from '@twilio/voice-sdk';
import {
  BROWSER_CALL_UNAVAILABLE_REASON,
  BrowserCallController,
  type BrowserCallSnapshot,
} from './browserCall';
import { hydrateBrowserCallAvailability } from './dashboardState';

vi.mock('@twilio/voice-sdk', () => ({
  Device: class Device {},
}));

type Listener = (...args: unknown[]) => void;

class FakeEmitter {
  private readonly listeners = new Map<string, Set<Listener>>();

  on(event: string, listener: Listener): this {
    const set = this.listeners.get(event) ?? new Set<Listener>();
    set.add(listener);
    this.listeners.set(event, set);
    return this;
  }

  emit(event: string, ...args: unknown[]): void {
    for (const listener of this.listeners.get(event) ?? []) {
      listener(...args);
    }
  }
}

class FakeCall extends FakeEmitter {
  muted: boolean[] = [];
  digits: string[] = [];
  disconnectCalls = 0;

  mute(isMuted: boolean): void {
    this.muted.push(isMuted);
    this.emit('mute', isMuted, this);
  }

  sendDigits(digit: string): void {
    this.digits.push(digit);
  }

  disconnect(): void {
    this.disconnectCalls += 1;
    this.emit('disconnect', this);
  }
}

class FakeDevice extends FakeEmitter {
  static instances: FakeDevice[] = [];
  connectCalls = 0;
  disconnectAllCalls = 0;
  destroyCalls = 0;
  call = new FakeCall();
  connectError: Error | null = null;

  constructor(public readonly token: string) {
    super();
    FakeDevice.instances.push(this);
  }

  connect(): Promise<Call> {
    this.connectCalls += 1;
    if (this.connectError) {
      return Promise.reject(this.connectError);
    }
    return Promise.resolve(this.call as unknown as Call);
  }

  disconnectAll(): void {
    this.disconnectAllCalls += 1;
  }

  destroy(): void {
    this.destroyCalls += 1;
  }
}

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers(headers),
    json: async () => body,
  } as unknown as Response;
}

const LIVE_TOKEN = {
  enabled: true,
  mode: 'live',
  token: 'jwt-token-123',
  identity: 'judge_abc123',
  expires_in: 900,
};

function makeController(
  fetchImpl: typeof fetch,
  now: () => number = () => 1_000_000,
): { controller: BrowserCallController; snapshots: BrowserCallSnapshot[] } {
  const controller = new BrowserCallController({
    apiBaseUrl: 'http://backend.test/',
    fetchImpl,
    createDevice: (token) => new FakeDevice(token) as unknown as Device,
    now,
  });
  const snapshots: BrowserCallSnapshot[] = [];
  controller.subscribe((snapshot) => snapshots.push(snapshot));
  return { controller, snapshots };
}

afterEach(() => {
  FakeDevice.instances = [];
});

describe('BrowserCallController', () => {
  it('fetches a token, connects, tracks state, and cleans up on dispose', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse(LIVE_TOKEN)) as unknown as typeof fetch;
    let clock = 5_000;
    const { controller, snapshots } = makeController(fetchImpl, () => clock);

    expect(controller.snapshot.state).toBe('idle');

    const starting = controller.startCall();
    expect(controller.snapshot.state).toBe('connecting');
    await starting;

    expect(fetchImpl).toHaveBeenCalledTimes(1);
    const [url, init] = (fetchImpl as unknown as ReturnType<typeof vi.fn>).mock.calls[0] as [
      string,
      RequestInit,
    ];
    expect(url).toBe('http://backend.test/api/voice/token');
    expect(init.method).toBe('POST');

    const device = FakeDevice.instances[0];
    expect(device.token).toBe('jwt-token-123');
    expect(device.connectCalls).toBe(1);
    expect(controller.snapshot.state).toBe('connecting');
    expect(controller.snapshot.identity).toBe('judge_abc123');

    device.call.emit('accept', device.call);
    expect(controller.snapshot.state).toBe('connected');
    expect(controller.snapshot.connectedAt).toBe(5_000);
    expect(snapshots.map((s) => s.state)).toEqual(['connecting', 'connected']);

    clock = 8_000;
    controller.dispose();
    expect(device.disconnectAllCalls).toBe(1);
    expect(device.destroyCalls).toBe(1);
    expect(controller.snapshot.state).toBe('idle');
  });

  it('toggles mute and sends DTMF digits 1 and 2 while connected', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse(LIVE_TOKEN)) as unknown as typeof fetch;
    const { controller } = makeController(fetchImpl);

    await controller.startCall();
    const device = FakeDevice.instances[0];
    device.call.emit('accept', device.call);

    await controller.toggleMute();
    expect(device.call.muted).toEqual([true]);
    expect(controller.snapshot.muted).toBe(true);

    await controller.toggleMute();
    expect(device.call.muted).toEqual([true, false]);
    expect(controller.snapshot.muted).toBe(false);

    controller.sendDigit('1');
    controller.sendDigit('2');
    expect(device.call.digits).toEqual(['1', '2']);

    controller.dispose();
  });

  it('hangs up through call.disconnect and returns to idle', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse(LIVE_TOKEN)) as unknown as typeof fetch;
    const { controller } = makeController(fetchImpl);

    await controller.startCall();
    const device = FakeDevice.instances[0];
    device.call.emit('accept', device.call);

    await controller.hangUp();
    expect(device.call.disconnectCalls).toBe(1);
    expect(controller.snapshot.state).toBe('idle');
    expect(device.disconnectAllCalls).toBe(1);
    expect(device.destroyCalls).toBe(1);
  });

  it('enters unavailable with the backend reason when calling is disabled', async () => {
    const fetchImpl = vi.fn(async () =>
      jsonResponse({
        enabled: false,
        mode: 'unconfigured',
        token: null,
        identity: 'judge_fallback',
        reason: 'Configure Twilio API Key & TwiML App SID.',
      }),
    ) as unknown as typeof fetch;
    const { controller } = makeController(fetchImpl);

    await controller.startCall();

    expect(FakeDevice.instances).toHaveLength(0);
    expect(controller.snapshot.state).toBe('unavailable');
    expect(controller.snapshot.reason).toBe('Configure Twilio API Key & TwiML App SID.');
    expect(controller.snapshot.error).toBeNull();
    expect(controller.snapshot.identity).toBe('judge_fallback');
  });

  it('surfaces an error and cleans up when the device errors', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse(LIVE_TOKEN)) as unknown as typeof fetch;
    const { controller } = makeController(fetchImpl);

    await controller.startCall();
    const device = FakeDevice.instances[0];
    device.emit('error', { message: 'Microphone permission denied' });

    expect(controller.snapshot.state).toBe('error');
    expect(controller.snapshot.error).toBe('Microphone permission denied');
    expect(device.disconnectAllCalls).toBe(1);
    expect(device.destroyCalls).toBe(1);
  });

  it('posts to a same-origin relative token URL when the API base is empty', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse(LIVE_TOKEN)) as unknown as typeof fetch;
    const controller = new BrowserCallController({
      apiBaseUrl: '',
      fetchImpl,
      createDevice: (token) => new FakeDevice(token) as unknown as Device,
    });

    await controller.startCall();

    const [url] = (fetchImpl as unknown as ReturnType<typeof vi.fn>).mock.calls[0] as [
      string,
      RequestInit,
    ];
    expect(url).toBe('/api/voice/token');
    controller.dispose();
  });

  it('reports the HTTP status and detail when the token endpoint rejects the request', async () => {
    const fetchImpl = vi.fn(async () =>
      jsonResponse({ detail: { message: 'Too many requests' } }, 429, { 'Retry-After': '30' }),
    ) as unknown as typeof fetch;
    const { controller } = makeController(fetchImpl);

    await controller.startCall();

    expect(controller.snapshot.state).toBe('error');
    expect(controller.snapshot.error).toBe('HTTP 429: Too many requests');
    expect(controller.snapshot.error).toContain('429');
    expect(FakeDevice.instances).toHaveLength(0);
  });

  it('reports the HTTP status and server reason for non-JSON error bodies', async () => {
    const fetchImpl = vi.fn(async () => ({
      ok: false,
      status: 502,
      headers: new Headers(),
      text: async () => '<html>Bad Gateway</html>',
    })) as unknown as typeof fetch;
    const { controller } = makeController(fetchImpl);

    await controller.startCall();

    expect(controller.snapshot.state).toBe('error');
    expect(controller.snapshot.error).toBe(
      'HTTP 502: The browser call token request failed.',
    );
  });

  it('reports plain-text HTTP error bodies with the status code', async () => {
    const fetchImpl = vi.fn(async () => ({
      ok: false,
      status: 503,
      headers: new Headers(),
      text: async () => 'Service temporarily unavailable',
    })) as unknown as typeof fetch;
    const { controller } = makeController(fetchImpl);

    await controller.startCall();

    expect(controller.snapshot.error).toBe(
      'HTTP 503: Service temporarily unavailable',
    );
  });

  it('only uses the backend reachability message for network TypeErrors', async () => {
    const networkFetch = vi.fn(async () => {
      throw new TypeError('Failed to fetch');
    }) as unknown as typeof fetch;
    const network = makeController(networkFetch).controller;
    await network.startCall();

    expect(network.snapshot.state).toBe('error');
    expect(network.snapshot.error).toContain('Cannot reach the backend');
    expect(network.snapshot.error).toContain('browser extension');

    const otherFetch = vi.fn(async () => {
      throw new Error('Proxy configuration error');
    }) as unknown as typeof fetch;
    const other = makeController(otherFetch).controller;
    await other.startCall();

    expect(other.snapshot.state).toBe('error');
    expect(other.snapshot.error).toBe('Proxy configuration error');
    expect(other.snapshot.error).not.toContain('Cannot reach the backend');
  });

  it('surfaces the Twilio error message when device.connect rejects', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse(LIVE_TOKEN)) as unknown as typeof fetch;
    const controller = new BrowserCallController({
      apiBaseUrl: 'http://backend.test',
      fetchImpl,
      createDevice: () => {
        const device = new FakeDevice('token');
        device.connectError = Object.assign(new Error('Twilio token expired'), {
          code: 20101,
        });
        return device as unknown as Device;
      },
    });

    await controller.startCall();

    expect(controller.snapshot.state).toBe('error');
    expect(controller.snapshot.error).toBe('Twilio token expired');
  });

  it('hydrates browser_call_enabled:false from a snapshot into a muted unavailable card', async () => {
    const availability = hydrateBrowserCallAvailability({
      browser_call_enabled: false,
      browser_call_reason: BROWSER_CALL_UNAVAILABLE_REASON,
    });

    expect(availability).toEqual({
      enabled: false,
      reason: BROWSER_CALL_UNAVAILABLE_REASON,
    });

    const fetchImpl = vi.fn(async () => jsonResponse(LIVE_TOKEN)) as unknown as typeof fetch;
    const { controller } = makeController(fetchImpl);

    controller.setAvailability(availability?.enabled, availability?.reason);

    expect(controller.snapshot.state).toBe('unavailable');
    expect(controller.snapshot.muted).toBe(false);
    expect(controller.snapshot.error).toBeNull();
    expect(controller.snapshot.reason).toBe(BROWSER_CALL_UNAVAILABLE_REASON);

    await controller.startCall();
    expect(fetchImpl).not.toHaveBeenCalled();
  });
});
