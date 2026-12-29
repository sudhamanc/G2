/**
 * Portal auth configuration from the build environment (Vite env).
 * NO AppSync events API key lives here or anywhere in the frontend — the
 * shared key is publish-side (Lambda bridge) only (threat-model TM-1).
 */
import type { CognitoConfig } from './cognito';

declare global {
  interface Window {
    /** Set by `/runtime-config.js`, which the hosting stack writes. Public identifiers only. */
    __GALAXY_CONFIG__?: Record<string, string>;
  }
}

/** The build environment, overridden by what the hosting stack set for this deployment. */
export function appEnv(): Record<string, string | undefined> {
  return { ...import.meta.env, ...window.__GALAXY_CONFIG__ };
}

export interface PortalEnv {
  cognito: CognitoConfig | null;
  apiBaseUrl: string;
  appsyncEventsUrl: string | null;
}

export function readPortalEnv(env: Record<string, string | undefined> = appEnv()): PortalEnv {
  const domain = env.VITE_COGNITO_DOMAIN;
  const clientId = env.VITE_COGNITO_CLIENT_ID;
  const redirectUri = env.VITE_COGNITO_REDIRECT_URI ?? `${window.location.origin}/`;
  return {
    cognito:
      domain && clientId
        ? {
            domain,
            clientId,
            redirectUri,
            scopes: (env.VITE_COGNITO_SCOPES ?? 'openid email profile').split(' '),
          }
        : null,
    apiBaseUrl: env.VITE_API_BASE_URL ?? '',
    appsyncEventsUrl: env.VITE_APPSYNC_EVENTS_URL ?? null,
  };
}