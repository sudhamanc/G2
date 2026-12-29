/**
 * Test helpers — render a route (or component) inside the full provider
 * stack with fake API clients, a fixed auth user and a fake live-events
 * transport. Everything the views consume is injectable; nothing hits the
 * network.
 */
import { render, type RenderResult } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRouter, RouterProvider } from '@tanstack/react-router';
import type { ReactNode } from 'react';
import { vi } from 'vitest';
import { AuthContext, type AuthContextValue } from '@/lib/auth/AuthProvider';
import { ClientsProvider, type GalaxyClients, type IdentityAccessClient, type ProjectManagementClient } from '@/lib/api/clients';
import { LiveEventsProvider } from '@/lib/events/LiveEventsProvider';
import type { ConnectionState, EventsTransport, LiveEvent } from '@/lib/events/transport';
import { routeTree } from '@/router';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import type { components } from '@galaxy/api-clients/generated/project-management';

type CustomerProject = components['schemas']['CustomerProject'];

export interface FakeCall {
  method: 'GET' | 'POST' | 'PATCH' | 'DELETE';
  path: string;
  body?: unknown;
  /** Query parameters recorded for GET calls. */
  query?: Record<string, unknown>;
}

export interface FakeClientOptions {
  GET?: (path: string, query?: Record<string, unknown>) => Promise<{ data?: unknown; error?: unknown }>;
  POST?: (
    path: string,
    body?: unknown,
    pathParams?: Record<string, unknown>,
    query?: Record<string, unknown>,
  ) => Promise<{ data?: unknown; error?: unknown }>;
  PATCH?: (path: string, body?: unknown, pathParams?: Record<string, unknown>) => Promise<{ data?: unknown; error?: unknown }>;
  DELETE?: (path: string, pathParams?: Record<string, unknown>) => Promise<{ data?: unknown; error?: unknown }>;
}

export interface FakeClient {
  client: ProjectManagementClient;
  calls: FakeCall[];
}

/** A project-management client fake that dispatches by path. A handler's
 *  `{ error }` result THROWS an ApiError, mirroring the real client's
 *  auth-fetch wrapper (the API's TMF error becomes the thrown error). */
export function fakePmClient(opts: FakeClientOptions): FakeClient {
  const calls: FakeCall[] = [];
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
    POST: vi.fn(async (path: string, request?: { body?: unknown; params?: { path?: Record<string, unknown>; query?: Record<string, unknown> } }) => {
      calls.push({ method: 'POST', path, body: request?.body });
      return wrap(opts.POST?.(path, request?.body, request?.params?.path, request?.params?.query) ?? { data: {} });
    }),
    PATCH: vi.fn(async (path: string, request?: { body?: unknown; params?: { path?: Record<string, unknown> } }) => {
      calls.push({ method: 'PATCH', path, body: request?.body });
      return wrap(opts.PATCH?.(path, request?.body, request?.params?.path) ?? { data: {} });
    }),
    DELETE: vi.fn(async (path: string, request?: { params?: { path?: Record<string, unknown> } }) => {
      calls.push({ method: 'DELETE', path });
      return wrap(opts.DELETE?.(path, request?.params?.path) ?? { data: {} });
    }),
  };
  return { client: client as unknown as ProjectManagementClient, calls };
}

export function fakeIdentityClient(): IdentityAccessClient {
  return {
    GET: vi.fn(async () => ({ data: [] })),
    POST: vi.fn(async () => ({ data: {} })),
    PATCH: vi.fn(async () => ({ data: {} })),
    DELETE: vi.fn(async () => ({ data: {} })),
  } as unknown as IdentityAccessClient;
}

export interface FakeTransportOptions {
  /** Whether the fake exposes the optional `onStateChange` hook (default true). */
  onStateChange?: boolean;
}

