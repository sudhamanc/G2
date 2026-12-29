/**
 * Studio screen test helpers (task 2.2): render a component or a real route of
 * the Studio route tree inside the provider stack (auth context, TanStack
 * Query, generated-client context and the Studio live-events wrapper over the
 * shared ui-kit provider) with fake API clients and an in-memory fake live
 * transport. Nothing hits the network.
 *
 * `fakeTransport()` mirrors the Portal helper: it records connects,
 * subscriptions and the token returned by the provider's `getAccessToken` on
 * each connect, and can emit events, drive the connection state
 * (`onStateChange`) or fail the next connect.
 */
import { render, type RenderResult } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRouter, RouterProvider } from '@tanstack/react-router';
import type { ReactNode } from 'react';
import { vi } from 'vitest';
import type { ConnectionState, EventsTransport, LiveEvent } from '@galaxy/ui-kit';
import { AuthContext, type AuthContextValue } from '@/lib/auth/AuthProvider';
import { ClientsProvider } from '@/lib/api/clients';
import { LiveEventsProvider } from '@/lib/events/LiveEventsProvider';
import { rolesOfGroups } from '@/lib/roles';
import { routeTree } from '@/router';
import { fakeStudioClients, type FakeCall, type FakeClientOptions, type FakeClients } from './helpers';

export interface FakeTransportState {
  connects: number;
  disconnects: number;
  /** Every channel list passed to `transport.subscribe`. */
  subscriptions: { paths: string[]; handler: (event: LiveEvent) => void }[];
  /** Token returned by the provider's `getAccessToken` at each connect call. */
  tokens: (string | null)[];
}

export interface FakeTransport {
  transport: EventsTransport;
  state: FakeTransportState;
  /**
   * Token getter captured from the transportFactory options by
   * `renderStudioProviders`; connect() records what it returns.
   */
  getAccessToken: (() => string | null) | null;
  /** Deliver an event to every active subscription. */
  emit: (event: LiveEvent) => void;
  /** Drive the connection state and notify `onStateChange` listeners. */
  emitState: (state: ConnectionState) => void;
  /** Make the next `connect()` reject (then reset). */
  failNextConnect: () => void;
  /** True when an active subscription includes the channel path. */
  hasSubscription: (path: string) => boolean;
}

export function fakeTransport(): FakeTransport {
  const state: FakeTransportState = { connects: 0, disconnects: 0, subscriptions: [], tokens: [] };
  const listeners = new Set<(state: ConnectionState) => void>();
  let current: ConnectionState = 'disconnected';
  let failNext = false;

  const fake: FakeTransport = {
    transport: {
      connect: vi.fn(async () => {
        state.connects += 1;
        state.tokens.push(fake.getAccessToken?.() ?? null);
        if (failNext) {
          failNext = false;
          current = 'disconnected';
          throw new Error('connect failed');
        }
        current = 'connected';
      }),
      subscribe: vi.fn((paths: string[], handler: (event: LiveEvent) => void) => {
        const entry = { paths: [...paths], handler };
        state.subscriptions.push(entry);
        return () => {
          state.subscriptions = state.subscriptions.filter((item) => item !== entry);
        };
      }),
      disconnect: vi.fn(() => {
        state.disconnects += 1;
        current = 'disconnected';
        state.subscriptions = [];
      }),
      state: () => current,
      onStateChange: (listener: (state: ConnectionState) => void) => {
        listeners.add(listener);
        return () => {
          listeners.delete(listener);
        };
      },
    },
    state,
    getAccessToken: null,
    emit: (event: LiveEvent) => {
      for (const subscription of [...state.subscriptions]) subscription.handler(event);
    },
    emitState: (next: ConnectionState) => {
      current = next;
      for (const listener of [...listeners]) listener(next);
    },
    failNextConnect: () => {
      failNext = true;
    },
    hasSubscription: (path: string) =>
      state.subscriptions.some((subscription) => subscription.paths.includes(path)),
  };
  return fake;
}

export interface StudioUser {
  sub: string;
  groups: string[];
  email?: string;
}

export interface StudioRenderOptions {
  /** Signed-in user; null signs out. Default: ops-1 with orderOperations. */
  user?: StudioUser | null;
  /** Fake clients: the `fakeStudioClients()` result or its options. */
  clients?: FakeClients | FakeClientOptions;
  /** Injectable fake live transport (default: a fresh `fakeTransport()`). */
  transport?: FakeTransport;
  /** Live endpoint; default `wss://events.test`, null = not configured. */
  endpoint?: string | null;
  /** Token getter handed to the live provider (default `fake-cognito-jwt`). */
  getAccessToken?: () => string | null;
}

export interface RenderStudioResult extends RenderResult {
  queryClient: QueryClient;
  calls: FakeCall[];
  transport: FakeTransport;
}

const DEFAULT_USER: StudioUser = { sub: 'ops-1', groups: ['orderOperations'], email: 'ops@galaxy.test' };

function isFakeClients(value: FakeClients | FakeClientOptions): value is FakeClients {
  return 'clients' in value && 'calls' in value;
}

function resolveClients(input: StudioRenderOptions['clients']): FakeClients {
  if (input === undefined) return fakeStudioClients({});
  return isFakeClients(input) ? input : fakeStudioClients(input);
}

/** Render a component tree inside the full Studio provider stack (no router). */
export function renderStudioProviders(
  ui: ReactNode,
  opts: StudioRenderOptions = {},
): RenderStudioResult {
  const user = opts.user === undefined ? DEFAULT_USER : opts.user;
  const fakeClients = resolveClients(opts.clients);
  const transport = opts.transport ?? fakeTransport();
  const endpoint = opts.endpoint === undefined ? 'wss://events.test' : opts.endpoint;
  const getAccessToken = opts.getAccessToken ?? (() => 'fake-cognito-jwt');
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const authValue: AuthContextValue = {
    status: user ? 'signedIn' : 'signedOut',
    user: user
      ? { sub: user.sub, groups: user.groups, roles: rolesOfGroups(user.groups), email: user.email }
      : null,
    getAccessToken,
    signIn: vi.fn(async () => undefined),
    signOut: vi.fn(),
  };

  const result = render(
    <AuthContext.Provider value={authValue}>
      <QueryClientProvider client={queryClient}>
        <ClientsProvider clients={fakeClients.clients}>
          <LiveEventsProvider
            userId={user?.sub ?? null}
            endpoint={endpoint}
            getAccessToken={getAccessToken}
            transportFactory={(factoryOptions) => {
              transport.getAccessToken = factoryOptions.getAccessToken;
              return transport.transport;
            }}
          >
            {ui}
          </LiveEventsProvider>
        </ClientsProvider>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );

  return { ...result, queryClient, calls: fakeClients.calls, transport };
}

/** Render a route of the real Studio route tree with a memory history. */
export async function renderStudioRoute(
  path: string,
  opts: StudioRenderOptions = {},
): Promise<RenderStudioResult & { router: ReturnType<typeof createRouter> }> {
  const history = createMemoryHistory({ initialEntries: [path] });
  const router = createRouter({ routeTree, history });
  const result = renderStudioProviders(<RouterProvider router={router} />, opts);
  // Let the router finish its initial load.
  await vi.waitFor(() => {
    if (router.state.isLoading) throw new Error('router still loading');
  });
  return Object.assign(result, { router }) as RenderStudioResult & {
    router: ReturnType<typeof createRouter>;
  };
}
