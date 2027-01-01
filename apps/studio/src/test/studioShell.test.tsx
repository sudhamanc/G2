/**
 * Task 2.8 — Studio shell wiring: the three order-operations routes, the
 * role-gated Orders/Fallout nav links, the live indicator and stale banner in
 * the root layout, and the App-level Studio LiveEventsProvider (design › UI ›
 * Routes and screens / Studio client wiring; threat-model S2, E1).
 */
import { useEffect } from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { LiveIndicator, StaleBanner } from '@galaxy/ui-kit';
import { AppProviders } from '@/App';
import { useApi } from '@/lib/api/clients';
import type { StudioEnv } from '@/lib/auth/config';
import { useLiveEvents } from '@/lib/events/LiveEventsProvider';
import {
  deadLetterFixture,
  falloutTaskFixture,
  jobFixture,
  orderStatusFixture,
  processFlowFixture,
  type FakeClientOptions,
} from './helpers';
import { fakeTransport, renderStudioRoute } from './studioRender';

afterEach(() => {
  vi.unstubAllGlobals();
});

const OPS_USER = { sub: 'ops-1', groups: ['orderOperations'], email: 'ops@galaxy.test' };
const ADMIN_USER = { sub: 'admin-1', groups: ['admin'], email: 'admin@galaxy.test' };
const LEGACY_OPS_USER = { sub: 'ops-2', groups: ['order-operations'], email: 'legacy-ops@galaxy.test' };
const CATALOG_USER = { sub: 'u-2', groups: ['catalogManager'], email: 'catalog@galaxy.test' };
const EVENT_OPERATOR_USER = { sub: 'ev-1', groups: ['eventOperator'], email: 'ev@galaxy.test' };
const INTEGRATION_USER = { sub: 'u-3', groups: ['integrationEngineer'], email: 'ie@galaxy.test' };

const PO1_PLAN = processFlowFixture({ id: 'plan-po-1', productOrderId: 'po-1' });
const PO2_PLAN = processFlowFixture({ id: 'plan-po-2', productOrderId: 'po-2' });
const JOBS = [
  jobFixture({ id: 'pi-1' }),
  jobFixture({ id: 'pi-2' }),
  jobFixture({ id: 'pi-3' }),
  jobFixture({ id: 'pi-4' }),
  jobFixture({ id: 'pi-5' }),
  jobFixture({ id: 'pi-6' }),
  jobFixture({ id: 'pi-7' }),
];
const FT2 = falloutTaskFixture({ id: 'ft-2' });
const FT4 = falloutTaskFixture({ id: 'ft-4' });

/** Orchestration fake serving the seeded order-operations projections. */
function operationsClient(): FakeClientOptions {
  return {
    GET: async (path, query, pathParams) => {
      if (path === '/processFlow') {
        if (query?.orderId === 'po-1') return { data: [PO1_PLAN] };
        if (query?.orderId === 'po-2') return { data: [PO2_PLAN] };
        return { data: [PO1_PLAN, PO2_PLAN] };
      }
      if (path === '/processFlow/{id}') {
        const id = String(pathParams?.id ?? '');
        return { data: id === 'plan-po-2' ? PO2_PLAN : PO1_PLAN };
      }
      if (path === '/orderStatus/{orderId}') {
        const orderId = String(pathParams?.orderId ?? 'po-1');
        return { data: orderStatusFixture({ productOrderId: orderId, planId: `plan-${orderId}` }) };
      }
      if (path === '/falloutTask') {
        return { data: query?.orderId ? [FT2] : [FT2, FT4] };
      }
      if (path === '/job') {
        const planId = query?.planId;
        return { data: JOBS.filter((job) => job.processFlowId === planId) };
      }
      return { data: [] };
    },
  };
}

function studioEnv(overrides: Partial<StudioEnv> = {}): StudioEnv {
  return {
    cognito: null,
    productCatalogApiBaseUrl: '',
    serviceCatalogApiBaseUrl: '',
    orchestrationApiBaseUrl: '',
    identityAccessApiBaseUrl: '',
    appsyncEventsUrl: null,
    ...overrides,
  };
}

/* -------------------------------------------------------------------------- */
/* Nav links                                                                  */
/* -------------------------------------------------------------------------- */

