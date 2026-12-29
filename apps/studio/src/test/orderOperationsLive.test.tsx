/**
 * Task 2.9 — Studio live-flow component tests (fake transport, no timers):
 * all eight Studio live scenarios and the two action-live legs (skip releases
 * dependants; compensate runs to a terminal state) from the Studio spec
 * (design › Test design hooks › Scenario → test mapping / Studio invalidation
 * map / Queries, cache keys and fallback; LLD-D3; threat-model T4, T5, T6, D1).
 *
 * Every test renders the real route tree through `renderStudioRoute` with the
 * in-memory `fakeTransport` and a mutable fake orchestration server backed by
 * the seeded fixtures. The fake transport delivers an event to the open
 * screen's channel subscription; the shared provider dedupes on `event.id`,
 * the Studio invalidation map marks the affected query keys stale, and
 * TanStack Query re-reads the projections so the same rendered tree updates
 * without a remount. No polling timer is waited on: the 30 s fallback bound is
 * asserted from each query observer's `refetchInterval`.
 */
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { QueryClient } from '@tanstack/react-query';
import { describe, expect, it, vi } from 'vitest';
import { FALLBACK_POLL_MS, type LiveEvent } from '@galaxy/ui-kit';
import type {
  FalloutTaskProjection,
  OrderPlan,
  OrderStatusProjection,
  PlanJob,
} from '@/features/order-operations/queries';
import {
  falloutTaskFixture,
  jobFixture,
  liveEventFixture,
  orderStatusFixture,
  processFlowFixture,
  type FakeClientOptions,
} from './helpers';
import {
  fakeTransport,
  renderStudioRoute,
  type FakeTransport,
  type StudioRenderOptions,
} from './studioRender';

const PO1 = 'po-1';
const PO2 = 'po-2';
const PLAN_PO1_ID = 'plan-po-1';
const PLAN_PO2_ID = 'plan-po-2';

const EVENT_TYPES = {
  planItemStateChange: 'galaxy.orchestration.PlanItemStateChangeEvent',
  planItemFallout: 'galaxy.orchestration.PlanItemFalloutEvent',
  jeopardyRaised: 'galaxy.orchestration.PlanJeopardyRaisedEvent',
  jeopardyCleared: 'galaxy.orchestration.PlanJeopardyClearedEvent',
} as const;

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/* -------------------------------------------------------------------------- */
/* Seed fixtures and the mutable fake projection server                       */
/* -------------------------------------------------------------------------- */

const PLAN_PO1 = processFlowFixture({ id: PLAN_PO1_ID, productOrderId: PO1 });
const PLAN_PO2 = processFlowFixture({ id: PLAN_PO2_ID, productOrderId: PO2 });
const STATUS_PO1 = orderStatusFixture();
const STATUS_PO2 = orderStatusFixture({
  productOrderId: PO2,
  planId: PLAN_PO2_ID,
  state: 'active',
  jeopardy: true,
  itemsTotal: 3,
  itemsCompleted: 0,
  itemsRunning: 0,
  itemsPending: 2,
  itemsFailed: 1,
});
const FT2 = falloutTaskFixture({ id: 'ft-2' });
const FT4 = falloutTaskFixture({ id: 'ft-4' });

interface LiveServerState {
  plans: OrderPlan[];
  /** Order-status projections keyed by product order id. */
  statuses: Record<string, OrderStatusProjection>;
  /** Open fallout tasks keyed by product order id. */
  openTasks: Record<string, FalloutTaskProjection[]>;
}

function makeState(overrides: Partial<LiveServerState> = {}): LiveServerState {
  return {
    plans: overrides.plans ?? [PLAN_PO1, PLAN_PO2],
    statuses: overrides.statuses ?? { [PO1]: STATUS_PO1, [PO2]: STATUS_PO2 },
    openTasks: overrides.openTasks ?? { [PO1]: [FT2], [PO2]: [FT4] },
  };
}

