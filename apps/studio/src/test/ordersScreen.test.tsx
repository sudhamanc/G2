/**
 * Task 2.5 — OrdersScreen (/operations/orders): the plan-projection list and
 * the screen states (design › UI › OrdersScreen / States and data-testid
 * conventions / Error model; threat-model T1, S2, E1, I4, ADV-1).
 */
import { useEffect } from 'react';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
  useRouterState,
} from '@tanstack/react-router';
import axe from 'axe-core';
import { describe, expect, it, vi } from 'vitest';
import { useApi } from '@/lib/api/clients';
import { OrdersScreen } from '@/features/order-operations/OrdersScreen';
import type { OrderPlan } from '@/features/order-operations/queries';
import {
  orderStatusFixture,
  processFlowFixture,
  type FakeClientOptions,
} from './helpers';
import { fakeTransport, renderStudioProviders, type StudioRenderOptions } from './studioRender';

const ORDERS_PATH = '/operations/orders';
const ORDER_DETAIL_PATH = '/operations/orders/$orderId';

/**
 * Stand-in for the order-detail route (registered in task 2.8): renders the
 * route param and forwards it through the generated client's `params.path` /
 * `params.query` so the test pins the identifier boundary.
 */
function OrderDetailStub() {
  const pathname = useRouterState({ select: (state) => state.location.pathname });
  const orderId = decodeURIComponent(pathname.split('/').pop() ?? '');
  const api = useApi();
  useEffect(() => {
    void api.orchestration.GET('/orderStatus/{orderId}', { params: { path: { orderId } } });
    void api.orchestration.GET('/processFlow', { params: { query: { orderId, limit: 10 } } });
  }, [api, orderId]);
  return (
    <div data-testid="order-detail-stub" data-order-id={orderId}>
      {orderId}
    </div>
  );
}

function createOrdersRouter(initialPath: string) {
  const root = createRootRoute({ component: Outlet });
  const ordersRoute = createRoute({
    getParentRoute: () => root,
    path: ORDERS_PATH,
    component: OrdersScreen,
  });
  const detailRoute = createRoute({
    getParentRoute: () => root,
    path: ORDER_DETAIL_PATH,
    component: OrderDetailStub,
  });
  return createRouter({
    routeTree: root.addChildren([ordersRoute, detailRoute]),
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  });
}

interface RenderOrdersOptions extends StudioRenderOptions {
  initialPath?: string;
}

async function renderOrdersScreen(opts: RenderOrdersOptions = {}) {
  const router = createOrdersRouter(opts.initialPath ?? ORDERS_PATH);
  const rendered = renderStudioProviders(<RouterProvider router={router} />, opts);
  await vi.waitFor(() => {
    if (router.state.isLoading) throw new Error('router still loading');
  });
  return { ...rendered, router };
}

/** A TMF-shaped error result; the fake client throws it as an `ApiError`. */
function tmfError(status: number, reason: string, correlationId: string) {
  return {
    error: {
      status,
      code: reason,
      reason,
      message: `${reason} from orchestration`,
      correlationId,
    },
  };
}

/** A generated-client GET response shape with a raw `X-Total-Count` header. */
function responseWithTotal<T>(data: T[], total: number | null) {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  if (total !== null) headers.set('X-Total-Count', String(total));
  return { data, response: new Response(null, { status: 200, headers }) };
}

const PO1_PLAN = processFlowFixture({ id: 'plan-po-1', productOrderId: 'po-1' });
const PO2_PLAN = processFlowFixture({ id: 'plan-po-2', productOrderId: 'po-2' });

/** GET handler returning the given plans for listProcessFlow and empty data elsewhere. */
function plansClient(plans: OrderPlan[], total: number | null = plans.length): FakeClientOptions {
  return {
    GET: async (path) => {
      if (path === '/processFlow') return responseWithTotal(plans, total);
      if (path === '/orderStatus/{orderId}') return { data: orderStatusFixture() };
      return { data: [] };
    },
  };
}

async function expectNoViolations(container: HTMLElement) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
}

