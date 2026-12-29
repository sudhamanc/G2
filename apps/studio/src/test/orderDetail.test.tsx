/**
 * Task 2.6 — OrderDetailScreen (/operations/orders/$orderId): plan graph,
 * order-status panel, order-scoped fallout panel, order live subscription and
 * screen states (design › UI › OrderDetailScreen / Minimal plan-graph / States
 * and data-testid conventions / Error model; LLD-D4; threat-model S2, T1, I4, D1).
 *
 * Verifies:
 * - po-1 renders generation 2, plan state active, order jeopardy, counts 3
 *   total / 1 completed / 0 failed, pi-1 completed, pi-2 waiting with the PONR
 *   marker and jeopardy, pi-3 pending depending on pi-2, and the order-scoped
 *   fallout panel fed by the orderId and the plan's job[];
 * - the screen performs only projection reads (processFlow, orderStatus,
 *   falloutTask; no execution-history path) and displays the projection values
 *   verbatim, never fabricating missing fields;
 * - a caller outside ORDER_OPERATIONS_VIEW_ROLES sees access-refused with zero
 *   reads and no subscription;
 * - 403 Forbidden/corr-3 renders access-refused with reason and correlation id
 *   and no order, plan or fallout data (a 403 on any query wins);
 * - 503/corr-9 renders error-state with the correlation id and Retry re-reads
 *   every failed projection;
 * - an order with no plan (empty lookup + null status, or a resolved plan that
 *   is null) renders order-not-found naming the order and no graph;
 * - order-status-unavailable renders when the graph exists and order status is
 *   null;
 * - the plan selector appears only when the order has more than one plan and
 *   defaults to the order-status planId else the first plan;
 * - subscribeOrder registers /orders/po-1 while open and none for an invalid
 *   channel segment;
 * - loading states order-loading and plan-graph-loading;
 * - axe (WCAG 2.2 AA tags) is clean.
 */
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from '@tanstack/react-router';
import axe from 'axe-core';
import { describe, expect, it, vi } from 'vitest';
import { OrderDetailScreen } from '@/features/order-operations/OrderDetailScreen';
import {
  falloutTaskFixture,
  jobFixture,
  orderStatusFixture,
  processFlowFixture,
  type FakeClientOptions,
} from './helpers';
import {
  fakeTransport,
  renderStudioProviders,
  type StudioRenderOptions,
} from './studioRender';

const PO1_ID = 'po-1';
const DETAIL_PATH = '/operations/orders/$orderId';
const ORDERS_PATH = '/operations/orders';

type GetHandler = NonNullable<FakeClientOptions['GET']>;

const PLAN_PO1 = processFlowFixture({ id: 'plan-po-1', productOrderId: PO1_ID });
const PLAN_PO1_ALT = processFlowFixture({
  id: 'plan-po-1-alt',
  productOrderId: PO1_ID,
  generation: 4,
  processFlowSpecification: 'DIA',
  job: [
    jobFixture({
      id: 'pi-8',
      processFlowId: 'plan-po-1-alt',
      state: 'running',
      stepId: 'install-circuit',
      stepName: 'Install circuit',
      attempt: 1,
    }),
  ],
});
const STATUS_PO1 = orderStatusFixture();
const FT2 = falloutTaskFixture({ id: 'ft-2' });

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

/** The seeded po-1 projections: one plan, its order status, plan and open task. */
function seedGet(): GetHandler {
  return async (path, _query, pathParams) => {
    if (path === '/processFlow') return responseWithTotal([PLAN_PO1], 1);
    if (path === '/processFlow/{id}') {
      if (pathParams?.id === PLAN_PO1.id) return { data: PLAN_PO1 };
      if (pathParams?.id === PLAN_PO1_ALT.id) return { data: PLAN_PO1_ALT };
      return tmfError(404, 'NotFound', 'corr-404');
    }
    if (path === '/orderStatus/{orderId}') return { data: STATUS_PO1 };
    if (path === '/falloutTask') return { data: [FT2] };
    return { data: [] };
  };
}

