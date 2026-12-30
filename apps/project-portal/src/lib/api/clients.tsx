/**
 * API client wiring — the generated openapi-fetch clients (never
 * hand-written API types) with the caller's in-memory Cognito token and a
 * correlation id on every request.
 *
 * Security: the shared AppSync events API key is NEVER embedded here or in
 * any frontend config (threat-model TM-1) — browser subscriptions authenticate
 * through the AppSync Events Lambda authorizer with the caller's JWT.
 */
import { createContext, useContext, type ReactNode } from 'react';
import {
  createIdentityAccessClient,
  createProjectManagementClient,
} from '@galaxy/api-clients';
import type { Client } from 'openapi-fetch';
import type { paths as PmPaths } from '@galaxy/api-clients/generated/project-management';
import type { paths as IaPaths } from '@galaxy/api-clients/generated/identity-access';
import { ApiError, parseTmfError } from './errors';

export type ProjectManagementClient = Client<PmPaths>;
export type IdentityAccessClient = Client<IaPaths>;

export interface GalaxyClients {
  pm: ProjectManagementClient;
  identity: IdentityAccessClient;
}

export interface ClientFactoryOptions {
  apiBaseUrl: string;
  /** Returns the current in-memory access token (AuthProvider). */
  getAccessToken: () => string | null;
  fetchImpl?: typeof fetch;
}

/**
 * Build both clients with an auth+correlation fetch wrapper. Commands carry
 * `Idempotency-Key` per call (the hooks generate one per mutation); the
 * wrapper adds `Authorization` and `X-Correlation-Id`.
 */
export function createGalaxyClients(opts: ClientFactoryOptions): GalaxyClients {
  const baseFetch = opts.fetchImpl ?? fetch;
  const authFetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    // The generated client passes a Request that already carries Content-Type and
    // Idempotency-Key. Headers given to fetch replace them, so start from those.
    const headers = new Headers(input instanceof Request ? input.headers : undefined);
    if (init?.headers) new Headers(init.headers).forEach((value, key) => headers.set(key, value));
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
    pm: createProjectManagementClient(opts.apiBaseUrl, { fetch: authFetch }),
    identity: createIdentityAccessClient(opts.apiBaseUrl, { fetch: authFetch }),
  };
}

const ClientsContext = createContext<GalaxyClients | null>(null);

export function ClientsProvider({ clients, children }: { clients: GalaxyClients; children: ReactNode }) {
  return <ClientsContext.Provider value={clients}>{children}</ClientsContext.Provider>;
}

export function useApi(): GalaxyClients {
  const ctx = useContext(ClientsContext);
  if (!ctx) throw new Error('useApi must be used inside <ClientsProvider>');
  return ctx;
}

/** A fresh idempotency key per command invocation (AGENTS.md §8.2). */
export function idempotencyKey(): string {
  return crypto.randomUUID();
}