/* -------------------------------------------------------------------------- */
/* Plan-projection list and open link                                         */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_plan_graph__select_order_from_list', () => {
  it('shows po-1 and po-2 with plan state and jeopardy labels and icons', async () => {
    const rendered = await renderOrdersScreen({ clients: plansClient([PO1_PLAN, PO2_PLAN], 2) });

    expect(await screen.findByTestId('order-operations-screen')).toBeInTheDocument();
    expect(screen.getByTestId('order-plans-list')).toBeInTheDocument();
    expect(screen.getByTestId('order-plan-row-plan-po-1')).toBeInTheDocument();
    expect(screen.getByTestId('order-plan-row-plan-po-2')).toBeInTheDocument();
    expect(screen.getByTestId('order-plan-order-plan-po-1')).toHaveTextContent('po-1');
    expect(screen.getByTestId('order-plan-order-plan-po-2')).toHaveTextContent('po-2');

    const state1 = screen.getByTestId('order-plan-state-plan-po-1');
    expect(state1).toHaveTextContent('active');
    const badge1 = within(state1).getByTestId('status-badge');
    expect(badge1).toHaveAttribute('data-tone', 'success');
    expect(badge1.querySelector('svg')).not.toBeNull();

    const state2 = screen.getByTestId('order-plan-state-plan-po-2');
    expect(state2).toHaveTextContent('active');
    expect(within(state2).getByTestId('status-badge')).toHaveAttribute('data-tone', 'success');

    const jeopardy2 = screen.getByTestId('order-plan-jeopardy-plan-po-2');
    expect(jeopardy2).toHaveTextContent('In jeopardy');
    const jeopardyBadge = within(jeopardy2).getByTestId('status-badge');
    expect(jeopardyBadge).toHaveAttribute('data-tone', 'jeopardy');
    expect(jeopardyBadge.querySelector('svg')).not.toBeNull();
    expect(screen.getByTestId('order-plan-jeopardy-plan-po-1')).toHaveTextContent('—');

    expect(screen.getByTestId('order-plan-generation-plan-po-1')).toHaveTextContent('2');
    expect(screen.getByTestId('order-plan-generation-plan-po-2')).toHaveTextContent('2');

    rendered.unmount();
  });

  it('open link navigates to the order route', async () => {
    const rendered = await renderOrdersScreen({ clients: plansClient([PO1_PLAN, PO2_PLAN], 2) });

    const link = await screen.findByTestId('order-plan-open-po-1');
    expect(link).toHaveAttribute('href', '/operations/orders/po-1');
    expect(link).toHaveAttribute('aria-label', 'Open order po-1');

    await userEvent.click(link);

    const stub = await screen.findByTestId('order-detail-stub');
    expect(stub).toHaveAttribute('data-order-id', 'po-1');
    expect(rendered.router.state.location.pathname).toBe('/operations/orders/po-1');
  });
});

/* -------------------------------------------------------------------------- */
/* Open by order identifier                                                   */
/* -------------------------------------------------------------------------- */

