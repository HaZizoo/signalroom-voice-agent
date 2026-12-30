export interface AppUrlEnv {
  readonly VITE_API_BASE_URL?: string;
  readonly VITE_WS_URL?: string;
  readonly VITE_USE_SAME_ORIGIN_API?: string;
}

export interface HostLocation {
  readonly hostname: string;
}

export const DEFAULT_LOCAL_API_BASE_URL = 'http://localhost:8000';
export const DEFAULT_RENDER_BACKEND_URL = 'https://signalroom-voice-agent.onrender.com';

const WS_PATH = '/ws/dashboard';

function stripTrailingSlashes(value: string): string {
  return value.trim().replace(/\/+$/, '');
}

function normalizeHttpBaseUrl(value: string | undefined): string {
  return stripTrailingSlashes(value ?? '');
}

function isHttpUrl(value: string): boolean {
  try {
    const url = new URL(value);
    return url.protocol === 'http:' || url.protocol === 'https:';
  } catch {
    return false;
  }
}

function currentHostname(location?: HostLocation): string {
  if (location) return location.hostname;
  if (typeof window !== 'undefined' && window.location) {
    return window.location.hostname;
  }
  return '';
}

export function isVercelAppHost(hostname: string): boolean {
  const host = hostname.trim().toLowerCase();
  return host === 'vercel.app' || host.endsWith('.vercel.app');
}

/**
 * Convert an http(s) backend origin into the live dashboard WebSocket URL.
 * Existing path prefixes on the origin are preserved.
 */
export function dashboardSocketUrl(apiBaseUrl: string): string {
  const url = new URL(dashboardBackendOrigin(apiBaseUrl));
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  url.pathname = `${url.pathname.replace(/\/+$/, '')}${WS_PATH}`;
  url.search = '';
  url.hash = '';
  return url.toString();
}

function dashboardBackendOrigin(apiBaseUrl: string): string {
  const normalized = normalizeHttpBaseUrl(apiBaseUrl);
  if (normalized && isHttpUrl(normalized)) {
    return normalized;
  }
  if (normalized && normalized.startsWith('/')) {
    // A relative HTTP base cannot be reused for a socket; resolve against the
    // current page origin (e.g. http://localhost:5173 -> ws://localhost:5173).
    const host = typeof window !== 'undefined' ? window.location.host : '';
    const protocol = typeof window !== 'undefined' ? window.location.protocol : 'http:';
    if (host) return `${protocol}//${host}${normalized === '/' ? '' : normalized}`;
  }
  return DEFAULT_LOCAL_API_BASE_URL;
}

/**
 * Base URL for browser HTTP requests (fetch).
 *
 * - Empty string means same-origin relative URLs such as "/api/voice/token".
 * - Same-origin is forced by VITE_USE_SAME_ORIGIN_API=true.
 * - On *.vercel.app, same-origin is the default unless VITE_API_BASE_URL is set.
 * - Locally, it keeps the historical http://localhost:8000 default.
 */
export function resolveApiBaseUrl(env: AppUrlEnv, location?: HostLocation): string {
  const explicit = normalizeHttpBaseUrl(env.VITE_API_BASE_URL);
  const forceSameOrigin =
    (env.VITE_USE_SAME_ORIGIN_API ?? '').trim().toLowerCase() === 'true';
  if (forceSameOrigin) return '';

  const onVercel = isVercelAppHost(currentHostname(location));
  if (onVercel) return explicit || '';
  return explicit || DEFAULT_LOCAL_API_BASE_URL;
}

/**
 * Resolve the full /ws/dashboard socket URL.
 *
 * 1. VITE_WS_URL always wins (the socket connects directly to Render, never the
 *    Vercel proxy).
 * 2. Otherwise derive ws(s):// from an explicit http(s) VITE_API_BASE_URL.
 * 3. On *.vercel.app fall back to the Render backend wss URL.
 * 4. Locally fall back to ws://localhost:8000.
 */
export function resolveDashboardSocketUrl(
  env: AppUrlEnv,
  location?: HostLocation,
): string {
  const explicitWs = (env.VITE_WS_URL ?? '').trim();
  if (explicitWs) return explicitWs;

  const explicitApi = normalizeHttpBaseUrl(env.VITE_API_BASE_URL);
  if (explicitApi && isHttpUrl(explicitApi)) {
    return dashboardSocketUrl(explicitApi);
  }

  const onVercel = isVercelAppHost(currentHostname(location));
  if (onVercel) {
    return dashboardSocketUrl(DEFAULT_RENDER_BACKEND_URL);
  }
  return dashboardSocketUrl(DEFAULT_LOCAL_API_BASE_URL);
}