export interface FakeTransport {
  transport: EventsTransport;
  /** Recorded connect calls and subscription paths. */
  state: { connects: number; subscriptions: { paths: string[]; handler: (event: LiveEvent) => void }[]; tokens: (string | null)[] };
  /** Deliver an event to every active subscription. */
  emit: (event: LiveEvent) => void;
  /** Simulate a transport-level connection state transition (close/error/reconnect). */
  emitState: (state: ConnectionState) => void;
  /** Make the next `connect()` reject once (then the following connect succeeds). */
  failNextConnect: () => void;
}

export function fakeTransport(
  getToken?: () => string | null,
  options: FakeTransportOptions = {},
): FakeTransport {
  const state: FakeTransport['state'] = { connects: 0, subscriptions: [], tokens: [] };
  const listeners = new Set<(state: ConnectionState) => void>();
  let current: ConnectionState = 'disconnected';
  let failNext = false;

  const emitState = (next: ConnectionState) => {
    current = next;
    for (const listener of [...listeners]) listener(next);
  };

  const base: Omit<EventsTransport, 'onStateChange'> = {
    connect: vi.fn(async () => {
      state.connects += 1;
      state.tokens.push(getToken ? getToken() : null);
      if (failNext) {
        failNext = false;
        current = 'disconnected';
        throw new Error('connect failed');
      }
      current = 'connected';
    }),
    subscribe: vi.fn((paths: string[], handler: (event: LiveEvent) => void) => {
      state.subscriptions.push({ paths, handler });
      return () => {
        state.subscriptions = state.subscriptions.filter((s) => s.handler !== handler);
      };
    }),
    disconnect: vi.fn(() => {
      current = 'disconnected';
    }),
    state: () => current,
  };
  const transport: EventsTransport =
    options.onStateChange === false
      ? base
      : {
          ...base,
          onStateChange: (listener: (next: ConnectionState) => void) => {
            listeners.add(listener);
            return () => {
              listeners.delete(listener);
            };
          },
        };
  return {
    transport,
    state,
    emit: (event: LiveEvent) => {
      for (const sub of state.subscriptions) sub.handler(event);
    },
    emitState,
    failNextConnect: () => {
      failNext = true;
    },
  };
}

export interface ViewOptions {
  user?: { sub: string; groups: string[]; email?: string } | null;
  pm?: FakeClient;
  identity?: IdentityAccessClient;
  transport?: FakeTransport;
  endpoint?: string | null;
  /** `false` returns while queries are still pending (loading-state tests). */
  settle?: boolean;
}

function authValue(user: ViewOptions['user']): AuthContextValue {
  return {
    status: user ? 'signedIn' : 'signedOut',
    user: user ?? null,
    getAccessToken: () => 'fake-cognito-jwt',
    signIn: vi.fn(),
    signOut: vi.fn(),
  };
}