function responseWithTotal<T>(data: T[], total: number | null) {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  if (total !== null) headers.set('X-Total-Count', String(total));
  return { data, response: new Response(null, { status: 200, headers }) };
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

type FalloutActionValue = 'retry' | 'skip' | 'compensate' | 'cancel';

function resolveAction(body: unknown): FalloutActionValue | null {
  if (typeof body === 'object' && body !== null && 'action' in body) {
    const action = (body as { action?: unknown }).action;
    if (action === 'retry' || action === 'skip' || action === 'compensate' || action === 'cancel') {
      return action;
    }
  }
  return null;
}

/**
 * Fake orchestration projections over mutable state: reads return the current
 * projections, and a confirmed fallout action resolves that task out of every
 * open queue (the projection the next read returns).
 */
function liveServerClients(state: LiveServerState): FakeClientOptions {
  return {
    GET: async (path, query, pathParams) => {
      if (path === '/processFlow') {
        const orderId = typeof query?.orderId === 'string' ? query.orderId : undefined;
        const plans = orderId
          ? state.plans.filter((plan) => plan.productOrderId === orderId)
          : state.plans;
        return responseWithTotal(plans, plans.length);
      }
      if (path === '/processFlow/{id}') {
        const id = String(pathParams?.id ?? '');
        const plan = state.plans.find((item) => item.id === id);
        return plan ? { data: plan } : tmfError(404, 'NotFound', 'corr-404');
      }
      if (path === '/orderStatus/{orderId}') {
        const orderId = String(pathParams?.orderId ?? '');
        const status = state.statuses[orderId];
        return status ? { data: status } : tmfError(404, 'NotFound', 'corr-404');
      }
      if (path === '/falloutTask') {
        const orderId = typeof query?.orderId === 'string' ? query.orderId : undefined;
        const tasks = orderId
          ? state.openTasks[orderId] ?? []
          : Object.values(state.openTasks).flat();
        return responseWithTotal(tasks, tasks.length);
      }
      if (path === '/job') {
        const planId = typeof query?.planId === 'string' ? query.planId : '';
        const plan = state.plans.find((item) => item.id === planId);
        return { data: plan?.job ?? [] };
      }
      return { data: [] };
    },
    POST: async (path, body, _headers, pathParams) => {
      if (path !== '/falloutTask/{id}/actions') return { data: {} };
      const id = String(pathParams?.id ?? '');
      const action = resolveAction(body);
      let resolved: FalloutTaskProjection | null = null;
      for (const [orderId, tasks] of Object.entries(state.openTasks)) {
        const match = tasks.find((task) => task.id === id);
        if (match) {
          resolved = match;
          state.openTasks[orderId] = tasks.filter((task) => task.id !== id);
          break;
        }
      }
      if (resolved === null) return tmfError(404, 'NotFound', 'corr-404');
      return {
        data: falloutTaskFixture({ id: resolved.id, state: 'resolved', lastAction: action }),
      };
    },
  };
}

/** Apply one plan-item patch to the current plan projection. */
function updatePlanJob(
  state: LiveServerState,
  planId: string,
  jobId: string,
  patch: Partial<PlanJob>,
): void {
  const plan = state.plans.find((item) => item.id === planId);
  if (!plan) throw new Error(`seed plan ${planId} is not present`);
  state.plans = state.plans.map((item) =>
    item.id === planId
      ? {
          ...item,
          job: (item.job ?? []).map((job) => (job.id === jobId ? { ...job, ...patch } : job)),
        }
      : item,
  );
}

/** Apply one patch to an order-status projection. */
function updateOrderStatus(
  state: LiveServerState,
  orderId: string,
  patch: Partial<OrderStatusProjection>,
): void {
  const status = state.statuses[orderId];
  if (!status) throw new Error(`seed order status ${orderId} is not present`);
  state.statuses = { ...state.statuses, [orderId]: { ...status, ...patch } };
}

/* -------------------------------------------------------------------------- */
/* Live test helpers                                                          */
/* -------------------------------------------------------------------------- */

async function renderOrderRoute(
  orderId: string,
  state: LiveServerState,
  options: StudioRenderOptions = {},
) {
  const transport = options.transport ?? fakeTransport();
  const rendered = await renderStudioRoute(`/operations/orders/${orderId}`, {
    ...options,
    transport,
    clients: liveServerClients(state),
  });
  return { ...rendered, transport };
}

async function expectSubscribed(transport: FakeTransport, path: string): Promise<void> {
  await waitFor(() => expect(transport.hasSubscription(path)).toBe(true));
}

async function emitEvent(transport: FakeTransport, event: LiveEvent): Promise<void> {
  await act(async () => {
    transport.emit(event);
  });
}

function expectFallbackPoll(queryClient: QueryClient, queryKey: readonly unknown[]): void {
  const query = queryClient.getQueryCache().find({ queryKey, exact: true });
  expect(query).toBeDefined();
  const poll = query?.observers[0]?.options.refetchInterval;
  expect(poll).toBe(FALLBACK_POLL_MS);
  expect(poll).toBeGreaterThanOrEqual(30_000);
}

type GetResult = { data?: unknown; error?: unknown; response?: Response };

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
}