describe('studio__shell__nav_links', () => {
  it.each([
    ['orderOperations', OPS_USER],
    ['admin', ADMIN_USER],
    ['legacy order-operations', LEGACY_OPS_USER],
  ])('shows Orders and Fallout nav links for %s', async (_label, user) => {
    await renderStudioRoute('/operations/reference-data', { user, endpoint: null });

    const orders = await screen.findByRole('link', { name: 'Orders' });
    expect(orders).toHaveAttribute('href', '/operations/orders');
    const fallout = screen.getByRole('link', { name: 'Fallout' });
    expect(fallout).toHaveAttribute('href', '/operations/fallout');
    expect(screen.getByRole('link', { name: 'Umbrella orders' })).toHaveAttribute(
      'href',
      '/operations/umbrella-orders',
    );
    expect(screen.getByRole('link', { name: 'Reference data' })).toHaveAttribute(
      'href',
      '/operations/reference-data',
    );
  });

  it('hides the Orders and Fallout nav links for catalogManager', async () => {
    await renderStudioRoute('/operations/reference-data', { user: CATALOG_USER, endpoint: null });

    expect(screen.getByRole('link', { name: 'Reference data' })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Orders' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Fallout' })).not.toBeInTheDocument();
  });
});

/* -------------------------------------------------------------------------- */
/* Role gate on direct navigation                                             */
/* -------------------------------------------------------------------------- */

describe('studio__shell__operations_role_gate', () => {
  it.each(['/operations/orders', '/operations/orders/po-1', '/operations/fallout'])(
    'renders access-refused with zero client calls for %s without the role',
    async (path) => {
      const rendered = await renderStudioRoute(path, {
        user: CATALOG_USER,
        clients: operationsClient(),
        endpoint: null,
      });

      const refused = await screen.findByTestId('access-refused');
      expect(refused).toHaveAttribute('role', 'alert');
      const message = screen.getByTestId('access-refused-message');
      expect(message).toHaveTextContent(/orderOperations/);
      expect(message).toHaveTextContent(/admin/);
      expect(rendered.calls).toHaveLength(0);
      expect(screen.queryByTestId('order-operations-screen')).not.toBeInTheDocument();
      expect(screen.queryByTestId('order-detail-screen')).not.toBeInTheDocument();
      expect(screen.queryByTestId('fallout-queue-screen')).not.toBeInTheDocument();
      rendered.unmount();
    },
  );
});

/* -------------------------------------------------------------------------- */
/* The three new routes render their screens                                  */
/* -------------------------------------------------------------------------- */