/** Render a component tree inside the full provider stack (no router). */
export function renderProviders(
  ui: ReactNode,
  opts: ViewOptions = {},
): RenderResult & { queryClient: QueryClient } {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const pm = opts.pm ?? fakePmClient({});
  const transport = opts.transport ?? fakeTransport();
  // A renderRoute / renderProviders without an explicit user is a signed-in
  // session: the auth context and the live-events provider's userId must
  // agree (a null userId disables the ui-kit live session).
  const user = opts.user ?? { sub: 'pm-1', groups: ['customerProjectManager'] };
  const result = render(
    <AuthContext.Provider value={authValue(user)}>
      <QueryClientProvider client={queryClient}>
        <ClientsProvider clients={{ pm: pm.client, identity: opts.identity ?? fakeIdentityClient() } as GalaxyClients}>
          <LiveEventsProvider
            userId={user?.sub ?? null}
            endpoint={opts.endpoint === undefined ? 'wss://events.test' : opts.endpoint}
            getAccessToken={() => 'fake-cognito-jwt'}
            transportFactory={() => transport.transport}
          >
            {ui}
          </LiveEventsProvider>
        </ClientsProvider>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
  return Object.assign(result, { queryClient });
}

/** Render a route of the real route tree with a memory history. */
export async function renderRoute(
  path: string,
  opts: ViewOptions = {},
): Promise<RenderResult & { router: ReturnType<typeof createRouter> }> {
  const history = createMemoryHistory({ initialEntries: [path] });
  const router = createRouter({ routeTree, history });
  const result = renderProviders(<RouterProvider router={router} />, opts);
  // Let the router finish its initial load.
  await vi.waitFor(() => {
    if (router.state.isLoading) throw new Error('router still loading');
  });
  if (opts.settle === false) {
    return Object.assign(result, { router }) as RenderResult & { router: ReturnType<typeof createRouter> };
  }
  // Flush effect-triggered queries, then wait until none are in flight and
  // rendered content exists — immediate getByTestId assertions must not race
  // the first data render (notably under parallel CPU load).
  await new Promise((resolve) => setTimeout(resolve, 0));
  await vi.waitFor(
    () => {
      if (result.queryClient.isFetching() > 0 || result.queryClient.isMutating() > 0) {
        throw new Error('route queries still in flight');
      }
      if (document.querySelector('[data-testid]') === null) {
        throw new Error('route content not rendered yet');
      }
    },
    { timeout: 5000 },
  );
  await new Promise((resolve) => setTimeout(resolve, 0));
  return Object.assign(result, { router }) as RenderResult & { router: ReturnType<typeof createRouter> };
}

type Document = components['schemas']['Document'];
type Note = components['schemas']['Note'];
type ProjectSite = components['schemas']['ProjectSite'];
type Milestone = components['schemas']['Milestone'];

/** Build a Document fixture (header with current version). */
export function documentFixture(overrides: Partial<Document> & { id: string }): Document {
  return {
    href: `/tmf-api/projectManagement/v5/document/${overrides.id}`,
    '@type': 'Document',
    name: `Document ${overrides.id}`,
    documentType: 'sow',
    mimeType: 'application/pdf',
    version: 1,
    relatedParty: [{ id: 'pm-1', role: 'author', name: 'PM One' }],
    customerProjectId: 'proj-1',
    fileName: 'document.pdf',
    sizeBytes: 1024,
    createdDate: '2026-12-10T10:00:00Z',
    lastUpdated: '2026-12-10T10:00:00Z',
    ...overrides,
  };
}

/** Build a Note fixture. */
export function noteFixture(overrides: Partial<Note> & { id: string }): Note {
  return {
    href: `/tmf-api/projectManagement/v5/note/${overrides.id}`,
    '@type': 'Note',
    text: `Note ${overrides.id}`,
    author: 'pm-1',
    createdAt: '2026-12-14T11:00:00Z',
    customerProjectId: 'proj-1',
    ...overrides,
  };
}

/** Build a CustomerProject fixture. */
export function projectFixture(overrides: Partial<CustomerProject> & { id: string }): CustomerProject {
  return {
    href: `/tmf-api/projectManagement/v5/customerProject/${overrides.id}`,
    '@type': 'CustomerProject',
    name: `Project ${overrides.id}`,
    customerExternalId: 'ext-cust-9',
    state: 'active',
    source: 'orderFeed',
    createdDate: '2026-12-01T10:00:00Z',
    ownerUserId: null,
    executionReadiness: 'pending',
    ...overrides,
  };
}

/* -------------------------------------------------------------------------- */
/* Portal status view seed fixtures (task 3.2)                                */
/* -------------------------------------------------------------------------- */

/** Seed sites keyed by id for `proj-1`: site-a carries "OTT Security"
 *  completed and "DIA" inProgress; site-b carries "OTT Security" pending
 *  (order item oi-9). `proj-2` has no sites and `proj-9` is another customer's
 *  project (403 from the API) — tests supply those through the client fake. */
const SITE_SEEDS: Record<string, Partial<ProjectSite>> = {
  'site-a': {
    customerProjectId: 'proj-1',
    siteCode: 'SITE-A',
    siteName: 'Site A',
    rolledUpStatus: 'inProgress',
    services: [
      { orderItemId: 'oi-1', orderId: 'po-1', name: 'OTT Security', fulfillmentStatus: 'completed' },
      { orderItemId: 'oi-2', orderId: 'po-1', name: 'DIA', fulfillmentStatus: 'inProgress' },
    ],
    lastUpdated: '2026-12-19T10:00:00Z',
  },
  'site-b': {
    customerProjectId: 'proj-1',
    siteCode: 'SITE-B',
    siteName: 'Site B',
    rolledUpStatus: 'pending',
    services: [
      { orderItemId: 'oi-9', orderId: 'po-2', name: 'OTT Security', fulfillmentStatus: 'pending' },
    ],
    lastUpdated: '2026-12-19T10:00:00Z',
  },
};

/** Build a ProjectSite fixture; known ids carry the proj-1 seeds. */
export function siteFixture(overrides: Partial<ProjectSite> & { id: string }): ProjectSite {
  const { id, ...rest } = overrides;
  const seed = SITE_SEEDS[id] ?? {};
  return {
    id,
    href: `/tmf-api/projectManagement/v5/projectSite/${id}`,
    '@type': 'ProjectSite',
    customerProjectId: 'proj-1',
    siteCode: id,
    siteName: `Site ${id}`,
    rolledUpStatus: 'pending',
    services: [],
    lastUpdated: '2026-12-19T10:00:00Z',
    ...seed,
    ...rest,
  };
}

/** Seed milestones keyed by id for `proj-1`: ms-2 is due 2027-03-31, pending
 *  and in jeopardy (reason naming order item oi-9); ms-1 is achieved at
 *  2027-02-20T10:00:00Z. */
const MILESTONE_SEEDS: Record<string, Partial<Milestone>> = {
  'ms-1': {
    customerProjectId: 'proj-1',
    orderId: 'po-1',
    name: 'Order po-1',
    dueDate: '2027-02-20T00:00:00Z',
    state: 'achieved',
    jeopardy: false,
    achievedDate: '2027-02-20T10:00:00Z',
  },
  'ms-2': {
    customerProjectId: 'proj-1',
    orderId: 'po-2',
    name: 'Order po-2',
    dueDate: '2027-03-31T00:00:00Z',
    state: 'pending',
    jeopardy: true,
    jeopardyReason: 'Order item oi-9 is in jeopardy',
  },
};

/** Build a Milestone fixture; known ids carry the proj-1 seeds. */
export function milestoneFixture(overrides: Partial<Milestone> & { id: string }): Milestone {
  const { id, ...rest } = overrides;
  const seed = MILESTONE_SEEDS[id] ?? {};
  return {
    id,
    href: `/tmf-api/projectManagement/v5/milestone/${id}`,
    '@type': 'Milestone',
    customerProjectId: 'proj-1',
    orderId: 'po-1',
    name: `Milestone ${id}`,
    dueDate: '2027-03-31T00:00:00Z',
    state: 'pending',
    jeopardy: false,
    ...seed,
    ...rest,
  };
}

export interface LiveEventFixtureInput {
  id?: string;
  type: string;
  subject?: string;
  orderId?: string;
  correlationId?: string;
  data?: Record<string, unknown>;
}

/** Build a LiveEvent from the pinned CloudEvents envelope fields (the channel
 *  payload mapped to `LiveEvent` by the transport). */
export function liveEventFixture(input: LiveEventFixtureInput): LiveEvent {
  const event: LiveEvent = { type: input.type };
  if (input.id !== undefined) event.id = input.id;
  if (input.subject !== undefined) event.subject = input.subject;
  if (input.orderId !== undefined) event.orderId = input.orderId;
  if (input.correlationId !== undefined) event.correlationId = input.correlationId;
  if (input.data !== undefined) event.data = input.data;
  return event;
}