function deferred<T>(): Deferred<T> {
  let resolveFixture!: (value: T) => void;
  const promise = new Promise<T>((resolve) => {
    resolveFixture = resolve;
  });
  return { promise, resolve: resolveFixture };
}

/* -------------------------------------------------------------------------- */
/* Live scenarios                                                             */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_live__plan_item_completed_live', () => {
  it('updates pi-2 to completed from a PlanItemStateChangeEvent without a reload', async () => {
    const state = makeState();
    const rendered = await renderOrderRoute(PO1, state);
    const { transport } = rendered;

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('waiting');
    expect(screen.getByTestId('plan-item-state-pi-2')).toHaveAttribute('data-tone', 'pending');
    const mountedScreen = screen.getByTestId('order-detail-screen');
    await expectSubscribed(transport, '/orders/po-1');

    updatePlanJob(state, PLAN_PO1_ID, 'pi-2', { state: 'completed' });
    await emitEvent(
      transport,
      liveEventFixture({
        id: 'evt-complete-pi-2',
        type: EVENT_TYPES.planItemStateChange,
        subject: 'pi-2',
        orderId: PO1,
        correlationId: 'corr-live-1',
        data: { planItem: { id: 'pi-2', planId: PLAN_PO1_ID, state: 'completed' } },
      }),
    );

    await waitFor(() =>
      expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('completed'),
    );
    const stateBadge = screen.getByTestId('plan-item-state-pi-2');
    expect(stateBadge).toHaveAttribute('data-tone', 'success');
    expect(stateBadge.querySelector('svg')).not.toBeNull();
    // The same DOM tree updated in place — no reload / remount.
    expect(screen.getByTestId('order-detail-screen')).toBe(mountedScreen);
    rendered.unmount();
  });
});

describe('studio__order_ops_live__dependent_item_running_live', () => {
  it('shows pi-3 running after a PlanItemStateChangeEvent without a reload', async () => {
    const state = makeState();
    const rendered = await renderOrderRoute(PO1, state);
    const { transport } = rendered;

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.getByTestId('plan-item-state-pi-3')).toHaveTextContent('pending');
    expect(screen.getByTestId('plan-item-depends-pi-3')).toHaveTextContent('Activate security');
    await expectSubscribed(transport, '/orders/po-1');

    updatePlanJob(state, PLAN_PO1_ID, 'pi-3', { state: 'running' });
    await emitEvent(
      transport,
      liveEventFixture({
        id: 'evt-start-pi-3',
        type: EVENT_TYPES.planItemStateChange,
        subject: 'pi-3',
        orderId: PO1,
        data: { planItem: { id: 'pi-3', planId: PLAN_PO1_ID, state: 'running' } },
      }),
    );

    await waitFor(() =>
      expect(screen.getByTestId('plan-item-state-pi-3')).toHaveTextContent('running'),
    );
    const stateBadge = screen.getByTestId('plan-item-state-pi-3');
    expect(stateBadge).toHaveAttribute('data-tone', 'info');
    expect(stateBadge).not.toHaveTextContent('pending');
    rendered.unmount();
  });
});