describe('studio__shell__operations_routes', () => {
  it('renders OrdersScreen at /operations/orders', async () => {
    const rendered = await renderStudioRoute('/operations/orders', {
      clients: operationsClient(),
      endpoint: null,
    });

    expect(await screen.findByTestId('order-operations-screen')).toBeInTheDocument();
    expect(await screen.findByTestId('order-plan-row-plan-po-1')).toBeInTheDocument();
    rendered.unmount();
  });

  it('renders OrderDetailScreen at /operations/orders/$orderId', async () => {
    const rendered = await renderStudioRoute('/operations/orders/po-1', {
      clients: operationsClient(),
      endpoint: null,
    });

    expect(await screen.findByTestId('order-detail-screen')).toBeInTheDocument();
    expect(screen.getByTestId('order-detail-order-id')).toHaveTextContent('po-1');
    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    rendered.unmount();
  });

  it('renders FalloutQueueScreen at /operations/fallout', async () => {
    const rendered = await renderStudioRoute('/operations/fallout', {
      clients: operationsClient(),
      endpoint: null,
    });

    expect(await screen.findByTestId('fallout-queue-screen')).toBeInTheDocument();
    expect(await screen.findByTestId('fallout-row-ft-2')).toBeInTheDocument();
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Dead-letter nav link and route (task 1.4; design › UI › Routes and screens) */
/* -------------------------------------------------------------------------- */

/** Event-hub fake serving the dead-letter list (`dl-1`, `dl-2`) and detail. */
function deadLetterClient(): FakeClientOptions {
  const dl1 = deadLetterFixture({ id: 'dl-1' });
  const dl2 = deadLetterFixture({ id: 'dl-2' });
  return {
    GET: async (path, _query, pathParams) => {
      if (path === '/deadLetter') return { data: [dl1, dl2] };
      if (path === '/deadLetter/{id}') {
        const id = String(pathParams?.id ?? '');
        return { data: deadLetterFixture({ id }) };
      }
      return { data: [] };
    },
  };
}

describe('studio__shell__dead_letter_nav_link', () => {
  it.each([
    ['eventOperator', EVENT_OPERATOR_USER],
    ['admin', ADMIN_USER],
  ])('shows the Dead letter nav link for %s', async (_label, user) => {
    await renderStudioRoute('/operations/reference-data', { user, endpoint: null });

    const deadLetter = await screen.findByRole('link', { name: 'Dead letter' });
    expect(deadLetter).toHaveAttribute('href', '/operations/dead-letter');
  });

  it.each([
    ['orderOperations', OPS_USER],
    ['legacy order-operations', LEGACY_OPS_USER],
    ['catalogManager', CATALOG_USER],
    ['integrationEngineer', INTEGRATION_USER],
  ])('hides the Dead letter nav link for %s', async (_label, user) => {
    await renderStudioRoute('/operations/reference-data', { user, endpoint: null });

    expect(screen.getByRole('link', { name: 'Reference data' })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Dead letter' })).not.toBeInTheDocument();
  });

  it('keeps Orders, Umbrella orders and Fallout gated by ORDER_OPERATIONS_VIEW_ROLES', async () => {
    await renderStudioRoute('/operations/reference-data', {
      user: EVENT_OPERATOR_USER,
      endpoint: null,
    });

    const deadLetter = await screen.findByRole('link', { name: 'Dead letter' });
    expect(deadLetter).toHaveAttribute('href', '/operations/dead-letter');
    expect(screen.queryByRole('link', { name: 'Orders' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Umbrella orders' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Fallout' })).not.toBeInTheDocument();
  });
});

describe('studio__shell__dead_letter_route', () => {
  it('renders DeadLetterScreen at /operations/dead-letter for an eventOperator', async () => {
    const rendered = await renderStudioRoute('/operations/dead-letter', {
      user: EVENT_OPERATOR_USER,
      clients: deadLetterClient(),
      endpoint: null,
    });

    expect(await screen.findByTestId('dead-letter-screen')).toBeInTheDocument();
    expect(await screen.findByTestId('dead-letter-row-dl-1')).toBeInTheDocument();
    expect(screen.queryByTestId('access-refused')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('renders the AccessRefused gate refusal for an orderOperations user with zero reads', async () => {
    const rendered = await renderStudioRoute('/operations/dead-letter', {
      user: OPS_USER,
      clients: deadLetterClient(),
      endpoint: null,
    });

    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    const message = screen.getByTestId('access-refused-message');
    expect(message).toHaveTextContent(/eventOperator/);
    expect(message).toHaveTextContent(/admin/);
    expect(rendered.calls).toHaveLength(0);
    expect(screen.queryByTestId('dead-letter-screen')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('trims the optional messageId search parameter and passes it only as params.path.id', async () => {
    const rendered = await renderStudioRoute('/operations/dead-letter?messageId=%20dl-1%20', {
      user: EVENT_OPERATOR_USER,
      clients: deadLetterClient(),
      endpoint: null,
    });

    expect(await screen.findByTestId('dead-letter-detail')).toBeInTheDocument();
    await waitFor(() =>
      expect(
        rendered.calls.some(
          (call) => call.path === '/deadLetter/{id}' && call.pathParams?.id === 'dl-1',
        ),
      ).toBe(true),
    );
    const detailCall = rendered.calls.find((call) => call.path === '/deadLetter/{id}');
    expect(detailCall?.path).toBe('/deadLetter/{id}');
    expect(detailCall?.pathParams).toEqual({ id: 'dl-1' });
    // The matched route's search carries the trimmed id.
    const leafMatch = rendered.router.state.matches[rendered.router.state.matches.length - 1];
    expect(leafMatch.routeId).toBe('/operations/dead-letter');
    expect(leafMatch.search).toEqual({ messageId: 'dl-1' });
    rendered.unmount();
  });

  it('validateSearch trims messageId and returns it only when non-empty', async () => {
    const rendered = await renderStudioRoute('/operations/dead-letter', {
      user: EVENT_OPERATOR_USER,
      clients: deadLetterClient(),
      endpoint: null,
    });
    const route = rendered.router.routesById['/operations/dead-letter'];
    const validateSearch = route.options.validateSearch as (
      search: Record<string, unknown>,
    ) => Record<string, unknown>;
    expect(validateSearch({ messageId: '  dl-1  ' })).toEqual({ messageId: 'dl-1' });
    expect(validateSearch({ messageId: '   ' })).toEqual({});
    expect(validateSearch({})).toEqual({});
    expect(validateSearch({ messageId: 42 })).toEqual({});
    rendered.unmount();
  });

  it('drops a whitespace-only messageId search parameter (no detail read)', async () => {
    const rendered = await renderStudioRoute('/operations/dead-letter?messageId=%20%20', {
      user: EVENT_OPERATOR_USER,
      clients: deadLetterClient(),
      endpoint: null,
    });

    expect(await screen.findByTestId('dead-letter-screen')).toBeInTheDocument();
    expect(await screen.findByTestId('dead-letter-row-dl-1')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-detail')).not.toBeInTheDocument();
    expect(rendered.calls.some((call) => call.path === '/deadLetter/{id}')).toBe(false);
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Live indicator and stale banner in the shell                               */
/* -------------------------------------------------------------------------- */

describe('studio__shell__live_status', () => {
  it('shows the stale banner with data-reason not-configured from first load when endpoint is null', async () => {
    const pending = () => new Promise<{ data: unknown[] }>(() => undefined);
    const rendered = await renderStudioRoute('/operations/orders/po-1', {
      endpoint: null,
      clients: { GET: pending },
    });

    expect(screen.getByTestId('studio-shell')).toBeInTheDocument();
    const banner = screen.getByTestId('live-stale-banner');
    expect(banner).toHaveAttribute('data-reason', 'not-configured');
    expect(banner).toHaveAttribute('role', 'status');
    expect(banner).toHaveTextContent(
      'Live updates are not configured — data refreshes at most every 30 seconds.',
    );
    const indicator = screen.getByTestId('live-indicator');
    expect(indicator).toHaveAttribute('data-state', 'disconnected');
    expect(indicator).toHaveAttribute('aria-live', 'polite');
    expect(indicator).toHaveTextContent('Offline — polling every 30 s');
    // The route's own loading state renders alongside the shell banner.
    expect(screen.getByTestId('order-loading')).toBeInTheDocument();
    rendered.unmount();
  });

  it('shows the live indicator and hides the banner while the session is connected', async () => {
    const transport = fakeTransport();
    const rendered = await renderStudioRoute('/operations/reference-data', {
      transport,
      endpoint: 'wss://events.test',
      clients: { GET: async () => ({ data: [] }) },
    });

    await waitFor(() =>
      expect(screen.getByTestId('live-indicator')).toHaveAttribute('data-state', 'connected'),
    );
    expect(screen.getByTestId('live-indicator')).toHaveTextContent('Live');
    expect(screen.queryByTestId('live-stale-banner')).not.toBeInTheDocument();
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* App-level provider wiring                                                  */
/* -------------------------------------------------------------------------- */

function LiveProbe() {
  const { connectionState } = useLiveEvents();
  return (
    <div data-testid="live-probe" data-state={connectionState}>
      <LiveIndicator />
      <StaleBanner />
    </div>
  );
}

function OrchestrationProbe() {
  const api = useApi();
  useEffect(() => {
    void api.orchestration.GET('/processFlow', { params: { query: { limit: 100 } } });
  }, [api]);
  return <div data-testid="orchestration-probe" />;
}

function IdentityAccessProbe() {
  const api = useApi();
  const hasClient = Boolean(api.identityAccess);
  useEffect(() => {
    if (hasClient) void api.identityAccess.GET('/userGroupAuthority');
  }, [api, hasClient]);
  return <div data-testid="identity-access-probe" data-has-client={String(hasClient)} />;
}

describe('studio__shell__app_provider_wiring', () => {
  it('mounts the Studio LiveEventsProvider above its children and shows the stale banner when no endpoint is configured', () => {
    render(
      <AppProviders env={studioEnv()}>
        <LiveProbe />
      </AppProviders>,
    );

    expect(screen.getByTestId('live-probe')).toBeInTheDocument();
    expect(screen.getByTestId('live-stale-banner')).toHaveAttribute('data-reason', 'not-configured');
    expect(screen.getByTestId('live-indicator')).toHaveAttribute('data-state', 'disconnected');
  });

  it('passes orchestrationApiBaseUrl to the generated orchestration client', async () => {
    const seen: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const request = new Request(input, init);
        seen.push(request.url);
        return new Response(JSON.stringify([]), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }),
    );

    render(
      <AppProviders
        env={studioEnv({ orchestrationApiBaseUrl: 'https://orchestration.example.test' })}
      >
        <OrchestrationProbe />
      </AppProviders>,
    );

    expect(screen.getByTestId('orchestration-probe')).toBeInTheDocument();
    await waitFor(() => expect(seen.length).toBeGreaterThan(0));
    expect(seen[0]).toBe(
      'https://orchestration.example.test/tmf-api/processFlowManagement/v4/processFlow?limit=100',
    );
  });

  it('passes identityAccessApiBaseUrl to the generated identity-access client', async () => {
    const seen: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const request = new Request(input, init);
        seen.push(request.url);
        return new Response(JSON.stringify({ platformAdmin: false, groupAdmin: false }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }),
    );

    render(
      <AppProviders
        env={studioEnv({ identityAccessApiBaseUrl: 'https://identity.example.test' })}
      >
        <IdentityAccessProbe />
      </AppProviders>,
    );

    expect(screen.getByTestId('identity-access-probe')).toHaveAttribute('data-has-client', 'true');
    await waitFor(() => expect(seen.length).toBeGreaterThan(0));
    expect(seen[0]).toBe(
      'https://identity.example.test/tmf-api/identityAccessManagement/v1/userGroupAuthority',
    );
  });
});
