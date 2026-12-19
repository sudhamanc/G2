/**
 * Portal auth configuration from the build environment (Vite env).
 * NO AppSync events API key lives here or anywhere in the frontend — the
 * shared key is publish-side (Lambda bridge) only (threat-model TM-1).
 */
import type { CognitoConfig } from './cognito';

export interface PortalEnv {
  cognito: CognitoConfig | null;
  apiBaseUrl: string;
  appsyncEventsUrl: string | null;
}

export function readPortalEnv(env: Record<string, string | undefined> = import.meta.env): PortalEnv {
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