describe('studio__order_ops_live__jeopardy_raised_cleared_live', () => {
  it('adds and clears the in-jeopardy label and icon on pi-2 and the order', async () => {
    const planNoJeopardy = processFlowFixture({
      id: PLAN_PO1_ID,
      productOrderId: PO1,
      jeopardy: false,
      job: [
        jobFixture({ id: 'pi-1', processFlowId: PLAN_PO1_ID }),
        jobFixture({ id: 'pi-2', processFlowId: PLAN_PO1_ID, jeopardy: false }),
        jobFixture({ id: 'pi-3', processFlowId: PLAN_PO1_ID }),
      ],
    });
    const state = makeState({
      plans: [planNoJeopardy, PLAN_PO2],
      statuses: { [PO1]: orderStatusFixture({ jeopardy: false }), [PO2]: STATUS_PO2 },
    });
    const rendered = await renderOrderRoute(PO1, state);
    const { transport } = rendered;

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-item-jeopardy-pi-2')).not.toBeInTheDocument();
    expect(screen.getByTestId('order-status-jeopardy')).toHaveTextContent('—');
    await expectSubscribed(transport, '/orders/po-1');

    updatePlanJob(state, PLAN_PO1_ID, 'pi-2', { jeopardy: true });
    updateOrderStatus(state, PO1, { jeopardy: true });
    await emitEvent(
      transport,
      liveEventFixture({
        id: 'evt-jeopardy-raised-pi-2',
        type: EVENT_TYPES.jeopardyRaised,
        subject: 'pi-2',
        orderId: PO1,
        data: { planItem: { id: 'pi-2', planId: PLAN_PO1_ID, jeopardy: true } },
      }),
    );

    const itemJeopardy = await screen.findByTestId('plan-item-jeopardy-pi-2');
    expect(itemJeopardy).toHaveTextContent('In jeopardy');
    expect(itemJeopardy).toHaveAttribute('data-tone', 'jeopardy');
    expect(itemJeopardy.querySelector('svg')).not.toBeNull();
    await waitFor(() =>
      expect(screen.getByTestId('order-status-jeopardy')).toHaveAttribute('data-tone', 'jeopardy'),
    );
    const orderJeopardy = screen.getByTestId('order-status-jeopardy');
    expect(orderJeopardy).toHaveTextContent('In jeopardy');
    expect(orderJeopardy.querySelector('svg')).not.toBeNull();

    updatePlanJob(state, PLAN_PO1_ID, 'pi-2', { jeopardy: false });
    updateOrderStatus(state, PO1, { jeopardy: false });
    await emitEvent(
      transport,
      liveEventFixture({
        id: 'evt-jeopardy-cleared-pi-2',
        type: EVENT_TYPES.jeopardyCleared,
        subject: 'pi-2',
        orderId: PO1,
        data: { planItem: { id: 'pi-2', planId: PLAN_PO1_ID, jeopardy: false } },
      }),
    );

    await waitFor(() => expect(screen.queryByTestId('plan-item-jeopardy-pi-2')).not.toBeInTheDocument());
    await waitFor(() =>
      expect(screen.getByTestId('order-status-jeopardy')).toHaveTextContent('—'),
    );
    const clearedJeopardy = screen.getByTestId('order-status-jeopardy');
    expect(clearedJeopardy).not.toHaveAttribute('data-tone');
    expect(clearedJeopardy.querySelector('svg')).toBeNull();
    rendered.unmount();
  });
});

describe('studio__order_ops_live__fallout_event_adds_queue_live', () => {
  it('adds pi-7 with its step name and adapter-timeout to the order queue and shows fallout', async () => {
    const planWithPi7 = processFlowFixture({
      id: PLAN_PO1_ID,
      productOrderId: PO1,
      job: ['pi-1', 'pi-2', 'pi-3', 'pi-7'].map((jobId) =>
        jobFixture({ id: jobId, processFlowId: PLAN_PO1_ID }),
      ),
    });
    const state = makeState({ plans: [planWithPi7, PLAN_PO2] });
    const rendered = await renderOrderRoute(PO1, state);
    const { transport } = rendered;

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.getByTestId('plan-item-state-pi-7')).toHaveTextContent('pending');
    expect(within(screen.getByTestId('order-fallout-panel')).queryByTestId('fallout-row-ft-7')).not.toBeInTheDocument();
    await expectSubscribed(transport, '/orders/po-1');

    const ft7 = falloutTaskFixture({
      id: 'ft-7',
      planId: PLAN_PO1_ID,
      itemId: 'pi-7',
      productOrderId: PO1,
      failureReason: 'adapter-timeout',
      attempts: 1,
    });
    state.openTasks[PO1] = [...(state.openTasks[PO1] ?? []), ft7];
    updatePlanJob(state, PLAN_PO1_ID, 'pi-7', { state: 'fallout' });
    await emitEvent(
      transport,
      liveEventFixture({
        id: 'evt-fallout-pi-7',
        type: EVENT_TYPES.planItemFallout,
        subject: 'pi-7',
        orderId: PO1,
        correlationId: 'corr-live-fallout',
        data: {
          planItem: {
            id: 'pi-7',
            planId: PLAN_PO1_ID,
            state: 'fallout',
            stepId: 'provision-cpe',
            stepName: 'Provision CPE',
          },
          falloutTask: { id: 'ft-7', failureReason: 'adapter-timeout', attempts: 1 },
        },
      }),
    );

    await waitFor(() =>
      expect(within(screen.getByTestId('order-fallout-panel')).getByTestId('fallout-row-ft-7')).toBeInTheDocument(),
    );
    const panel = screen.getByTestId('order-fallout-panel');
    expect(within(panel).getByTestId('fallout-order-ft-7')).toHaveTextContent('po-1');
    expect(within(panel).getByTestId('fallout-item-ft-7')).toHaveTextContent('pi-7');
    expect(within(panel).getByTestId('fallout-step-ft-7')).toHaveTextContent('Provision CPE');
    expect(within(panel).getByTestId('fallout-reason-ft-7')).toHaveTextContent('adapter-timeout');
    expect(within(panel).getByTestId('fallout-row-ft-2')).toBeInTheDocument();

    await waitFor(() =>
      expect(screen.getByTestId('plan-item-state-pi-7')).toHaveTextContent('fallout'),
    );
    expect(screen.getByTestId('plan-item-state-pi-7')).toHaveAttribute('data-tone', 'danger');
    rendered.unmount();
  });
});