/** An empty order (no plan, 404 status): renders order-not-found. */
function emptyOrderGet(): GetHandler {
  return async (path) => {
    if (path === '/processFlow') return responseWithTotal([], 0);
    if (path === '/orderStatus/{orderId}') return tmfError(404, 'NotFound', 'corr-404');
    if (path === '/falloutTask') return { data: [] };
    return { data: [] };
  };
}

function createOrdersRouter(initialPath: string) {
  const root = createRootRoute({ component: Outlet });
  const ordersRoute = createRoute({
    getParentRoute: () => root,
    path: ORDERS_PATH,
    component: () => <div data-testid="orders-list-stub">Orders</div>,
  });
  const detailRoute = createRoute({
    getParentRoute: () => root,
    path: DETAIL_PATH,
    component: OrderDetailScreen,
  });
  return createRouter({
    routeTree: root.addChildren([ordersRoute, detailRoute]),
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  });
}

interface RenderDetailOptions extends StudioRenderOptions {
  path?: string;
}

async function renderOrderDetailScreen(opts: RenderDetailOptions = {}) {
  const { path, ...studioOpts } = opts;
  const router = createOrdersRouter(path ?? `/operations/orders/${PO1_ID}`);
  const rendered = renderStudioProviders(<RouterProvider router={router} />, studioOpts);
  await vi.waitFor(() => {
    if (router.state.isLoading) throw new Error('router still loading');
  });
  return { ...rendered, router };
}

async function expectNoViolations(container: HTMLElement) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
}

