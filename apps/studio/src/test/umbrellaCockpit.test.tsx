/**
 * Task 6.3 — Galaxy Studio umbrella cockpit on `/operations/umbrella-orders`.
 *
 * Covers: loading / empty / error / permission states; the umbrella order with
 * its child orders, rolled-up state, orderClassification and references; the
 * roll-up event trail; live updates via AppSync Events (subscription path,
 * cache patch on a roll-up state-change event, stale banner on disconnect);
 * the route rendering under the delivered Studio shell; CPQ-supplied strings
 * escaping as text; no token persisted in localStorage; keyboard navigation
 * and the WCAG 2.2 AA axe check.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { render, screen, waitFor, act } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRouter, RouterProvider } from '@tanstack/react-router';
import axe from 'axe-core';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { components as PoComponents } from '@galaxy/api-clients/generated/product-ordering';
import { AuthContext, type AuthContextValue } from '@/lib/auth/AuthProvider';
import { rolesOfGroups } from '@/lib/roles';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import { routeTree } from '@/router';
import {
  UmbrellaCockpitScreen,
  type EventsTransport,
  type LiveEvent,
  type ProductOrderingClient,
  type UmbrellaCockpitScreenProps,
} from '@/features/umbrella-cockpit/UmbrellaCockpitScreen';

type ProductOrder = PoComponents['schemas']['ProductOrder'];
type AuditRecord = PoComponents['schemas']['AuditRecord'];

const SRC = path.resolve(import.meta.dirname, '..');

// --------------------------------------------------------------- fixtures

function orderFixture(
  overrides: Partial<ProductOrder> & { id: string; state: ProductOrder['state'] },
): ProductOrder {
  return {
    href: `/tmf-api/productOrderingManagement/v5/productOrder/${overrides.id}`,
    '@type': 'ProductOrder',
    ...overrides,
  } as ProductOrder;
}

function umbrellaFixture(overrides: Partial<ProductOrder> = {}): ProductOrder {
  const id = overrides.id ?? 'u-1';
  return orderFixture({
    id,
    state: 'inProgress',
    orderClassification: 'umbrella',
    description: 'Acme multi-site rollout',
    // The CPQ natural key: product-ordering keys audit entries by the
    // externalId identifier when the order carries one (the delivered audit
    // convention), not by the internal order uuid.
    externalId: [
      {
        '@type': 'ExternalIdentifier',
        owner: 'cpq-simulator',
        externalIdentifierType: 'ProductOrder',
        id: `ext-${id}`,
      },
    ],
    agreementReference: {
      id: 'agr-1',
      href: '/tmf-api/agreementManagement/v5/agreement/agr-1',
      '@type': 'AgreementRef',
    },
    requestedCompletionDate: '2027-02-01T00:00:00Z',
    ...overrides,
  });
}

function childFixture(id: string, overrides: Partial<ProductOrder> = {}): ProductOrder {
  return orderFixture({
    id,
    state: 'inProgress',
    orderClassification: 'child',
    description: `Child ${id} site rollout`,
    parentOrderReference: { id: 'u-1', '@type': 'ProductOrderRef' },
    agreementReference: { id: 'agr-1', '@type': 'AgreementRef' },
    projectReference: { id: 'proj-1', '@type': 'CustomerProjectRef' },
    requestedCompletionDate: '2027-01-15T00:00:00Z',
    ...overrides,
  });
}

function auditFixture(overrides: Partial<AuditRecord> & { id: string }): AuditRecord {
  return {
    href: `/tmf-api/productOrderingManagement/v5/auditRecord/${overrides.id}`,
    '@type': 'AuditRecord',
    entityType: 'productOrder',
    entityId: 'ext-u-1',
    orderId: 'u-1',
    action: 'stateChange',
    actorId: 'ops-sub',
    actorType: 'human',
    correlationId: 'corr-audit-1',
    oldValues: { state: 'acknowledged' },
    newValues: { state: 'inProgress' },
    recordedAt: '2026-12-28T10:00:00Z',
    ...overrides,
  };
}

// ----------------------------------------------------------- fake clients

interface FakeGetResult {
  data?: unknown;
  error?: unknown;
}

interface FakeCall {
  path: string;
  query: Record<string, unknown>;
}

interface FakeOrderingClient {
  client: ProductOrderingClient;
  calls: FakeCall[];
}

/**
 * A product-ordering client fake that dispatches by path. A handler's
 * `{ error }` result throws an ApiError, mirroring the real client's auth-fetch
 * wrapper (a non-2xx becomes a thrown ApiError carrying the TMF error body).
 */