describe('studio__order_ops_live__redelivered_event_unchanged', () => {
  it('causes one invalidation and refetch on a redelivered event id and leaves pi-2 completed once', async () => {
    const state = makeState();
    const rendered = await renderOrderRoute(PO1, state);
    const { transport, queryClient } = rendered;

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('waiting');
    await expectSubscribed(transport, '/orders/po-1');

    const planGets = () =>
      rendered.calls.filter(
        (call) => call.path === '/processFlow/{id}' && call.pathParams?.id === PLAN_PO1_ID,
      ).length;
    const beforePlanGets = planGets();
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');

    updatePlanJob(state, PLAN_PO1_ID, 'pi-2', { state: 'completed' });
    const event = liveEventFixture({
      id: 'evt-redelivered-pi-2',
      type: EVENT_TYPES.planItemStateChange,
      subject: 'pi-2',
      orderId: PO1,
      data: { planItem: { id: 'pi-2', planId: PLAN_PO1_ID, state: 'completed' } },
    });
    await emitEvent(transport, event);

    await waitFor(() =>
      expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('completed'),
    );
    const invalidationsAfterFirst = invalidateSpy.mock.calls.length;
    const planGetsAfterFirst = planGets();
    expect(invalidationsAfterFirst).toBeGreaterThan(0);
    expect(planGetsAfterFirst).toBeGreaterThan(beforePlanGets);

    await emitEvent(transport, event);
    await act(async () => {
      await Promise.resolve();
    });

    expect(invalidateSpy.mock.calls.length).toBe(invalidationsAfterFirst);
    expect(planGets()).toBe(planGetsAfterFirst);
    expect(screen.getAllByTestId('plan-item-state-pi-2')).toHaveLength(1);
    expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('completed');
    rendered.unmount();
  });
});