describe('studio__orders_screen__open_by_identifier', () => {
  it.each([
    '',
    '   ',
    '/',
    '?',
    '#',
    '.',
    '..',
    '.po-1',
    'po-1.',
    'po-1?x=1',
    'po-1#frag',
    'po/1',
    'po 1',
    'a'.repeat(129),
  ])('rejects %j with the inline alert and zero new client calls', async (value) => {
    const rendered = await renderOrdersScreen({ clients: plansClient([PO1_PLAN], 1) });
    await screen.findByTestId('order-plan-row-plan-po-1');
    const baselineCalls = rendered.calls.length;

    const user = userEvent.setup();
    const input = screen.getByTestId('order-open-input');
    if (value.length > 0) await user.type(input, value);
    await user.click(screen.getByTestId('order-open-submit'));

    const error = await screen.findByTestId('order-open-error');
    expect(error).toHaveAttribute('role', 'alert');
    expect(error).toHaveTextContent(/\S/);
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(rendered.router.state.location.pathname).toBe('/operations/orders');
    expect(screen.queryByTestId('order-detail-stub')).not.toBeInTheDocument();
    expect(rendered.calls.length).toBe(baselineCalls);
  });

  it.each(['po-1', '123e4567-e89b-12d3-a456-426614174000'])(
    'trims and opens %s, passing the identifier through router and client params',
    async (id) => {
      const rendered = await renderOrdersScreen({ clients: plansClient([PO1_PLAN], 1) });
      await screen.findByTestId('order-plan-row-plan-po-1');

      const user = userEvent.setup();
      const input = screen.getByTestId('order-open-input');
      expect(screen.getByTestId('order-open-form')).toBeInTheDocument();
      await user.type(input, `  ${id}  `);
      expect(screen.queryByTestId('order-open-error')).not.toBeInTheDocument();
      await user.click(screen.getByTestId('order-open-submit'));

      const stub = await screen.findByTestId('order-detail-stub');
      expect(stub).toHaveAttribute('data-order-id', id);
      expect(screen.queryByTestId('order-open-error')).not.toBeInTheDocument();
      expect(rendered.router.state.location.pathname).toBe(`/operations/orders/${id}`);

      await waitFor(() => {
        expect(
          rendered.calls.some(
            (call) => call.path === '/orderStatus/{orderId}' && call.pathParams?.orderId === id,
          ),
        ).toBe(true);
      });
      const statusCall = rendered.calls.find((call) => call.path === '/orderStatus/{orderId}');
      expect(statusCall?.pathParams).toEqual({ orderId: id });
      const lookupCall = rendered.calls.find(
        (call) => call.path === '/processFlow' && call.query?.orderId === id,
      );
      expect(lookupCall?.query).toEqual({ orderId: id, limit: 10 });
    },
  );

  it('is keyboard operable: Tab reaches the submit button and Enter applies validation or opens', async () => {
    const rendered = await renderOrdersScreen({ clients: plansClient([PO1_PLAN], 1) });
    await screen.findByTestId('order-plan-row-plan-po-1');
    const user = userEvent.setup();
    const input = screen.getByTestId('order-open-input');

    await user.click(input);
    await user.tab();
    expect(screen.getByTestId('order-open-submit')).toHaveFocus();
    await user.click(input);

    await user.type(input, 'po 1{Enter}');
    expect(await screen.findByTestId('order-open-error')).toHaveAttribute('role', 'alert');
    expect(rendered.router.state.location.pathname).toBe('/operations/orders');

    await user.clear(input);
    expect(screen.queryByTestId('order-open-error')).not.toBeInTheDocument();
    await user.type(input, 'po-1{Enter}');
    expect(await screen.findByTestId('order-detail-stub')).toHaveAttribute('data-order-id', 'po-1');
  });
});

