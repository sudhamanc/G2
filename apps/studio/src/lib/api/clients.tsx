/**
 * API client wiring — the generated openapi-fetch clients (never hand-written
 * API types) with the caller's in-memory Cognito token and a correlation id on
 * every request.
 *
 * The reference-data screen is parameterized by component (design › UI): each
 * component scope gets its own generated client and API base. The TMF base
 * paths are fixed by the contracts' server URLs
 * (`/tmf-api/productCatalogManagement/v5`, `/tmf-api/serviceCatalogManagement/v5`,
 * `/tmf-api/processFlowManagement/v4`,
 * `/tmf-api/identityAccessManagement/v1`,
 * `/tmf-api/modelRegistryManagement/v1`,
 * `/tmf-api/event/v4`).
 */
import { createContext, useContext, useMemo, type ReactNode } from 'react';
import {
  createEventHubClient,
  createIdentityAccessClient,
  createModelRegistryClient,
  createOrchestrationClient,
  createProductCatalogClient,
  createServiceCatalogClient,
} from '@galaxy/api-clients';
import type { Client } from 'openapi-fetch';
import type { paths as PcPaths } from '@galaxy/api-clients/generated/product-catalog';
import type { paths as ScPaths } from '@galaxy/api-clients/generated/service-catalog';
import type { paths as OrchestrationPaths } from '@galaxy/api-clients/generated/orchestration';
import type { paths as IaPaths } from '@galaxy/api-clients/generated/identity-access';
import type { paths as ModelRegistryPaths } from '@galaxy/api-clients/generated/model-registry';
import type { paths as EventHubPaths } from '@galaxy/api-clients/generated/event-hub';
import { ApiError, parseTmfError } from './errors';

export const PRODUCT_CATALOG_TMF_BASE = '/tmf-api/productCatalogManagement/v5';
export const SERVICE_CATALOG_TMF_BASE = '/tmf-api/serviceCatalogManagement/v5';
export const ORCHESTRATION_TMF_BASE = '/tmf-api/processFlowManagement/v4';
export const IDENTITY_ACCESS_TMF_BASE = '/tmf-api/identityAccessManagement/v1';
export const MODEL_REGISTRY_TMF_BASE = '/tmf-api/modelRegistryManagement/v1';
export const EVENT_HUB_TMF_BASE = '/tmf-api/event/v4';

export type ProductCatalogClient = Client<PcPaths>;
export type ServiceCatalogClient = Client<ScPaths>;
export type IdentityAccessClient = Client<IaPaths>;
export type ModelRegistryClient = Client<ModelRegistryPaths>;
export type EventHubClient = Client<EventHubPaths>;

export interface GalaxyStudioClients {
  productCatalog: ProductCatalogClient;
  serviceCatalog: ServiceCatalogClient;
  orchestration: Client<OrchestrationPaths>;
  identityAccess: IdentityAccessClient;
  /** Model-registry client; always a client (empty base = same-origin). */
  modelRegistry: ModelRegistryClient;
  /**
   * Event-hub client, or `null` when no event-hub address is configured (a
   * null client cannot issue a request). Optional on hand-built test doubles
   * only: `ClientsProvider` resolves an omitted value to `null`, and
   * `useApi()` always returns the resolved (non-optional) shape.
   */
  eventHub?: EventHubClient | null;
}

/** The clients context value: `eventHub` is always present, null when unconfigured. */
export type ResolvedGalaxyStudioClients = Omit<GalaxyStudioClients, 'eventHub'> & {
  eventHub: EventHubClient | null;
};

export interface ClientFactoryOptions {
  productCatalogApiBaseUrl: string;
  serviceCatalogApiBaseUrl: string;
  /**
   * Orchestration API base URL (the TMF base path is appended). Empty string —
   * or omitted before the App wiring lands (task 2.8) — ⇒ same-origin.
   */
  orchestrationApiBaseUrl?: string;
  /**
   * Identity-access API base URL (the TMF base path is appended). Empty string
   * or omitted ⇒ same-origin (CloudFront forwards `/tmf-api/identityAccessManagement/*`).
   */
  identityAccessApiBaseUrl?: string;
  /**
   * Model-registry API base URL (the TMF base path is appended). Empty string
   * or omitted ⇒ same-origin (CloudFront forwards `/tmf-api/modelRegistryManagement/*`).
   */
  modelRegistryApiBaseUrl?: string;
  /**
   * Event-hub API base URL (the TMF base path is appended). Empty string or
   * omitted ⇒ not configured (`eventHub` is null); `'/'` ⇒ same-origin.
   */
  eventHubApiBaseUrl?: string;
  /** Returns the current in-memory access token (AuthProvider). */
  getAccessToken: () => string | null;
  fetchImpl?: typeof fetch;
}