describe('studio__order_ops_live__other_order_event_no_change', () => {
  it('leaves po-1 graph, status and fallout queue unchanged for a po-2 event', async () => {
    const state = makeState();
    const rendered = await renderOrderRoute(PO1, state);
    const { transport, queryClient } = rendered;

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    await screen.findByTestId('fallout-row-ft-2');
    await expectSubscribed(transport, '/orders/po-1');

    const planPo1Gets = () =>
      rendered.calls.filter(
        (call) => call.path === '/processFlow/{id}' && call.pathParams?.id === PLAN_PO1_ID,
      ).length;
    const statusPo1Gets = () =>
      rendered.calls.filter(
        (call) => call.path === '/orderStatus/{orderId}' && call.pathParams?.orderId === PO1,
      ).length;
    const beforePlanGets = planPo1Gets();
    const beforeStatusGets = statusPo1Gets();

    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    await emitEvent(
      transport,
      liveEventFixture({
        id: 'evt-po-2-item',
        type: EVENT_TYPES.planItemStateChange,
        subject: 'pi-4',
        orderId: PO2,
        data: { planItem: { id: 'pi-4', planId: PLAN_PO2_ID, state: 'skipped' } },
      }),
    );

    await waitFor(() => expect(invalidateSpy.mock.calls.length).toBeGreaterThan(0));
    const invalidatedKeys = invalidateSpy.mock.calls.map((call) => call[0]?.queryKey);
    const serializedKeys = JSON.stringify(invalidatedKeys);
    expect(serializedKeys).not.toContain('po-1');
    expect(serializedKeys).not.toContain('plan-po-1');

    await act(async () => {
      await Promise.resolve();
    });
    expect(planPo1Gets()).toBe(beforePlanGets);
    expect(statusPo1Gets()).toBe(beforeStatusGets);

    expect(screen.getByTestId('plan-generation')).toHaveTextContent('2');
    expect(screen.getByTestId('plan-state')).toHaveTextContent('active');
    expect(screen.getByTestId('plan-item-state-pi-1')).toHaveTextContent('completed');
    expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('waiting');
    expect(screen.getByTestId('plan-item-state-pi-3')).toHaveTextContent('pending');
    expect(screen.getByTestId('order-status-state')).toHaveTextContent('active');
    expect(screen.getByTestId('order-status-total')).toHaveTextContent('3');
    expect(screen.getByTestId('order-status-completed')).toHaveTextContent('1');

    const panel = screen.getByTestId('order-fallout-panel');
    expect(within(panel).getByTestId('fallout-row-ft-2')).toBeInTheDocument();
    expect(within(panel).queryByTestId('fallout-row-ft-4')).not.toBeInTheDocument();
    expect(within(panel).queryByTestId('fallout-row-ft-7')).not.toBeInTheDocument();
    rendered.unmount();
  });
});

describe('studio__order_ops_live__no_endpoint_stale_banner_first_load', () => {
  it('shows the stale banner from first load and polls every query at FALLBACK_POLL_MS', async () => {
    const lookup = deferred<GetResult>();
    const status = deferred<GetResult>();
    const plan = deferred<GetResult>();
    const transport = fakeTransport();
    const rendered = await renderStudioRoute('/operations/orders/po-1', {
      endpoint: null,
      transport,
      clients: {
        GET: async (path) => {
          if (path === '/processFlow') return lookup.promise;
          if (path === '/orderStatus/{orderId}') return status.promise;
          if (path === '/processFlow/{id}') return plan.promise;
          if (path === '/falloutTask') return responseWithTotal([FT2], 1);
          return { data: [] };
        },
      },
    });

    // First load: the banner is visible while the order is still loading.
    expect(await screen.findByTestId('order-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-graph')).not.toBeInTheDocument();
    const banner = screen.getByTestId('live-stale-banner');
    expect(banner).toHaveAttribute('data-reason', 'not-configured');
    expect(banner).toHaveAttribute('role', 'status');
    expect(banner).toHaveTextContent(
      'Live updates are not configured — data refreshes at most every 30 seconds.',
    );
    const indicator = screen.getByTestId('live-indicator');
    expect(indicator).toHaveAttribute('data-state', 'disconnected');
    expect(indicator).toHaveTextContent('Offline — polling every 30 s');
    // No endpoint: no transport is created and no socket opens.
    expect(transport.state.connects).toBe(0);
    expect(transport.state.subscriptions).toHaveLength(0);

    await act(async () => {
      lookup.resolve(responseWithTotal([PLAN_PO1], 1));
      status.resolve({ data: STATUS_PO1 });
    });
    await waitFor(() => expect(rendered.calls.some((call) => call.path === '/processFlow/{id}')).toBe(true));
    await act(async () => {
      plan.resolve({ data: PLAN_PO1 });
    });

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(await screen.findByTestId('fallout-row-ft-2')).toBeInTheDocument();

    expectFallbackPoll(rendered.queryClient, ['orderPlans', 'order', PO1]);
    expectFallbackPoll(rendered.queryClient, ['orderStatus', PO1]);
    expectFallbackPoll(rendered.queryClient, ['orderPlan', PLAN_PO1_ID]);
    expectFallbackPoll(rendered.queryClient, ['falloutTasks', 'open', PO1]);
    expect(screen.getByTestId('live-stale-banner')).toHaveAttribute('data-reason', 'not-configured');
    rendered.unmount();
  });
});

