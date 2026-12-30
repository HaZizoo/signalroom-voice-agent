import { describe, expect, it } from 'vitest';
import {
  DEFAULT_LOCAL_API_BASE_URL,
  dashboardSocketUrl,
  isVercelAppHost,
  resolveApiBaseUrl,
  resolveDashboardSocketUrl,
} from './urls';

const VERCEL = { hostname: 'signalroom-voice-agent.vercel.app' };
const VERCEL_PREVIEW = { hostname: 'signalroom-git-feature.vercel.app' };
const LOCAL = { hostname: '127.0.0.1' };
const RENDER = 'https://signalroom-voice-agent.onrender.com';

describe('isVercelAppHost', () => {
  it('matches Vercel production and preview hosts only', () => {
    expect(isVercelAppHost('signalroom-voice-agent.vercel.app')).toBe(true);
    expect(isVercelAppHost('signalroom-git-feature.vercel.app')).toBe(true);
    expect(isVercelAppHost('vercel.app')).toBe(true);
    expect(isVercelAppHost('notvercel.app')).toBe(false);
    expect(isVercelAppHost('localhost')).toBe(false);
  });
});

describe('resolveApiBaseUrl', () => {
  it('keeps the localhost default off Vercel when no override is set', () => {
    expect(resolveApiBaseUrl({}, LOCAL)).toBe(DEFAULT_LOCAL_API_BASE_URL);
    expect(resolveApiBaseUrl({ VITE_API_BASE_URL: '  ' }, LOCAL)).toBe(
      DEFAULT_LOCAL_API_BASE_URL,
    );
  });

  it('uses an explicit API base off Vercel and strips trailing slashes', () => {
    expect(
      resolveApiBaseUrl({ VITE_API_BASE_URL: 'http://localhost:9000///' }, LOCAL),
    ).toBe('http://localhost:9000');
  });

  it('defaults to same-origin relative URLs on *.vercel.app without an override', () => {
    expect(resolveApiBaseUrl({}, VERCEL)).toBe('');
    expect(resolveApiBaseUrl({ VITE_API_BASE_URL: '' }, VERCEL)).toBe('');
    expect(resolveApiBaseUrl({}, VERCEL_PREVIEW)).toBe('');
  });

  it('honors an explicit API override on *.vercel.app', () => {
    expect(resolveApiBaseUrl({ VITE_API_BASE_URL: RENDER }, VERCEL)).toBe(RENDER);
  });

  it('forces same-origin when VITE_USE_SAME_ORIGIN_API is true', () => {
    expect(
      resolveApiBaseUrl(
        { VITE_API_BASE_URL: RENDER, VITE_USE_SAME_ORIGIN_API: 'true' },
        LOCAL,
      ),
    ).toBe('');
    expect(
      resolveApiBaseUrl(
        { VITE_API_BASE_URL: RENDER, VITE_USE_SAME_ORIGIN_API: 'TRUE' },
        LOCAL,
      ),
    ).toBe('');
  });

  it('ignores a false or non-true same-origin flag', () => {
    expect(
      resolveApiBaseUrl(
        { VITE_API_BASE_URL: RENDER, VITE_USE_SAME_ORIGIN_API: 'false' },
        VERCEL,
      ),
    ).toBe(RENDER);
    expect(
      resolveApiBaseUrl(
        { VITE_API_BASE_URL: 'http://localhost:8000', VITE_USE_SAME_ORIGIN_API: '1' },
        LOCAL,
      ),
    ).toBe('http://localhost:8000');
  });
});

describe('resolveDashboardSocketUrl', () => {
  it('uses VITE_WS_URL directly even when HTTP is same-origin', () => {
    expect(
      resolveDashboardSocketUrl(
        {
          VITE_USE_SAME_ORIGIN_API: 'true',
          VITE_API_BASE_URL: RENDER,
          VITE_WS_URL: 'wss://signalroom-voice-agent.onrender.com/ws/dashboard',
        },
        VERCEL,
      ),
    ).toBe('wss://signalroom-voice-agent.onrender.com/ws/dashboard');
  });

  it('derives wss:// from an explicit Render backend URL', () => {
    expect(
      resolveDashboardSocketUrl({ VITE_API_BASE_URL: RENDER }, LOCAL),
    ).toBe('wss://signalroom-voice-agent.onrender.com/ws/dashboard');
  });

  it('derives ws:// from an http backend URL', () => {
    expect(
      resolveDashboardSocketUrl({ VITE_API_BASE_URL: 'http://localhost:9000/' }, LOCAL),
    ).toBe('ws://localhost:9000/ws/dashboard');
  });

  it('falls back to the Render wss URL on *.vercel.app when HTTP is same-origin', () => {
    expect(resolveDashboardSocketUrl({}, VERCEL)).toBe(
      'wss://signalroom-voice-agent.onrender.com/ws/dashboard',
    );
    expect(resolveDashboardSocketUrl({ VITE_USE_SAME_ORIGIN_API: 'true' }, VERCEL_PREVIEW)).toBe(
      'wss://signalroom-voice-agent.onrender.com/ws/dashboard',
    );
  });

  it('falls back to ws://localhost:8000 locally', () => {
    expect(resolveDashboardSocketUrl({}, LOCAL)).toBe(
      'ws://localhost:8000/ws/dashboard',
    );
  });

  it('keeps the socket direct when same-origin HTTP is forced on Vercel with a Render URL configured', () => {
    const env = {
      VITE_API_BASE_URL: RENDER,
      VITE_USE_SAME_ORIGIN_API: 'true',
    };
    expect(resolveApiBaseUrl(env, VERCEL)).toBe('');
    expect(resolveDashboardSocketUrl(env, VERCEL)).toBe(
      'wss://signalroom-voice-agent.onrender.com/ws/dashboard',
    );
  });
});

describe('dashboardSocketUrl', () => {
  it('preserves a base path and converts http(s) to ws(s)', () => {
    expect(dashboardSocketUrl('https://example.test/backend')).toBe(
      'wss://example.test/backend/ws/dashboard',
    );
    expect(dashboardSocketUrl('http://localhost:8000')).toBe(
      'ws://localhost:8000/ws/dashboard',
    );
  });
});