/** Join a base URL and a path segment without doubling slashes. */
function joinUrl(base: string, path: string): string {
  const trimmed = base.replace(/\/+$/, '');
  return `${trimmed}${path}`;
}

/**
 * Build the catalog, orchestration, identity-access, model-registry and
 * event-hub clients with an auth+correlation fetch wrapper. The wrapper keeps
 * the Request headers
 * openapi-fetch set (such as `Content-Type` and a command's `Idempotency-Key`),
 * adds `Authorization` (in-memory token) and `X-Correlation-Id`; non-2xx
 * responses throw an `ApiError` carrying the TMF error body so the UI renders
 * the server's message verbatim. An empty `eventHubApiBaseUrl` builds
 * `eventHub: null` (not configured) rather than a same-origin client.
 */
export function createGalaxyStudioClients(opts: ClientFactoryOptions): ResolvedGalaxyStudioClients {
  const baseFetch = opts.fetchImpl ?? fetch;
  const authFetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    // openapi-fetch passes the built Request as `input`; a new `init.headers`
    // replaces, not merges with, the Request's headers, so copy them first.
    const headers = new Headers(input instanceof Request ? input.headers : undefined);
    if (init?.headers) {
      new Headers(init.headers).forEach((value, key) => headers.set(key, value));
    }
    const token = opts.getAccessToken();
    if (token) headers.set('Authorization', `Bearer ${token}`);
    if (!headers.has('X-Correlation-Id')) headers.set('X-Correlation-Id', crypto.randomUUID());
    const res = await baseFetch(input, { ...init, headers });
    if (!res.ok) {
      let body: unknown = null;
      try {
        body = await res.clone().json();
      } catch {
        body = null;
      }
      const correlationId = res.headers.get('X-Correlation-Id');
      throw new ApiError(parseTmfError(res.status, body, correlationId));
    }
    return res;
  };
  return {
    productCatalog: createProductCatalogClient(joinUrl(opts.productCatalogApiBaseUrl, PRODUCT_CATALOG_TMF_BASE), { fetch: authFetch }),
    serviceCatalog: createServiceCatalogClient(joinUrl(opts.serviceCatalogApiBaseUrl, SERVICE_CATALOG_TMF_BASE), { fetch: authFetch }),
    orchestration: createOrchestrationClient(joinUrl(opts.orchestrationApiBaseUrl ?? '', ORCHESTRATION_TMF_BASE), {
      fetch: authFetch,
    }),
    identityAccess: createIdentityAccessClient(
      joinUrl(opts.identityAccessApiBaseUrl ?? '', IDENTITY_ACCESS_TMF_BASE),
      { fetch: authFetch },
    ),
    modelRegistry: createModelRegistryClient(
      joinUrl(opts.modelRegistryApiBaseUrl ?? '', MODEL_REGISTRY_TMF_BASE),
      { fetch: authFetch },
    ),
    eventHub:
      (opts.eventHubApiBaseUrl ?? '') === ''
        ? null
        : createEventHubClient(joinUrl(opts.eventHubApiBaseUrl ?? '', EVENT_HUB_TMF_BASE), {
            fetch: authFetch,
          }),
  };
}

const ClientsContext = createContext<ResolvedGalaxyStudioClients | null>(null);

export function ClientsProvider({ clients, children }: { clients: GalaxyStudioClients; children: ReactNode }) {
  const resolved = useMemo<ResolvedGalaxyStudioClients>(
    () => ({ ...clients, eventHub: clients.eventHub ?? null }),
    [clients],
  );
  return <ClientsContext.Provider value={resolved}>{children}</ClientsContext.Provider>;
}

export function useApi(): ResolvedGalaxyStudioClients {
  const ctx = useContext(ClientsContext);
  if (!ctx) throw new Error('useApi must be used inside <ClientsProvider>');
  return ctx;
}

/** A fresh idempotency key per command invocation (AGENTS.md §8.2). */
export function idempotencyKey(): string {
  return crypto.randomUUID();
}
