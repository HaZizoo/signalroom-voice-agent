/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_API_BASE_URL?: string;
  readonly VITE_WS_URL?: string;
  readonly VITE_USE_SAME_ORIGIN_API?: string;
  readonly VITE_DIAL_IN_NUMBER?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
