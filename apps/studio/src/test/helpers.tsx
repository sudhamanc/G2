/**
 * Test helpers — render the reference-data screen (or a route) inside the
 * provider stack with fake API clients and a fixed auth user. Everything the
 * views consume is injectable; nothing hits the network.
 */
import { render, type RenderResult } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { vi } from 'vitest';
import { AuthContext, type AuthContextValue } from '@/lib/auth/AuthProvider';
import { ClientsProvider, type GalaxyStudioClients } from '@/lib/api/clients';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import { rolesOfGroups } from '@/lib/roles';
import type { ReferenceDataEntry } from '@/features/reference-data/useReferenceData';

export interface FakeCall {
  method: 'GET' | 'POST' | 'PATCH';
  path: string;
  body?: unknown;
  headers?: Record<string, string>;
  query?: Record<string, unknown>;
}

export interface FakeClientOptions {
  GET?: (path: string, query?: Record<string, unknown>) => Promise<{ data?: unknown; error?: unknown }>;
  POST?: (path: string, body?: unknown, headers?: Record<string, string>) => Promise<{ data?: unknown; error?: unknown }>;
  PATCH?: (path: string, body?: unknown, pathParams?: Record<string, unknown>, headers?: Record<string, string>) => Promise<{ data?: unknown; error?: unknown }>;
}

export interface FakeClients {
  clients: GalaxyStudioClients;
  calls: FakeCall[];
}

/** A catalog-client fake that dispatches by path. A handler's `{ error }`
 *  result THROWS an ApiError, mirroring the real client's auth-fetch wrapper
 *  (the API's TMF error becomes the thrown error). Calls are pushed onto the
 *  SHARED log so both scopes' calls are visible to the test. */
function fakeCatalogClient(opts: FakeClientOptions, calls: FakeCall[]) {
  const wrap = async <T extends { data?: unknown; error?: unknown }>(result: T | Promise<T>): Promise<T> => {
    const resolved = await result;
    if (resolved.error) {
      const err = resolved.error as Record<string, unknown>;
      throw new ApiError(
        parseTmfError(
          typeof err.status === 'number' ? err.status : 400,
          err,
          typeof err.correlationId === 'string' ? err.correlationId : null,
        ),
      );
    }
    return resolved;
  };
  const client = {
    GET: vi.fn(async (path: string, request?: { params?: { query?: Record<string, unknown> } }) => {
      calls.push({ method: 'GET', path, query: request?.params?.query });
      return wrap(opts.GET?.(path, request?.params?.query) ?? { data: [] });
    }),
    POST: vi.fn(async (path: string, request?: { body?: unknown; headers?: Record<string, string> }) => {
      calls.push({ method: 'POST', path, body: request?.body, headers: request?.headers });
      return wrap(opts.POST?.(path, request?.body, request?.headers) ?? { data: {} });
    }),
    PATCH: vi.fn(async (path: string, request?: { body?: unknown; params?: { path?: Record<string, unknown> }; headers?: Record<string, string> }) => {
      calls.push({ method: 'PATCH', path, body: request?.body, headers: request?.headers, query: request?.params?.path });
      return wrap(opts.PATCH?.(path, request?.body, request?.params?.path, request?.headers) ?? { data: {} });
    }),
  };
  return { client, calls };
}

/** Both catalog scopes share the fake options in tests (the screen is
 *  parameterized; tests pin which scope a call went to via the calls log). */
export function fakeStudioClients(opts: FakeClientOptions): FakeClients {
  const calls: FakeCall[] = [];
  const product = fakeCatalogClient(opts, calls);
  const service = fakeCatalogClient(opts, calls);
  return {
    clients: {
      productCatalog: product.client as unknown as GalaxyStudioClients['productCatalog'],
      serviceCatalog: service.client as unknown as GalaxyStudioClients['serviceCatalog'],
    },
    calls,
  };
}

export interface RenderScreenOptions {
  /** Cognito groups of the fixed user (canonical names). */
  groups?: string[];
  clients?: FakeClientOptions;
}

export interface RenderScreenResult extends RenderResult {
  calls: FakeCall[];
  queryClient: QueryClient;
}

export function renderScreen(options: RenderScreenOptions = {}): RenderScreenResult {
  const { groups = ['orderOperations'], clients = {} } = options;
  const fake = fakeStudioClients(clients);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const authValue: AuthContextValue = {
    status: 'signedIn',
    user: { sub: 'test-sub', groups, roles: rolesOfGroups(groups), email: 'ops@galaxy.test' },
    getAccessToken: () => 'fake-token',
    signIn: vi.fn(async () => undefined),
    signOut: vi.fn(),
  };
  const result = render(
    <AuthContext.Provider value={authValue}>
      <QueryClientProvider client={queryClient}>
        <ClientsProvider clients={fake.clients}>
          <ScreenUnderTest />
        </ClientsProvider>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
  return { ...result, calls: fake.calls, queryClient };
}

// Imported lazily to keep the helper's import graph small.
import { ReferenceDataScreen } from '@/features/reference-data/ReferenceDataScreen';

function ScreenUnderTest() {
  return <ReferenceDataScreen />;
}

/** A reference-data entry fixture (id/href/@type per the TMF630 shape). */
export function entryFixture(overrides: Partial<ReferenceDataEntry> & { id: string; code: string }): ReferenceDataEntry {
  return {
    href: `/tmf-api/productCatalogManagement/v5/referenceData/${overrides.id}`,
    '@type': 'ReferenceData',
    type: 'reasonCode',
    name: `Entry ${overrides.code}`,
    status: 'active',
    ...overrides,
  } as ReferenceDataEntry;
}