function fakeOrderingClient(opts: {
  GET?: (path: string, query?: Record<string, unknown>) => FakeGetResult | Promise<FakeGetResult>;
}): FakeOrderingClient {
  const calls: FakeCall[] = [];
  const GET = vi.fn(async (path: string, init?: { params?: { query?: Record<string, unknown> } }) => {
    const query = init?.params?.query ?? {};
    calls.push({ path, query });
    const resolved = await (opts.GET?.(path, query) ?? { data: [] });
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
    return { data: resolved.data };
  });
  return { client: { GET } as unknown as ProductOrderingClient, calls };
}

function ordersHandler(
  orders: ProductOrder[],
  audit: Record<string, AuditRecord[]> = {},
): (path: string, query?: Record<string, unknown>) => FakeGetResult {
  return (path, query) => {
    if (path === '/productOrder') return { data: orders };
    if (path === '/auditRecord') {
      const entityId = typeof query?.entityId === 'string' ? query.entityId : '';
      return { data: audit[entityId] ?? [] };
    }
    return { data: [] };
  };
}

// --------------------------------------------------------- fake transport

interface FakeTransportControl {
  transport: EventsTransport;
  paths: string[];
  emit: (event: LiveEvent) => void;
}

function fakeTransport(opts: { connected?: boolean } = {}): FakeTransportControl {
  const connected = opts.connected ?? true;
  const paths: string[] = [];
  let handlers: ((event: LiveEvent) => void)[] = [];
  const transport: EventsTransport = {
    connect: vi.fn(async () => {
      if (!connected) throw new Error('Events connection refused');
    }),
    subscribe: vi.fn((subscribePaths: string[], handler: (event: LiveEvent) => void) => {
      paths.push(...subscribePaths);
      handlers.push(handler);
      return () => {
        handlers = handlers.filter((h) => h !== handler);
      };
    }),
    disconnect: vi.fn(),
    state: () => (connected ? 'connected' : 'disconnected'),
  };
  return {
    transport,
    paths,
    emit(event: LiveEvent) {
      for (const handler of handlers) handler(event);
    },
  };
}

// ------------------------------------------------------------ render setup

function authValue(groups: string[] = ['orderOperations']): AuthContextValue {
  return {
    status: 'signedIn',
    user: {
      sub: 'ops-sub',
      groups,
      roles: rolesOfGroups(groups),
      email: 'ops@galaxy.test',
    },
    getAccessToken: () => 'fake-in-memory-token',
    signIn: vi.fn(async () => undefined),
    signOut: vi.fn(),
  };
}

function renderCockpit(props: UmbrellaCockpitScreenProps = {}, groups: string[] = ['orderOperations']) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const result = render(
    <AuthContext.Provider value={authValue(groups)}>
      <QueryClientProvider client={queryClient}>
        <UmbrellaCockpitScreen {...props} />
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
  return { ...result, queryClient };
}

async function expectNoAxeViolations(container: HTMLElement) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
}

