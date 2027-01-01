/**
 * Studio auth + API configuration from the build environment (Vite env).
 *
 *   VITE_COGNITO_DOMAIN            Cognito hosted-UI domain
 *   VITE_COGNITO_CLIENT_ID         public PKCE client
 *   VITE_COGNITO_REDIRECT_URI      defaults to window.location.origin
 *   VITE_COGNITO_SCOPES            defaults to "openid email profile"
 *   VITE_PRODUCT_CATALOG_API_BASE_URL   product-catalog API host (the TMF
 *                                   base path /tmf-api/productCatalogManagement/v5
 *                                   is appended by the client factory)
 *   VITE_SERVICE_CATALOG_API_BASE_URL   service-catalog API host
 *   VITE_ORCHESTRATION_API_BASE_URL     orchestration API host (the TMF base
 *                                   path /tmf-api/processFlowManagement/v4 is
 *                                   appended by the client factory; empty
 *                                   string ⇒ same-origin)
 *   VITE_IDENTITY_ACCESS_API_BASE_URL   identity-access API host (the TMF base
 *                                   path /tmf-api/identityAccessManagement/v1
 *                                   is appended by the client factory; empty
 *                                   string ⇒ same-origin, the runtime config
 *                                   may set `/`)
 *   VITE_EVENT_HUB_API_BASE_URL     optional event-hub API host (the TMF base
 *                                   path /tmf-api/event/v4 is appended by the
 *                                   client factory); unset/empty ⇒ not
 *                                   configured, `/` ⇒ same-origin (the local
 *                                   dev proxy path)
 *   VITE_MODEL_REGISTRY_API_BASE_URL   model-registry API host (the TMF base
 *                                   path /tmf-api/modelRegistryManagement/v1
 *                                   is appended by the client factory; empty
 *                                   string ⇒ same-origin, the runtime config
 *                                   may set `/`)
 *   VITE_APPSYNC_EVENTS_URL         optional AppSync Events real-time endpoint;
 *                                   unset/empty ⇒ no live socket (≤ 30 s poll)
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

export interface StudioEnv {
  cognito: CognitoConfig | null;
  productCatalogApiBaseUrl: string;
  serviceCatalogApiBaseUrl: string;
  /** Orchestration API base URL; empty string means same-origin. */
  orchestrationApiBaseUrl: string;
  /** Identity-access API base URL; empty string means same-origin. */
  identityAccessApiBaseUrl: string;
  /**
   * Event-hub API base URL. Empty string means not configured (the dead-letter
   * view shows its notice and issues no request); `'/'` means same-origin
   * (local dev proxy). Optional on hand-built test envs only: `readStudioEnv`
   * always sets it.
   */
  eventHubApiBaseUrl?: string;
  /** Model-registry API base URL; empty string means same-origin. */
  modelRegistryApiBaseUrl?: string;
  /** AppSync Events real-time endpoint (`wss://…/event/realtime`) or null. */
  appsyncEventsUrl: string | null;
}

/** The resolved environment: `readStudioEnv` always supplies the optional fields. */
export type ResolvedStudioEnv = StudioEnv & {
  eventHubApiBaseUrl: string;
  modelRegistryApiBaseUrl: string;
};

export function readStudioEnv(env: Record<string, string | undefined> = appEnv()): ResolvedStudioEnv {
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
    productCatalogApiBaseUrl: env.VITE_PRODUCT_CATALOG_API_BASE_URL ?? '',
    serviceCatalogApiBaseUrl: env.VITE_SERVICE_CATALOG_API_BASE_URL ?? '',
    orchestrationApiBaseUrl: env.VITE_ORCHESTRATION_API_BASE_URL ?? '',
    identityAccessApiBaseUrl: env.VITE_IDENTITY_ACCESS_API_BASE_URL ?? '',
    eventHubApiBaseUrl: env.VITE_EVENT_HUB_API_BASE_URL ?? '',
    modelRegistryApiBaseUrl: env.VITE_MODEL_REGISTRY_API_BASE_URL ?? '',
    appsyncEventsUrl: env.VITE_APPSYNC_EVENTS_URL || null,
  };
}