describe('studio__order_ops_live__lost_connection_stale_banner_and_reconnect', () => {
  it('shows the disconnected stale banner, keeps the last status and resumes on reconnect', async () => {
    const state = makeState();
    const rendered = await renderOrderRoute(PO1, state);
    const { transport } = rendered;

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    await screen.findByTestId('fallout-row-ft-2');
    await expectSubscribed(transport, '/orders/po-1');
    await waitFor(() =>
      expect(screen.getByTestId('live-indicator')).toHaveAttribute('data-state', 'connected'),
    );
    expect(screen.queryByTestId('live-stale-banner')).not.toBeInTheDocument();

    act(() => {
      transport.emitState('disconnected');
    });

    const banner = screen.getByTestId('live-stale-banner');
    expect(banner).toHaveAttribute('data-reason', 'disconnected');
    expect(banner).toHaveAttribute('role', 'status');
    expect(banner).toHaveTextContent(
      'Live updates are interrupted — data may be up to 30 seconds stale. Reconnecting…',
    );
    const indicator = screen.getByTestId('live-indicator');
    expect(indicator).toHaveAttribute('data-state', 'disconnected');
    expect(indicator).toHaveTextContent('Offline — polling every 30 s');
    // The last status stays visible while disconnected.
    expect(screen.getByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('waiting');
    expect(screen.getByTestId('order-status-state')).toHaveTextContent('active');
    expect(screen.getByTestId('order-status-total')).toHaveTextContent('3');
    expect(within(screen.getByTestId('order-fallout-panel')).getByTestId('fallout-row-ft-2')).toBeInTheDocument();
    // Queries keep the 30 s fallback poll.
    expectFallbackPoll(rendered.queryClient, ['orderPlan', PLAN_PO1_ID]);
    expectFallbackPoll(rendered.queryClient, ['orderStatus', PO1]);
    expectFallbackPoll(rendered.queryClient, ['orderPlans', 'order', PO1]);
    expectFallbackPoll(rendered.queryClient, ['falloutTasks', 'open', PO1]);

    act(() => {
      transport.emitState('connected');
    });
    expect(screen.getByTestId('live-indicator')).toHaveAttribute('data-state', 'connected');
    expect(screen.getByTestId('live-indicator')).toHaveTextContent('Live');
    expect(screen.queryByTestId('live-stale-banner')).not.toBeInTheDocument();
    await expectSubscribed(transport, '/orders/po-1');

    updatePlanJob(state, PLAN_PO1_ID, 'pi-2', { state: 'completed' });
    await emitEvent(
      transport,
      liveEventFixture({
        id: 'evt-after-reconnect-pi-2',
        type: EVENT_TYPES.planItemStateChange,
        subject: 'pi-2',
        orderId: PO1,
        data: { planItem: { id: 'pi-2', planId: PLAN_PO1_ID, state: 'completed' } },
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('completed'),
    );
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Action-live legs                                                           */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_fallout__skip_releases_dependents_live', () => {
  it('skips ft-4: pi-4 becomes skipped, pi-5 leaves pending and ft-4 leaves the queue', async () => {
    const user = userEvent.setup();
    const state = makeState();
    const rendered = await renderOrderRoute(PO2, state);
    const { transport } = rendered;

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(await screen.findByTestId('fallout-row-ft-4')).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-4')).toHaveTextContent('Design connectivity'),
    );
    expect(screen.getByTestId('plan-item-state-pi-4')).toHaveTextContent('fallout');
    expect(screen.getByTestId('plan-item-state-pi-5')).toHaveTextContent('pending');
    await expectSubscribed(transport, '/orders/po-2');

    await user.click(screen.getByTestId('fallout-action-skip-ft-4'));
    await screen.findByTestId('fallout-action-dialog-skip-ft-4');
    await user.click(screen.getByTestId('fallout-action-confirm-skip-ft-4'));

    await waitFor(() => expect(rendered.calls.some((call) => call.method === 'POST')).toBe(true));
    const post = rendered.calls.find((call) => call.method === 'POST');
    expect(post?.path).toBe('/falloutTask/{id}/actions');
    expect(post?.pathParams).toEqual({ id: 'ft-4' });
    expect(post?.body).toEqual({ action: 'skip' });
    expect(post?.headers?.['Idempotency-Key']).toMatch(UUID_RE);

    await waitFor(() =>
      expect(within(screen.getByTestId('order-fallout-panel')).queryByTestId('fallout-row-ft-4')).not.toBeInTheDocument(),
    );

    updatePlanJob(state, PLAN_PO2_ID, 'pi-4', { state: 'skipped' });
    await emitEvent(
      transport,
      liveEventFixture({
        id: 'evt-skip-pi-4',
        type: EVENT_TYPES.planItemStateChange,
        subject: 'pi-4',
        orderId: PO2,
        data: { planItem: { id: 'pi-4', planId: PLAN_PO2_ID, state: 'skipped' } },
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId('plan-item-state-pi-4')).toHaveTextContent('skipped'),
    );
    expect(screen.getByTestId('plan-item-state-pi-4')).toHaveAttribute('data-tone', 'cancelled');
    expect(screen.getByTestId('plan-item-state-pi-5')).toHaveTextContent('pending');

    updatePlanJob(state, PLAN_PO2_ID, 'pi-5', { state: 'running' });
    await emitEvent(
      transport,
      liveEventFixture({
        id: 'evt-skip-pi-5',
        type: EVENT_TYPES.planItemStateChange,
        subject: 'pi-5',
        orderId: PO2,
        data: { planItem: { id: 'pi-5', planId: PLAN_PO2_ID, state: 'running' } },
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId('plan-item-state-pi-5')).toHaveTextContent('running'),
    );
    expect(screen.getByTestId('plan-item-state-pi-5')).toHaveAttribute('data-tone', 'info');
    expect(screen.getByTestId('plan-item-state-pi-5')).not.toHaveTextContent('pending');
    expect(
      within(screen.getByTestId('order-fallout-panel')).queryByTestId('fallout-row-ft-4'),
    ).not.toBeInTheDocument();
    rendered.unmount();
  });
});

describe('studio__order_ops_fallout__compensate_offered_pre_ponr_only', () => {
  it('compensates ft-2: pi-2 becomes compensating then compensated and ft-2 leaves the queue', async () => {
    const user = userEvent.setup();
    const state = makeState();
    const rendered = await renderOrderRoute(PO1, state);
    const { transport } = rendered;

    expect(await screen.findByTestId('plan-graph')).toBeInTheDocument();
    expect(await screen.findByTestId('fallout-row-ft-2')).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security'),
    );
    expect(screen.getByTestId('fallout-action-compensate-ft-2')).toBeInTheDocument();
    await expectSubscribed(transport, '/orders/po-1');

    await user.click(screen.getByTestId('fallout-action-compensate-ft-2'));
    await screen.findByTestId('fallout-action-dialog-compensate-ft-2');
    await user.click(screen.getByTestId('fallout-action-confirm-compensate-ft-2'));

    await waitFor(() => expect(rendered.calls.some((call) => call.method === 'POST')).toBe(true));
    const post = rendered.calls.find((call) => call.method === 'POST');
    expect(post?.path).toBe('/falloutTask/{id}/actions');
    expect(post?.pathParams).toEqual({ id: 'ft-2' });
    expect(post?.body).toEqual({ action: 'compensate' });
    expect(post?.headers?.['Idempotency-Key']).toMatch(UUID_RE);

    await waitFor(() =>
      expect(within(screen.getByTestId('order-fallout-panel')).queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument(),
    );

    updatePlanJob(state, PLAN_PO1_ID, 'pi-2', { state: 'compensating' });
    await emitEvent(
      transport,
      liveEventFixture({
        id: 'evt-compensating-pi-2',
        type: EVENT_TYPES.planItemStateChange,
        subject: 'pi-2',
        orderId: PO1,
        data: { planItem: { id: 'pi-2', planId: PLAN_PO1_ID, state: 'compensating' } },
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('compensating'),
    );
    expect(screen.getByTestId('plan-item-state-pi-2')).toHaveAttribute('data-tone', 'info');

    updatePlanJob(state, PLAN_PO1_ID, 'pi-2', { state: 'compensated' });
    await emitEvent(
      transport,
      liveEventFixture({
        id: 'evt-compensated-pi-2',
        type: EVENT_TYPES.planItemStateChange,
        subject: 'pi-2',
        orderId: PO1,
        data: { planItem: { id: 'pi-2', planId: PLAN_PO1_ID, state: 'compensated' } },
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId('plan-item-state-pi-2')).toHaveTextContent('compensated'),
    );
    expect(screen.getByTestId('plan-item-state-pi-2')).toHaveAttribute('data-tone', 'cancelled');
    expect(
      within(screen.getByTestId('order-fallout-panel')).queryByTestId('fallout-row-ft-2'),
    ).not.toBeInTheDocument();
    rendered.unmount();
  });
});