/* -------------------------------------------------------------------------- */
/* Role gate                                                                  */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_gate__role_refused_no_reads', () => {
  it('shows access-refused and issues zero reads for a role outside ORDER_OPERATIONS_VIEW_ROLES', async () => {
    const rendered = await renderOrdersScreen({
      user: { sub: 'u-2', groups: ['catalogManager'] },
      clients: plansClient([PO1_PLAN], 1),
    });

    expect(screen.getByTestId('access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-message')).toHaveTextContent(/orderOperations/);
    expect(screen.getByTestId('access-refused-message')).toHaveTextContent(/admin/);
    expect(rendered.calls).toHaveLength(0);
    expect(screen.queryByTestId('order-plans-list')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-plan-row-plan-po-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-open-form')).not.toBeInTheDocument();
  });

  it.each(['integrationEngineer', 'customerProjectManager'])('refuses %s with zero reads', async (group) => {
    const rendered = await renderOrdersScreen({
      user: { sub: 'u-2', groups: [group] },
      clients: plansClient([PO1_PLAN], 1),
    });
    expect(screen.getByTestId('access-refused')).toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);
  });

  it.each(['admin', 'order-operations'])('renders the list for %s', async (group) => {
    const rendered = await renderOrdersScreen({
      user: { sub: 'ops-1', groups: [group] },
      clients: plansClient([PO1_PLAN], 1),
    });
    expect(await screen.findByTestId('order-plan-row-plan-po-1')).toBeInTheDocument();
    expect(rendered.calls.length).toBeGreaterThan(0);
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Loading, empty, error and refusal states                                   */
/* -------------------------------------------------------------------------- */

describe('studio__orders_screen__states', () => {
  it('shows table-loading while the plan projection is pending', async () => {
    let resolvePlans: (value: { data: OrderPlan[] }) => void = () => {};
    const pending = new Promise<{ data: OrderPlan[] }>((resolve) => {
      resolvePlans = resolve;
    });
    const rendered = await renderOrdersScreen({ clients: { GET: async () => pending } });

    expect(screen.getByTestId('table-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('order-plan-row-plan-po-1')).not.toBeInTheDocument();

    resolvePlans({ data: [PO1_PLAN] });
    expect(await screen.findByTestId('order-plan-row-plan-po-1')).toBeInTheDocument();
    expect(screen.queryByTestId('table-loading')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('shows order-plans-empty naming the next action on an empty collection', async () => {
    const rendered = await renderOrdersScreen({ clients: plansClient([], 0) });

    const empty = await screen.findByTestId('order-plans-empty');
    expect(empty).toHaveTextContent(/open an order/i);
    expect(screen.queryByTestId('order-plan-row-plan-po-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('shows error-state with the correlation id and Retry re-reads the projection', async () => {
    let listAttempts = 0;
    const rendered = await renderOrdersScreen({
      clients: {
        GET: async (path) => {
          if (path !== '/processFlow') return { data: [] };
          listAttempts += 1;
          if (listAttempts === 1) return tmfError(503, 'ServiceUnavailable', 'corr-9');
          return responseWithTotal([PO1_PLAN], 1);
        },
      },
    });

    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-9');
    expect(screen.getByTestId('error-retry')).toBeInTheDocument();
    expect(screen.queryByTestId('order-plan-row-plan-po-1')).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId('error-retry'));

    expect(await screen.findByTestId('order-plan-row-plan-po-1')).toBeInTheDocument();
    expect(listAttempts).toBe(2);
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('renders a generic API-unreachable error without a correlation id', async () => {
    const rendered = await renderOrdersScreen({
      clients: {
        GET: async () => {
          throw new TypeError('Failed to fetch');
        },
      },
    });

    const errorState = await screen.findByTestId('error-state');
    expect(errorState).toHaveTextContent('Could not reach the API.');
    expect(screen.queryByTestId('error-correlation-id')).not.toBeInTheDocument();
    expect(screen.getByTestId('error-retry')).toBeInTheDocument();
    rendered.unmount();
  });

  it('renders access-refused with reason and correlation id and no rows on 403', async () => {
    const rendered = await renderOrdersScreen({
      clients: { GET: async () => tmfError(403, 'Forbidden', 'corr-3') },
    });

    expect(await screen.findByTestId('access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-3');
    expect(screen.queryByTestId('order-plan-row-plan-po-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-plans-list')).not.toBeInTheDocument();
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('shows the first-100 footer note only when X-Total-Count exceeds the returned rows', async () => {
    const capped = await renderOrdersScreen({ clients: plansClient([PO1_PLAN, PO2_PLAN], 150) });
    await screen.findByTestId('order-plan-row-plan-po-1');
    expect(screen.getByText(/Showing the first 100/)).toBeInTheDocument();
    expect(screen.getByText(/150/)).toBeInTheDocument();
    capped.unmount();

    const complete = await renderOrdersScreen({ clients: plansClient([PO1_PLAN, PO2_PLAN], 2) });
    await screen.findByTestId('order-plan-row-plan-po-1');
    expect(screen.queryByText(/Showing the first 100/)).not.toBeInTheDocument();
    complete.unmount();
  });

  it('registers zero live subscriptions on the orders screen', async () => {
    const transport = fakeTransport();
    const rendered = await renderOrdersScreen({
      transport,
      endpoint: 'wss://events.test',
      clients: plansClient([PO1_PLAN], 1),
    });

    await screen.findByTestId('order-plan-row-plan-po-1');
    expect(rendered.transport.state.subscriptions).toHaveLength(0);
    expect(rendered.transport.hasSubscription('/orders/po-1')).toBe(false);
    expect(rendered.transport.hasSubscription('/ops/fallout')).toBe(false);
    rendered.unmount();
  });

  it('is axe-clean', async () => {
    const rendered = await renderOrdersScreen({
      endpoint: null,
      clients: plansClient([PO1_PLAN, PO2_PLAN], 2),
    });
    await screen.findByTestId('order-plan-row-plan-po-2');
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });
});
