/**
 * API client wiring — the generated openapi-fetch clients (never hand-written
 * API types) with the caller's in-memory Cognito token and a correlation id on
 * every request.
 *
 * The reference-data screen is parameterized by component (design › UI): each
 * component scope gets its own generated client and API base. The TMF base
 * paths are fixed by the contracts' server URLs
 * (`/tmf-api/productCatalogManagement/v5`, `/tmf-api/serviceCatalogManagement/v5`).
 */
import { createContext, useContext, type ReactNode } from 'react';
import { createProductCatalogClient, createServiceCatalogClient } from '@galaxy/api-clients';
import type { Client } from 'openapi-fetch';
import type { paths as PcPaths } from '@galaxy/api-clients/generated/product-catalog';
import type { paths as ScPaths } from '@galaxy/api-clients/generated/service-catalog';
import { ApiError, parseTmfError } from './errors';

export const PRODUCT_CATALOG_TMF_BASE = '/tmf-api/productCatalogManagement/v5';
export const SERVICE_CATALOG_TMF_BASE = '/tmf-api/serviceCatalogManagement/v5';

export type ProductCatalogClient = Client<PcPaths>;
export type ServiceCatalogClient = Client<ScPaths>;

export interface GalaxyStudioClients {
  productCatalog: ProductCatalogClient;
  serviceCatalog: ServiceCatalogClient;
}

export interface ClientFactoryOptions {
  productCatalogApiBaseUrl: string;
  serviceCatalogApiBaseUrl: string;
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
 * Build both catalog clients with an auth+correlation fetch wrapper. The
 * wrapper adds `Authorization` (in-memory token) and `X-Correlation-Id`;
 * non-2xx responses throw an `ApiError` carrying the TMF error body so the UI
 * renders the server's message verbatim.
 */
export function createGalaxyStudioClients(opts: ClientFactoryOptions): GalaxyStudioClients {
  const baseFetch = opts.fetchImpl ?? fetch;
  const authFetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const headers = new Headers(init?.headers);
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
  };
}

const ClientsContext = createContext<GalaxyStudioClients | null>(null);

export function ClientsProvider({ clients, children }: { clients: GalaxyStudioClients; children: ReactNode }) {
  return <ClientsContext.Provider value={clients}>{children}</ClientsContext.Provider>;
}

export function useApi(): GalaxyStudioClients {
  const ctx = useContext(ClientsContext);
  if (!ctx) throw new Error('useApi must be used inside <ClientsProvider>');
  return ctx;
}

/** A fresh idempotency key per command invocation (AGENTS.md §8.2). */
export function idempotencyKey(): string {
  return crypto.randomUUID();
}