/* -------------------------------------------------------------------------- */
/* Plan graph, status panel and order-scoped fallout panel                    */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_plan_graph__shows_items_dependencies_ponr_generation', () => {
  it('renders po-1 generation 2, plan state active, order jeopardy, counts 3/1/0, item states, PONR and dependency', async () => {
    const rendered = await renderOrderDetailScreen({ clients: { GET: seedGet() } });

    expect(await screen.findByTestId('order-detail-screen')).toBeInTheDocument();
    expect(screen.getByTestId('order-detail-order-id')).toHaveTextContent('po-1');
    expect(screen.getByTestId('order-detail-back')).toHaveAttribute('href', '/operations/orders');

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.queryByTestId('order-plan-selector')).not.toBeInTheDocument();
    expect(screen.getByTestId('plan-generation')).toHaveTextContent('2');

    const planState = screen.getByTestId('plan-state');
    expect(planState).toHaveTextContent('active');
    expect(planState).toHaveAttribute('data-tone', 'success');
    expect(planState.querySelector('svg')).not.toBeNull();
    // The seeded po-1 plan projection carries jeopardy: false; the order-status
    // projection raises jeopardy, which the status panel shows below.
    expect(screen.queryByTestId('plan-jeopardy')).not.toBeInTheDocument();
    expect(screen.getByTestId('plan-specification')).toHaveTextContent('OTT Security');

    expect(screen.getByTestId('order-status-panel')).toBeInTheDocument();
    const orderState = screen.getByTestId('order-status-state');
    expect(orderState).toHaveTextContent('active');
    expect(orderState).toHaveAttribute('data-tone', 'success');
    expect(orderState.querySelector('svg')).not.toBeNull();
    const orderJeopardy = screen.getByTestId('order-status-jeopardy');
    expect(orderJeopardy).toHaveTextContent('In jeopardy');
    expect(orderJeopardy).toHaveAttribute('data-tone', 'jeopardy');
    expect(orderJeopardy.querySelector('svg')).not.toBeNull();
    expect(screen.getByTestId('order-status-total')).toHaveTextContent('3');
    expect(screen.getByTestId('order-status-completed')).toHaveTextContent('1');
    expect(screen.getByTestId('order-status-failed')).toHaveTextContent('0');
    expect(screen.getByTestId('order-status-running')).toHaveTextContent('0');
    expect(screen.getByTestId('order-status-pending')).toHaveTextContent('2');

    const pi1State = screen.getByTestId('plan-item-state-pi-1');
    expect(pi1State).toHaveTextContent('completed');
    expect(pi1State).toHaveAttribute('data-tone', 'success');
    expect(screen.getByTestId('plan-item-step-pi-1')).toHaveTextContent('Validate order');

    const pi2 = screen.getByTestId('plan-item-pi-2');
    expect(within(pi2).getByTestId('plan-item-step-pi-2')).toHaveTextContent('Activate security');
    const pi2State = screen.getByTestId('plan-item-state-pi-2');
    expect(pi2State).toHaveTextContent('waiting');
    expect(pi2State).toHaveAttribute('data-tone', 'pending');
    const ponr = screen.getByTestId('plan-item-ponr-pi-2');
    expect(ponr).toHaveTextContent('PONR');
    expect(ponr).toHaveAttribute('aria-label', 'Point of no return');
    const pi2Jeopardy = screen.getByTestId('plan-item-jeopardy-pi-2');
    expect(pi2Jeopardy).toHaveTextContent('In jeopardy');
    expect(pi2Jeopardy).toHaveAttribute('data-tone', 'jeopardy');

    const pi3State = screen.getByTestId('plan-item-state-pi-3');
    expect(pi3State).toHaveTextContent('pending');
    expect(pi3State).toHaveAttribute('data-tone', 'pending');
    expect(screen.getByTestId('plan-item-depends-pi-3')).toHaveTextContent('Activate security');

    const panel = screen.getByTestId('order-fallout-panel');
    expect(within(panel).getByTestId('fallout-row-ft-2')).toBeInTheDocument();
    expect(within(panel).getByTestId('fallout-order-ft-2')).toHaveTextContent('po-1');
    expect(within(panel).getByTestId('fallout-item-ft-2')).toHaveTextContent('pi-2');
    expect(within(panel).getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security');
    expect(within(panel).getByTestId('fallout-reason-ft-2')).toHaveTextContent('adapter-timeout');
    expect(within(panel).getByTestId('fallout-attempts-ft-2')).toHaveTextContent('3');
    expect(within(panel).getByTestId('fallout-action-compensate-ft-2')).toBeInTheDocument();
    rendered.unmount();
  });

  it('renders the plan-jeopardy badge when the plan projection raises jeopardy', async () => {
    const plan = processFlowFixture({ id: 'plan-po-1', productOrderId: PO1_ID, jeopardy: true });
    const base = seedGet();
    const rendered = await renderOrderDetailScreen({
      clients: {
        GET: async (path, query, pathParams) => {
          if (path === '/processFlow') return responseWithTotal([plan], 1);
          if (path === '/processFlow/{id}') return { data: plan };
          return base(path, query, pathParams);
        },
      },
    });

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    const planJeopardy = screen.getByTestId('plan-jeopardy');
    expect(planJeopardy).toHaveTextContent('In jeopardy');
    expect(planJeopardy).toHaveAttribute('data-tone', 'jeopardy');
    expect(planJeopardy.querySelector('svg')).not.toBeNull();
    rendered.unmount();
  });

  it('renders projection values verbatim without fabricating missing optional fields', async () => {
    const plan = processFlowFixture({
      id: 'plan-po-1',
      productOrderId: PO1_ID,
      generation: 5,
      state: 'partial',
      jeopardy: false,
      processFlowSpecification: 'SD-WAN',
      job: [
        jobFixture({ id: 'pi-1', processFlowId: 'plan-po-1', state: 'completed' }),
        jobFixture({ id: 'pi-2', processFlowId: 'plan-po-1', state: 'fallout', jeopardy: false }),
        jobFixture({ id: 'pi-3', processFlowId: 'plan-po-1', state: 'running', dependsOn: ['pi-2'] }),
      ],
    });
    const status = orderStatusFixture({
      state: 'hold',
      jeopardy: false,
      itemsTotal: 7,
      itemsCompleted: 2,
      itemsRunning: 1,
      itemsPending: 3,
      itemsFailed: 1,
    });
    const get: GetHandler = async (path, _query, pathParams) => {
      if (path === '/processFlow') return responseWithTotal([plan], 1);
      if (path === '/processFlow/{id}') {
        if (pathParams?.id === plan.id) return { data: plan };
        return tmfError(404, 'NotFound', 'corr-404');
      }
      if (path === '/orderStatus/{orderId}') return { data: status };
      if (path === '/falloutTask') return { data: [FT2] };
      return { data: [] };
    };
    const rendered = await renderOrderDetailScreen({ clients: { GET: get } });

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.getByTestId('plan-generation')).toHaveTextContent('5');
    const planState = screen.getByTestId('plan-state');
    expect(planState).toHaveTextContent('partial');
    expect(planState).toHaveAttribute('data-tone', 'danger');
    expect(screen.queryByTestId('plan-jeopardy')).not.toBeInTheDocument();
    expect(screen.getByTestId('plan-specification')).toHaveTextContent('SD-WAN');

    const orderState = screen.getByTestId('order-status-state');
    expect(orderState).toHaveTextContent('hold');
    expect(orderState).toHaveAttribute('data-tone', 'pending');
    expect(screen.getByTestId('order-status-jeopardy')).toHaveTextContent('—');
    expect(screen.getByTestId('order-status-total')).toHaveTextContent('7');
    expect(screen.getByTestId('order-status-completed')).toHaveTextContent('2');
    expect(screen.getByTestId('order-status-failed')).toHaveTextContent('1');
    expect(screen.getByTestId('order-status-running')).toHaveTextContent('1');
    expect(screen.getByTestId('order-status-pending')).toHaveTextContent('3');

    expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('fallout');
    expect(screen.getByTestId('plan-item-state-pi-2')).toHaveAttribute('data-tone', 'danger');
    expect(screen.queryByTestId('plan-item-jeopardy-pi-2')).not.toBeInTheDocument();
    expect(screen.getByTestId('plan-item-state-pi-3')).toHaveTextContent('running');
    expect(screen.getByTestId('plan-item-state-pi-3')).toHaveAttribute('data-tone', 'info');
    rendered.unmount();
  });

  it('renders an em dash for missing order-status count fields', async () => {
    const status = orderStatusFixture({
      itemsTotal: undefined,
      itemsCompleted: undefined,
      itemsRunning: undefined,
      itemsPending: undefined,
      itemsFailed: undefined,
      jeopardy: undefined,
    });
    const base = seedGet();
    const rendered = await renderOrderDetailScreen({
      clients: {
        GET: async (path, query, pathParams) => {
          if (path === '/orderStatus/{orderId}') return { data: status };
          return base(path, query, pathParams);
        },
      },
    });

    expect(await screen.findByTestId('order-status-panel')).toBeInTheDocument();
    for (const testId of [
      'order-status-total',
      'order-status-completed',
      'order-status-failed',
      'order-status-running',
      'order-status-pending',
    ]) {
      expect(screen.getByTestId(testId)).toHaveTextContent('—');
    }
    expect(screen.getByTestId('order-status-jeopardy')).toHaveTextContent('—');
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Projection-only reads and displayed states equal responses                 */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_plan_graph__reads_projections_only', () => {
  it('requests only projection operations and displays the projection states', async () => {
    const rendered = await renderOrderDetailScreen({ clients: { GET: seedGet() } });
    await screen.findByTestId('plan-graph');
    await screen.findByTestId('fallout-row-ft-2');

    expect(rendered.calls.filter((call) => call.method !== 'GET')).toHaveLength(0);
    const gets = rendered.calls.filter((call) => call.method === 'GET');
    const allowedPaths = ['/processFlow', '/processFlow/{id}', '/orderStatus/{orderId}', '/falloutTask'];
    for (const call of gets) {
      expect(allowedPaths).toContain(call.path);
      expect(call.path.toLowerCase()).not.toContain('execution');
    }

    const lookup = gets.find((call) => call.path === '/processFlow');
    expect(lookup?.query).toEqual({ orderId: 'po-1', limit: 10 });
    const status = gets.find((call) => call.path === '/orderStatus/{orderId}');
    expect(status?.pathParams).toEqual({ orderId: 'po-1' });
    const plan = gets.find((call) => call.path === '/processFlow/{id}');
    expect(plan?.pathParams).toEqual({ id: 'plan-po-1' });
    const fallout = gets.find((call) => call.path === '/falloutTask');
    expect(fallout?.query).toEqual({ state: 'open', limit: 100, orderId: 'po-1' });

    expect(screen.getByTestId('plan-generation')).toHaveTextContent(String(PLAN_PO1.generation));
    expect(screen.getByTestId('plan-state')).toHaveTextContent(String(PLAN_PO1.state));
    expect(screen.getByTestId('order-status-state')).toHaveTextContent(String(STATUS_PO1.state));
    expect(screen.getByTestId('order-status-total')).toHaveTextContent(String(STATUS_PO1.itemsTotal));
    expect(screen.getByTestId('order-status-completed')).toHaveTextContent(String(STATUS_PO1.itemsCompleted));
    expect(screen.getByTestId('order-status-failed')).toHaveTextContent(String(STATUS_PO1.itemsFailed));
    expect(screen.getByTestId('order-status-running')).toHaveTextContent(String(STATUS_PO1.itemsRunning));
    expect(screen.getByTestId('order-status-pending')).toHaveTextContent(String(STATUS_PO1.itemsPending));
    expect(screen.getByTestId('plan-item-state-pi-1')).toHaveTextContent('completed');
    expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('waiting');
    expect(screen.getByTestId('plan-item-state-pi-3')).toHaveTextContent('pending');
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Role gate                                                                  */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_gate__role_refused_no_reads', () => {
  it('shows access-refused with zero reads and no subscription for a caller without the role', async () => {
    const transport = fakeTransport();
    const rendered = await renderOrderDetailScreen({
      user: { sub: 'u-2', groups: ['catalogManager'] },
      clients: { GET: seedGet() },
      transport,
      endpoint: 'wss://events.test',
    });

    expect(await screen.findByTestId('access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-message')).toHaveTextContent(/orderOperations/);
    expect(screen.getByTestId('access-refused-message')).toHaveTextContent(/admin/);
    expect(rendered.calls).toHaveLength(0);
    expect(screen.queryByTestId('order-detail-screen')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-graph')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-status-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-fallout-panel')).not.toBeInTheDocument();
    expect(transport.state.subscriptions).toHaveLength(0);
    rendered.unmount();
  });

  it.each(['integrationEngineer', 'customerProjectManager'])('refuses %s with zero reads', async (group) => {
    const rendered = await renderOrderDetailScreen({
      user: { sub: 'u-2', groups: [group] },
      clients: { GET: seedGet() },
    });
    expect(screen.getByTestId('access-refused')).toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);
    rendered.unmount();
  });

  it.each(['order-operations', 'admin'])('renders the order for %s', async (group) => {
    const rendered = await renderOrderDetailScreen({
      user: { sub: 'ops-1', groups: [group] },
      clients: { GET: seedGet() },
    });
    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(rendered.calls.length).toBeGreaterThan(0);
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* 403, error/retry, not-found, unavailable                                   */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_gate__server_403_access_refused', () => {
  it('renders access-refused with Forbidden/corr-3 and no order, plan or fallout data', async () => {
    const base = seedGet();
    const rendered = await renderOrderDetailScreen({
      clients: {
        GET: async (path, query, pathParams) => {
          if (path === '/orderStatus/{orderId}') return tmfError(403, 'Forbidden', 'corr-3');
          return base(path, query, pathParams);
        },
      },
    });

    expect(await screen.findByTestId('access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-3');
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-not-found')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-graph')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-status-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-status-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-fallout-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-item-pi-1')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('renders any 403 as access refused even when another projection fails', async () => {
    const base = seedGet();
    const rendered = await renderOrderDetailScreen({
      clients: {
        GET: async (path, query, pathParams) => {
          if (path === '/processFlow') return tmfError(503, 'ServiceUnavailable', 'corr-9');
          if (path === '/orderStatus/{orderId}') return tmfError(403, 'Forbidden', 'corr-3');
          return base(path, query, pathParams);
        },
      },
    });

    expect(await screen.findByTestId('access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-3');
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-graph')).not.toBeInTheDocument();
    rendered.unmount();
  });
});

describe('studio__order_ops_gate__projection_503_error_retry', () => {
  it('shows error-state with corr-9 and Retry re-reads the failed projection', async () => {
    let lookupCalls = 0;
    const base = seedGet();
    const rendered = await renderOrderDetailScreen({
      clients: {
        GET: async (path, query, pathParams) => {
          if (path === '/processFlow') {
            lookupCalls += 1;
            if (lookupCalls === 1) return tmfError(503, 'ServiceUnavailable', 'corr-9');
            return responseWithTotal([PLAN_PO1], 1);
          }
          return base(path, query, pathParams);
        },
      },
    });

    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-9');
    expect(screen.getByTestId('error-retry')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-graph')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-status-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-fallout-panel')).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId('error-retry'));
    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(lookupCalls).toBeGreaterThanOrEqual(2);
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('Retry refetches every failed query of the view', async () => {
    let lookupCalls = 0;
    let statusCalls = 0;
    const base = seedGet();
    const rendered = await renderOrderDetailScreen({
      clients: {
        GET: async (path, query, pathParams) => {
          if (path === '/processFlow') {
            lookupCalls += 1;
            if (lookupCalls === 1) return tmfError(503, 'ServiceUnavailable', 'corr-9');
            return responseWithTotal([PLAN_PO1], 1);
          }
          if (path === '/orderStatus/{orderId}') {
            statusCalls += 1;
            if (statusCalls === 1) return tmfError(503, 'ServiceUnavailable', 'corr-10');
            return { data: STATUS_PO1 };
          }
          return base(path, query, pathParams);
        },
      },
    });

    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-9');
    await waitFor(() => expect(statusCalls).toBeGreaterThanOrEqual(1));

    await userEvent.click(screen.getByTestId('error-retry'));
    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(lookupCalls).toBeGreaterThanOrEqual(2);
    expect(statusCalls).toBeGreaterThanOrEqual(2);
    rendered.unmount();
  });

  it('a failed order-scoped fallout read renders error-state and Retry re-reads it', async () => {
    let falloutCalls = 0;
    const base = seedGet();
    const rendered = await renderOrderDetailScreen({
      clients: {
        GET: async (path, query, pathParams) => {
          if (path === '/falloutTask') {
            falloutCalls += 1;
            if (falloutCalls === 1) return tmfError(503, 'ServiceUnavailable', 'corr-11');
            return { data: [FT2] };
          }
          return base(path, query, pathParams);
        },
      },
    });

    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-11');
    expect(screen.queryByTestId('plan-graph')).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId('error-retry'));
    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(await screen.findByTestId('fallout-row-ft-2')).toBeInTheDocument();
    expect(falloutCalls).toBeGreaterThanOrEqual(2);
    rendered.unmount();
  });
});

describe('studio__order_ops_gate__order_not_found', () => {
  it('shows order-not-found naming the order when lookup is empty and status is null', async () => {
    const rendered = await renderOrderDetailScreen({
      path: '/operations/orders/po-404',
      clients: { GET: emptyOrderGet() },
    });

    const notFound = await screen.findByTestId('order-not-found');
    expect(notFound).toHaveTextContent('po-404');
    expect(screen.queryByTestId('plan-graph')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-status-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-fallout-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    expect(rendered.calls.some((call) => call.path === '/processFlow/{id}')).toBe(false);
    rendered.unmount();
  });

  it('shows order-not-found when the resolved plan is null', async () => {
    const base = seedGet();
    const rendered = await renderOrderDetailScreen({
      clients: {
        GET: async (path, query, pathParams) => {
          if (path === '/processFlow/{id}') return tmfError(404, 'NotFound', 'corr-404');
          return base(path, query, pathParams);
        },
      },
    });

    const notFound = await screen.findByTestId('order-not-found');
    expect(notFound).toHaveTextContent('po-1');
    expect(screen.queryByTestId('plan-graph')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-status-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-fallout-panel')).not.toBeInTheDocument();
    rendered.unmount();
  });
});

describe('studio__order_ops_gate__order_status_unavailable', () => {
  it('renders the graph and order-status-unavailable when order status is null', async () => {
    const base = seedGet();
    const rendered = await renderOrderDetailScreen({
      clients: {
        GET: async (path, query, pathParams) => {
          if (path === '/orderStatus/{orderId}') return tmfError(404, 'NotFound', 'corr-404');
          return base(path, query, pathParams);
        },
      },
    });

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.getByTestId('plan-generation')).toHaveTextContent('2');
    const unavailable = await screen.findByTestId('order-status-unavailable');
    expect(unavailable).toHaveTextContent(/not available/i);
    expect(screen.queryByTestId('order-status-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-status-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-not-found')).not.toBeInTheDocument();
    expect(screen.getByTestId('order-fallout-panel')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-row-ft-2')).toBeInTheDocument();
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Plan selector                                                              */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_screen__plan_selector', () => {
  it('shows the selector only when the order has more than one plan and defaults to the status planId', async () => {
    const get: GetHandler = async (path, query, pathParams) => {
      if (path === '/processFlow') return responseWithTotal([PLAN_PO1_ALT, PLAN_PO1], 2);
      if (path === '/processFlow/{id}') {
        if (pathParams?.id === PLAN_PO1.id) return { data: PLAN_PO1 };
        if (pathParams?.id === PLAN_PO1_ALT.id) return { data: PLAN_PO1_ALT };
        return tmfError(404, 'NotFound', 'corr-404');
      }
      return seedGet()(path, query, pathParams);
    };
    const rendered = await renderOrderDetailScreen({ clients: { GET: get } });

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    const selector = await screen.findByTestId('order-plan-selector');
    expect(selector.tagName).toBe('SELECT');
    expect(selector).toHaveAccessibleName(/plan/i);
    expect(selector).toHaveValue('plan-po-1');
    expect(within(selector).getAllByRole('option')).toHaveLength(2);
    expect(screen.getByTestId('plan-generation')).toHaveTextContent('2');

    await userEvent.selectOptions(selector, 'plan-po-1-alt');
    await waitFor(() => expect(screen.getByTestId('plan-generation')).toHaveTextContent('4'));
    expect(screen.getByTestId('plan-item-pi-8')).toBeInTheDocument();
    expect(screen.getByTestId('plan-specification')).toHaveTextContent('DIA');
    expect(screen.queryByTestId('plan-item-pi-1')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('omits the selector for a single plan', async () => {
    const rendered = await renderOrderDetailScreen({ clients: { GET: seedGet() } });
    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.queryByTestId('order-plan-selector')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('defaults to the first plan when order status is null and there are several plans', async () => {
    const get: GetHandler = async (path, query, pathParams) => {
      if (path === '/processFlow') return responseWithTotal([PLAN_PO1_ALT, PLAN_PO1], 2);
      if (path === '/processFlow/{id}') {
        if (pathParams?.id === PLAN_PO1.id) return { data: PLAN_PO1 };
        if (pathParams?.id === PLAN_PO1_ALT.id) return { data: PLAN_PO1_ALT };
        return tmfError(404, 'NotFound', 'corr-404');
      }
      if (path === '/orderStatus/{orderId}') return tmfError(404, 'NotFound', 'corr-404');
      return seedGet()(path, query, pathParams);
    };
    const rendered = await renderOrderDetailScreen({ clients: { GET: get } });

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    const selector = await screen.findByTestId('order-plan-selector');
    expect(selector).toHaveValue(PLAN_PO1_ALT.id);
    expect(screen.getByTestId('plan-generation')).toHaveTextContent(String(PLAN_PO1_ALT.generation));
    expect(screen.getByTestId('order-status-unavailable')).toBeInTheDocument();
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Live subscription                                                          */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_live__order_channel_subscription', () => {
  it('subscribes to /orders/po-1 while the order screen is open', async () => {
    const transport = fakeTransport();
    const rendered = await renderOrderDetailScreen({
      clients: { GET: seedGet() },
      transport,
      endpoint: 'wss://events.test',
    });

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    await waitFor(() => expect(transport.hasSubscription('/orders/po-1')).toBe(true));
    expect(transport.state.subscriptions.some((entry) => entry.paths.includes('/orders/po-1'))).toBe(true);
    expect(transport.hasSubscription('/ops/fallout')).toBe(false);
    rendered.unmount();
  });

  it.each(['-po-1', 'a'.repeat(51)])('registers no subscription for an invalid channel segment %s', async (orderId) => {
    const transport = fakeTransport();
    const rendered = await renderOrderDetailScreen({
      path: `/operations/orders/${orderId}`,
      clients: { GET: emptyOrderGet() },
      transport,
      endpoint: 'wss://events.test',
    });

    expect(await screen.findByTestId('order-detail-screen')).toBeInTheDocument();
    expect(await screen.findByTestId('order-not-found')).toBeInTheDocument();
    expect(transport.state.subscriptions).toHaveLength(0);
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Loading states                                                             */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_screen__loading_states', () => {
  it('shows order-loading while the order lookup and status are pending', async () => {
    type Result = { data?: unknown; error?: unknown; response?: Response };
    let resolveLookup: ((value: Result) => void) | undefined;
    let resolveStatus: ((value: Result) => void) | undefined;
    const pendingLookup = new Promise<Result>((resolve) => {
      resolveLookup = resolve;
    });
    const pendingStatus = new Promise<Result>((resolve) => {
      resolveStatus = resolve;
    });
    const base = seedGet();
    const rendered = await renderOrderDetailScreen({
      clients: {
        GET: async (path, query, pathParams) => {
          if (path === '/processFlow') return pendingLookup;
          if (path === '/orderStatus/{orderId}') return pendingStatus;
          return base(path, query, pathParams);
        },
      },
    });

    const loading = await screen.findByTestId('order-loading');
    expect(loading).toHaveAttribute('role', 'status');
    expect(screen.queryByTestId('order-status-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-graph')).not.toBeInTheDocument();
    expect(screen.queryByTestId('order-fallout-panel')).not.toBeInTheDocument();

    const lookupResult = responseWithTotal([PLAN_PO1], 1);
    await act(async () => {
      resolveLookup?.({ data: lookupResult.data, response: lookupResult.response });
      resolveStatus?.({ data: STATUS_PO1 });
    });
    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.queryByTestId('order-loading')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('shows plan-graph-loading while the resolved plan is pending', async () => {
    type Result = { data?: unknown };
    let resolvePlan: ((value: Result) => void) | undefined;
    const pendingPlan = new Promise<Result>((resolve) => {
      resolvePlan = resolve;
    });
    const base = seedGet();
    const rendered = await renderOrderDetailScreen({
      clients: {
        GET: async (path, query, pathParams) => {
          if (path === '/processFlow/{id}') return pendingPlan;
          return base(path, query, pathParams);
        },
      },
    });

    await waitFor(() => expect(rendered.calls.some((call) => call.path === '/processFlow/{id}')).toBe(true));
    const loading = await screen.findByTestId('plan-graph-loading');
    expect(loading).toHaveAttribute('role', 'status');
    expect(screen.queryByTestId('plan-graph')).not.toBeInTheDocument();

    await act(async () => {
      resolvePlan?.({ data: PLAN_PO1 });
    });
    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-graph-loading')).not.toBeInTheDocument();
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Accessibility                                                              */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_screen__accessibility', () => {
  it('is axe-clean with the plan graph, status panel and fallout panel rendered', async () => {
    const rendered = await renderOrderDetailScreen({
      endpoint: null,
      clients: { GET: seedGet() },
    });
    await screen.findByTestId('plan-graph');
    await screen.findByTestId('fallout-row-ft-2');
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });
});