/** A global fetch stub serving the two product-ordering reads (route test). */
function stubOrderingFetch(orders: ProductOrder[], audit: AuditRecord[]) {
  return vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = new URL(input instanceof Request ? input.url : String(input));
    if (url.pathname.endsWith('/productOrder')) {
      return new Response(JSON.stringify(orders), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    if (url.pathname.endsWith('/auditRecord')) {
      return new Response(JSON.stringify(audit), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    return new Response(
      JSON.stringify({ code: '404', reason: 'NotFound', message: 'not found' }),
      { status: 404, headers: { 'Content-Type': 'application/json' } },
    );
  });
}

const STORAGE_WRITES: string[] = [];

function installStorageSpy(name: 'localStorage' | 'sessionStorage') {
  const store = new Map<string, string>();
  const storage = {
    get length() {
      return store.size;
    },
    clear() {
      store.clear();
    },
    getItem(key: string) {
      return store.has(key) ? store.get(key) ?? null : null;
    },
    setItem(key: string, value: string) {
      store.set(key, String(value));
      STORAGE_WRITES.push(`${name}.${key}`);
    },
    removeItem(key: string) {
      store.delete(key);
    },
    key(index: number) {
      return [...store.keys()][index] ?? null;
    },
  };
  Object.defineProperty(window, name, { value: storage, configurable: true, writable: true });
}

beforeAll(() => {
  // TanStack Router scroll restoration calls window.scrollTo, which jsdom
  // does not implement.
  Object.defineProperty(window, 'scrollTo', { value: vi.fn(), writable: true, configurable: true });
  // Vitest's jsdom environment leaves the storage objects undefined on Node 22;
  // install spies so the "no token persisted" assertions observe real writes.
  if (typeof window.localStorage === 'undefined') installStorageSpy('localStorage');
  if (typeof window.sessionStorage === 'undefined') installStorageSpy('sessionStorage');
});

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  STORAGE_WRITES.length = 0;
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

// -------------------------------------------------------------- tests

describe('UmbrellaCockpitScreen — list states', () => {
  it('shows the loading skeleton while the order list query is pending', () => {
    const fake = fakeOrderingClient({ GET: () => new Promise(() => undefined) });
    renderCockpit({ orderingClient: fake.client });
    expect(screen.getByTestId('umbrella-cockpit-screen')).toBeInTheDocument();
    expect(screen.getByTestId('table-loading')).toBeInTheDocument();
  });

  it('shows the empty state when no umbrella order exists', async () => {
    const fake = fakeOrderingClient({ GET: ordersHandler([], {}) });
    renderCockpit({ orderingClient: fake.client });
    expect(await screen.findByTestId('umbrella-empty-state')).toBeInTheDocument();
    expect(screen.queryByTestId('umbrella-order-u-1')).not.toBeInTheDocument();
  });

  it('shows the error state with the TMF message and correlation id, and retries', async () => {
    let attempts = 0;
    const fake = fakeOrderingClient({
      GET: (path) => {
        if (path === '/productOrder') {
          attempts += 1;
          if (attempts === 1) {
            return {
              error: {
                status: 503,
                code: '503',
                reason: 'ServiceUnavailable',
                message: 'Order service unavailable',
                correlationId: 'corr-err-1',
              },
            };
          }
          return { data: [umbrellaFixture()] };
        }
        return { data: [] };
      },
    });
    renderCockpit({ orderingClient: fake.client });
    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByText('Order service unavailable')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-err-1');
    await userEvent.click(screen.getByTestId('error-retry'));
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    expect(attempts).toBe(2);
  });

  it('refuses callers without a delivered Studio role without calling the API', () => {
    const fake = fakeOrderingClient({ GET: ordersHandler([umbrellaFixture()], {}) });
    renderCockpit({ orderingClient: fake.client }, ['customerProjectManager']);
    expect(screen.getByTestId('umbrella-permission-denied')).toBeInTheDocument();
    expect(fake.calls).toHaveLength(0);
  });

  it('allows the admin role', async () => {
    const fake = fakeOrderingClient({ GET: ordersHandler([umbrellaFixture()], { 'ext-u-1': [] }) });
    renderCockpit({ orderingClient: fake.client }, ['admin']);
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
  });
});

describe('UmbrellaCockpitScreen — umbrella cockpit', () => {
  it('renders the umbrella order, child orders, rolled-up state, classification and references', async () => {
    const orders = [
      umbrellaFixture(),
      childFixture('c-1', { state: 'completed' }),
      childFixture('c-2', { state: 'inProgress' }),
      // Non-umbrella/other-parent rows never appear as umbrellas or as children.
      orderFixture({ id: 't-1', state: 'inProgress', orderClassification: 'transactional' }),
      childFixture('c-other', { parentOrderReference: { id: 'u-2', '@type': 'ProductOrderRef' } }),
    ];
    const audit = {
      'ext-u-1': [
        auditFixture({ id: 'a-1', oldValues: { state: 'acknowledged' }, newValues: { state: 'inProgress' } }),
        auditFixture({
          id: 'a-2',
          correlationId: 'corr-audit-2',
          recordedAt: '2026-12-28T09:00:00Z',
          oldValues: { state: 'inProgress' },
          newValues: { state: 'partial' },
        }),
      ],
    };
    const fake = fakeOrderingClient({ GET: ordersHandler(orders, audit) });
    renderCockpit({ orderingClient: fake.client });

    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();

    // Rolled-up state: text + tone (never color alone — StatusBadge carries an icon).
    const rollup = screen.getByTestId('umbrella-rollup-state');
    expect(rollup).toHaveTextContent('inProgress');
    expect(rollup).toHaveAttribute('data-tone', 'info');
    expect(rollup.querySelector('svg')).toBeInTheDocument();

    // orderClassification badge and the three references on the umbrella.
    expect(screen.getByTestId('umbrella-classification-u-1')).toHaveTextContent('umbrella');
    expect(screen.getByTestId('umbrella-agreement-u-1')).toHaveTextContent('agr-1');
    expect(screen.getByTestId('umbrella-parent-u-1')).toHaveTextContent('—');
    expect(screen.getByTestId('umbrella-project-u-1')).toHaveTextContent('—');

    // Child orders: only the children of the selected umbrella.
    expect(screen.getByTestId('umbrella-child-c-1')).toBeInTheDocument();
    expect(screen.getByTestId('umbrella-child-c-2')).toBeInTheDocument();
    expect(screen.queryByTestId('umbrella-child-c-other')).not.toBeInTheDocument();
    expect(screen.getByTestId('umbrella-child-state-c-1')).toHaveTextContent('completed');
    expect(screen.getByTestId('umbrella-child-state-c-1')).toHaveAttribute('data-tone', 'success');
    expect(screen.getByTestId('umbrella-child-classification-c-1')).toHaveTextContent('child');
    expect(screen.getByTestId('umbrella-child-parent-c-1')).toHaveTextContent('u-1');
    expect(screen.getByTestId('umbrella-child-agreement-c-1')).toHaveTextContent('agr-1');
    expect(screen.getByTestId('umbrella-child-project-c-1')).toHaveTextContent('proj-1');

    // The umbrella list excludes the transactional order.
    expect(screen.queryByTestId('umbrella-select-t-1')).not.toBeInTheDocument();
    expect(screen.getByTestId('umbrella-select-u-1')).toBeInTheDocument();

    // Roll-up event trail from the audit records.
    expect(await screen.findByTestId('umbrella-event-trail')).toBeInTheDocument();
    expect(await screen.findByTestId('umbrella-trail-a-1')).toHaveTextContent('acknowledged');
    expect(screen.getByTestId('umbrella-trail-a-1')).toHaveTextContent('inProgress');
    expect(screen.getByTestId('umbrella-trail-a-1')).toHaveTextContent('corr-audit-1');
    expect(screen.getByTestId('umbrella-trail-a-2')).toHaveTextContent('partial');

    // Query wiring: the generated paths and filters.
    expect(fake.calls.some((c) => c.path === '/productOrder' && c.query.limit === 200)).toBe(true);
    expect(
      fake.calls.some(
        (c) => c.path === '/auditRecord' && c.query.entityId === 'ext-u-1' && c.query.action === 'stateChange',
      ),
    ).toBe(true);
  });

  it('shows a child empty state when the umbrella has no child orders yet', async () => {
    const fake = fakeOrderingClient({ GET: ordersHandler([umbrellaFixture()], { 'ext-u-1': [] }) });
    renderCockpit({ orderingClient: fake.client });
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    expect(screen.getByTestId('umbrella-children-empty')).toBeInTheDocument();
  });

  it('shows an inline error with retry when the audit trail cannot be read', async () => {
    let auditAttempts = 0;
    const fake = fakeOrderingClient({
      GET: (path) => {
        if (path === '/productOrder') return { data: [umbrellaFixture()] };
        if (path === '/auditRecord') {
          auditAttempts += 1;
          if (auditAttempts === 1) {
            return {
              error: {
                status: 403,
                code: '403',
                reason: 'Forbidden',
                message: 'Not authorized to read the audit trail',
                correlationId: 'corr-audit-err',
              },
            };
          }
          return { data: [auditFixture({ id: 'a-1' })] };
        }
        return { data: [] };
      },
    });
    renderCockpit({ orderingClient: fake.client });
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByText('Not authorized to read the audit trail')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-audit-err');
    await userEvent.click(screen.getByTestId('error-retry'));
    expect(await screen.findByTestId('umbrella-trail-a-1')).toBeInTheDocument();
    expect(auditAttempts).toBe(2);
  });

  it("queries /auditRecord by the order's externalId entity key (the delivered audit convention)", async () => {
    // product-ordering keys audit stateChange entries by the order's
    // externalId when present — the ExternalIdentifier of type ProductOrder,
    // else the first entry — and never by the internal order uuid. The audit
    // API filters entityId exactly, so the cockpit must query with that key.
    const orders = [
      umbrellaFixture({
        externalId: [
          { '@type': 'ExternalIdentifier', owner: 'cpq', externalIdentifierType: 'Quote', id: 'quote-1' },
          { '@type': 'ExternalIdentifier', owner: 'cpq', externalIdentifierType: 'ProductOrder', id: 'ext-u-1' },
        ],
      }),
    ];
    const audit = { 'ext-u-1': [auditFixture({ id: 'a-ext' })] };
    const fake = fakeOrderingClient({ GET: ordersHandler(orders, audit) });
    renderCockpit({ orderingClient: fake.client });

    expect(await screen.findByTestId('umbrella-trail-a-ext')).toBeInTheDocument();
    expect(
      fake.calls.some(
        (c) => c.path === '/auditRecord' && c.query.entityId === 'ext-u-1' && c.query.action === 'stateChange',
      ),
    ).toBe(true);
    expect(fake.calls.some((c) => c.path === '/auditRecord' && c.query.entityId === 'u-1')).toBe(false);
  });

  it('falls back to the internal order id as the audit entity key when the order carries no externalId', async () => {
    const orders = [umbrellaFixture({ externalId: undefined })];
    const audit = { 'u-1': [auditFixture({ id: 'a-uuid', entityId: 'u-1' })] };
    const fake = fakeOrderingClient({ GET: ordersHandler(orders, audit) });
    renderCockpit({ orderingClient: fake.client });

    expect(await screen.findByTestId('umbrella-trail-a-uuid')).toBeInTheDocument();
    expect(
      fake.calls.some(
        (c) => c.path === '/auditRecord' && c.query.entityId === 'u-1' && c.query.action === 'stateChange',
      ),
    ).toBe(true);
  });
});

describe('UmbrellaCockpitScreen — live updates (AppSync Events)', () => {
  it('subscribes the selected order channel and updates the rolled-up state live on a roll-up event', async () => {
    const control = fakeTransport({ connected: true });
    const orders = [umbrellaFixture(), childFixture('c-1')];
    const fake = fakeOrderingClient({
      GET: ordersHandler(orders, { 'ext-u-1': [auditFixture({ id: 'a-1' })] }),
    });
    renderCockpit({ orderingClient: fake.client, transport: control.transport });
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    expect(screen.getByTestId('umbrella-live-indicator')).toHaveAttribute('data-state', 'connected');
    expect(screen.queryByTestId('umbrella-stale-banner')).not.toBeInTheDocument();
    await waitFor(() => expect(control.paths).toContain('/orders/u-1'));

    // The JWT is the caller's in-memory token — handed to the transport for the
    // AppSync Events Lambda authorizer (never an API key).
    expect(control.transport.connect).toHaveBeenCalled();

    // The delivered live-event convention (apps/project-portal/src/lib/events)
    // delivers the TMF event body directly as `LiveEvent.data`; a
    // ProductOrderStateChangeEvent body is `{ productOrder: { id, state } }`.
    act(() => {
      control.emit({
        type: 'galaxy.product-ordering.ProductOrderStateChangeEvent',
        subject: 'u-1',
        data: { productOrder: { id: 'u-1', state: 'completed' } },
      });
    });

    await waitFor(() => {
      const rollup = screen.getByTestId('umbrella-rollup-state');
      expect(rollup).toHaveTextContent('completed');
      expect(rollup).toHaveAttribute('data-tone', 'success');
    });
    // The live trail entry is appended alongside the audit trail; its id is
    // derived from the order and the new state (no eventId envelope field).
    expect(await screen.findByTestId('umbrella-trail-live-u-1-completed')).toHaveTextContent('inProgress');
    expect(screen.getByTestId('umbrella-trail-live-u-1-completed')).toHaveTextContent('completed');
  });

  it('reads the state from a flat event body and falls back to the event subject for the order id', async () => {
    const control = fakeTransport({ connected: true });
    const orders = [umbrellaFixture(), childFixture('c-1')];
    const fake = fakeOrderingClient({
      GET: ordersHandler(orders, { 'ext-u-1': [] }),
    });
    renderCockpit({ orderingClient: fake.client, transport: control.transport });
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    await waitFor(() => expect(control.paths).toContain('/orders/u-1'));

    act(() => {
      control.emit({
        type: 'galaxy.product-ordering.ProductOrderStateChangeEvent',
        subject: 'u-1',
        data: { productOrder: { state: 'partial' } },
      });
    });

    await waitFor(() => expect(screen.getByTestId('umbrella-rollup-state')).toHaveTextContent('partial'));
    expect(await screen.findByTestId('umbrella-trail-live-u-1-partial')).toBeInTheDocument();
  });

  it('shows the stale banner when the events connection is down', async () => {
    const control = fakeTransport({ connected: false });
    const fake = fakeOrderingClient({ GET: ordersHandler([umbrellaFixture()], { 'ext-u-1': [] }) });
    renderCockpit({ orderingClient: fake.client, transport: control.transport });
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByTestId('umbrella-live-indicator')).toHaveAttribute('data-state', 'disconnected');
    });
    expect(screen.getByTestId('umbrella-stale-banner')).toBeInTheDocument();
    expect(screen.getByTestId('umbrella-stale-banner')).toHaveTextContent(/stale/i);
  });
});

describe('UmbrellaCockpitScreen — route, security and accessibility', () => {
  it('renders the /operations/umbrella-orders route under the delivered Studio shell', async () => {
    vi.stubEnv('VITE_PRODUCT_ORDERING_API_BASE_URL', 'https://po.test');
    const orders = [umbrellaFixture(), childFixture('c-1', { state: 'completed' })];
    const fetchSpy = stubOrderingFetch(orders, [auditFixture({ id: 'a-1' })]);
    vi.stubGlobal('fetch', fetchSpy);

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const history = createMemoryHistory({ initialEntries: ['/operations/umbrella-orders'] });
    const router = createRouter({ routeTree, history });
    render(
      <AuthContext.Provider value={authValue(['orderOperations'])}>
        <QueryClientProvider client={queryClient}>
          <RouterProvider router={router} />
        </QueryClientProvider>
      </AuthContext.Provider>,
    );

    expect(await screen.findByTestId('studio-shell')).toBeInTheDocument();
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/operations/umbrella-orders');

    // The API call carried the in-memory token and a correlation id...
    const [input, init] = fetchSpy.mock.calls[0] as [RequestInfo | URL, RequestInit];
    const url = input instanceof Request ? input.url : String(input);
    expect(url).toContain('/tmf-api/productOrderingManagement/v5/productOrder');
    const headers = new Headers(init?.headers);
    expect(headers.get('Authorization')).toBe('Bearer fake-in-memory-token');
    expect(headers.get('X-Correlation-Id')).toBeTruthy();
    // ...and nothing was persisted to browser storage.
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
    expect(STORAGE_WRITES).toEqual([]);
  });

  it('renders CPQ-supplied strings as escaped text (no HTML injection)', async () => {
    const hostile = '<img src=x onerror="window.__xss=1">Acme & <script>window.__xss=2</script>';
    const orders = [
      umbrellaFixture({ description: hostile }),
      childFixture('c-1', { description: `<b>${hostile}</b>` }),
    ];
    const fake = fakeOrderingClient({ GET: ordersHandler(orders, { 'ext-u-1': [] }) });
    const { container } = renderCockpit({ orderingClient: fake.client });
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();

    // The hostile string is rendered verbatim as text, never as markup.
    expect(screen.getByTestId('umbrella-description-u-1')).toHaveTextContent(hostile);
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
    expect((window as unknown as { __xss?: number }).__xss).toBeUndefined();
    expect(window.localStorage.length).toBe(0);
    expect(STORAGE_WRITES).toEqual([]);

    // Source hygiene (threat-model code-review carry-forward 3): the new view
    // uses React text nodes only and never persists tokens in browser storage.
    for (const file of [
      path.join(SRC, 'features/umbrella-cockpit/UmbrellaCockpitScreen.tsx'),
      path.join(SRC, 'router.tsx'),
    ]) {
      const content = readFileSync(file, 'utf8');
      expect(content, `unsafe HTML injection in ${file}`).not.toMatch(/dangerouslySetInnerHTML/);
      expect(content, `browser storage use in ${file}`).not.toMatch(/localStorage|sessionStorage/);
    }
  });

  it('selects another umbrella with keyboard navigation only', async () => {
    const user = userEvent.setup();
    const orders = [
      umbrellaFixture({ id: 'u-1', description: 'First umbrella' }),
      umbrellaFixture({
        id: 'u-2',
        state: 'acknowledged',
        description: 'Second umbrella',
        agreementReference: { id: 'agr-2', '@type': 'AgreementRef' },
      }),
    ];
    const fake = fakeOrderingClient({ GET: ordersHandler(orders, { 'ext-u-1': [], 'ext-u-2': [] }) });
    renderCockpit({ orderingClient: fake.client });
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();

    await user.tab();
    expect(screen.getByTestId('umbrella-select-u-1')).toHaveFocus();
    await user.tab();
    const selectSecond = screen.getByTestId('umbrella-select-u-2');
    expect(selectSecond).toHaveFocus();
    expect(selectSecond).toHaveAttribute('aria-pressed', 'false');
    await user.keyboard('{Enter}');

    await waitFor(() => expect(screen.getByTestId('umbrella-order-u-2')).toBeInTheDocument());
    expect(screen.queryByTestId('umbrella-order-u-1')).not.toBeInTheDocument();
    expect(screen.getByTestId('umbrella-agreement-u-2')).toHaveTextContent('agr-2');
    expect(selectSecond).toHaveAttribute('aria-pressed', 'true');
  });

  it('passes the axe WCAG 2.2 AA accessibility check', async () => {
    const orders = [
      umbrellaFixture(),
      childFixture('c-1', { state: 'completed' }),
      childFixture('c-2', { state: 'inProgress' }),
    ];
    const fake = fakeOrderingClient({
      GET: ordersHandler(orders, { 'ext-u-1': [auditFixture({ id: 'a-1' })] }),
    });
    const control = fakeTransport({ connected: true });
    const { container } = renderCockpit({ orderingClient: fake.client, transport: control.transport });
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    expect(await screen.findByTestId('umbrella-trail-a-1')).toBeInTheDocument();
    await expectNoAxeViolations(container);
  });
});
