/**
 * Task 2.2 — Studio live-events wrapper, identifier-scoped invalidation map
 * and Studio render helper (design › UI › Shared live-events module / Studio
 * invalidation map; LLD-D2/D3; threat-model S3, S5, T4, T5, T6).
 *
 * Verifies:
 * - every orchestration event type maps to its exact identifier-scoped query
 *   keys, and unknown types map to none (the ≤ 30 s poll stays the backstop);
 * - planId comes from the event payload, else the cached ['orderStatus',
 *   orderId] projection entry;
 * - an event without an orderId is ignored, an event for po-2 invalidates no
 *   po-1 key, and no bare ['orderPlan'] / ['orderStatus'] prefix is ever
 *   invalidated; no cache fields are patched (events are invalidation triggers
 *   only);
 * - the Studio wrapper renders the shared ui-kit provider, connects with the
 *   caller's JWT, registers /orders/{orderId} and /ops/fallout (invalid segment
 *   skipped, Date no frame) and never subscribes a follow-ups channel.
 */
import { useEffect } from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import { QueryClient } from '@tanstack/react-query';
import { describe, expect, it, vi } from 'vitest';
import { LiveIndicator, StaleBanner, type Unsubscribe } from '@galaxy/ui-kit';
import { applyStudioEventToCache, queryKeysForStudioEvent } from '@/lib/events/invalidation';
import { useLiveEvents } from '@/lib/events/LiveEventsProvider';
import { renderStudioProviders, renderStudioRoute, fakeTransport } from './studioRender';
import { liveEventFixture, orderStatusFixture } from './helpers';

const EVENT = {
  planCreate: 'galaxy.orchestration.OrchestrationPlanCreateEvent',
  planStateChange: 'galaxy.orchestration.OrchestrationPlanStateChangeEvent',
  itemStateChange: 'galaxy.orchestration.PlanItemStateChangeEvent',
  itemFallout: 'galaxy.orchestration.PlanItemFalloutEvent',
  jeopardyRaised: 'galaxy.orchestration.PlanJeopardyRaisedEvent',
  jeopardyCleared: 'galaxy.orchestration.PlanJeopardyClearedEvent',
  milestoneReached: 'galaxy.orchestration.PlanMilestoneReachedEvent',
} as const;

/** A QueryClient seeded with cached ['orderStatus', orderId] entries. */
function cacheWithOrderStatus(entries: Record<string, unknown> = {}): QueryClient {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  for (const [orderId, value] of Object.entries(entries)) {
    queryClient.setQueryData(['orderStatus', orderId], value);
  }
  return queryClient;
}

/** Order-insensitive exact comparison of query-key sets. */
function expectKeys(actual: readonly unknown[], expected: readonly unknown[]): void {
  const normalize = (keys: readonly unknown[]) => keys.map((key) => JSON.stringify(key)).sort();
  expect(normalize([...actual])).toEqual(normalize([...expected]));
}

function invalidatedQueryKeys(calls: readonly unknown[][]): unknown[] {
  return calls.map((call) => (call[0] as { queryKey?: unknown } | undefined)?.queryKey);
}

describe('studio__live_invalidation__event_map', () => {
  it('OrchestrationPlanCreateEvent invalidates the plan list, order lookup and order status', () => {
    const event = liveEventFixture({
      id: 'evt-create',
      type: EVENT.planCreate,
      subject: 'plan-po-1',
      orderId: 'po-1',
      data: { plan: { id: 'plan-po-1', productOrderId: 'po-1' } },
    });
    expectKeys(queryKeysForStudioEvent(event, cacheWithOrderStatus({})), [
      ['orderPlans'],
      ['orderPlans', 'order', 'po-1'],
      ['orderStatus', 'po-1'],
    ]);
  });

  it('OrchestrationPlanStateChangeEvent adds the plan key only when the subject is a valid plan id', () => {
    const queryClient = cacheWithOrderStatus({});
    const valid = liveEventFixture({
      id: 'evt-ps-1',
      type: EVENT.planStateChange,
      subject: 'plan-po-1',
      orderId: 'po-1',
    });
    expectKeys(queryKeysForStudioEvent(valid, queryClient), [
      ['orderPlans'],
      ['orderPlans', 'order', 'po-1'],
      ['orderStatus', 'po-1'],
      ['orderPlan', 'plan-po-1'],
    ]);

    for (const subject of [undefined, '', 'bad/plan', 'plan..po']) {
      const event = liveEventFixture({ id: 'evt-ps-x', type: EVENT.planStateChange, subject, orderId: 'po-1' });
      expectKeys(queryKeysForStudioEvent(event, queryClient), [
        ['orderPlans'],
        ['orderPlans', 'order', 'po-1'],
        ['orderStatus', 'po-1'],
      ]);
    }
  });

  it('PlanItemStateChangeEvent and PlanItemFalloutEvent invalidate plan, jobs, status, fallout queues and order lookup', () => {
    const queryClient = cacheWithOrderStatus({});
    const cases = [
      {
        type: EVENT.itemStateChange,
        data: { planItem: { id: 'pi-2', planId: 'plan-po-1', state: 'completed' } },
      },
      {
        type: EVENT.itemFallout,
        data: {
          planItem: { id: 'pi-7', planId: 'plan-po-1', state: 'fallout' },
          falloutTask: { id: 'ft-7', failureReason: 'adapter-timeout', attempts: 1 },
        },
      },
    ];
    for (const { type, data } of cases) {
      const event = liveEventFixture({ id: 'evt-item', type, subject: 'pi-2', orderId: 'po-1', data });
      expectKeys(queryKeysForStudioEvent(event, queryClient), [
        ['orderPlan', 'plan-po-1'],
        ['planJobs', 'plan-po-1'],
        ['orderStatus', 'po-1'],
        ['falloutTasks'],
        ['orderPlans', 'order', 'po-1'],
      ]);
    }
  });

  it('PlanJeopardyRaisedEvent and PlanJeopardyClearedEvent invalidate plan, status, plan list and order lookup', () => {
    const queryClient = cacheWithOrderStatus({});
    for (const type of [EVENT.jeopardyRaised, EVENT.jeopardyCleared]) {
      const event = liveEventFixture({
        id: 'evt-jeopardy',
        type,
        subject: 'pi-2',
        orderId: 'po-1',
        data: { planItem: { id: 'pi-2', planId: 'plan-po-1', jeopardy: type === EVENT.jeopardyRaised } },
      });
      expectKeys(queryKeysForStudioEvent(event, queryClient), [
        ['orderPlan', 'plan-po-1'],
        ['orderStatus', 'po-1'],
        ['orderPlans'],
        ['orderPlans', 'order', 'po-1'],
      ]);
    }
  });

  it('PlanMilestoneReachedEvent invalidates only the plan and the order status', () => {
    const event = liveEventFixture({
      id: 'evt-milestone',
      type: EVENT.milestoneReached,
      subject: 'pi-1',
      orderId: 'po-1',
      data: {
        planItem: { id: 'pi-1', planId: 'plan-po-1' },
        milestone: { name: 'Validate order', stepId: 'validate-order' },
      },
    });
    expectKeys(queryKeysForStudioEvent(event, cacheWithOrderStatus({})), [
      ['orderPlan', 'plan-po-1'],
      ['orderStatus', 'po-1'],
    ]);
  });

  it('maps an unknown event type to no keys (the 30 s poll is the backstop)', () => {
    const queryClient = cacheWithOrderStatus({ 'po-1': orderStatusFixture() });
    for (const type of [
      'galaxy.orchestration.PlanItemCancelledEvent',
      'galaxy.project-management.MilestoneStateChangeEvent',
      'SomethingUnknown',
    ]) {
      const event = liveEventFixture({
        id: 'evt-unknown',
        type,
        subject: 'pi-2',
        orderId: 'po-1',
        data: { planItem: { id: 'pi-2', planId: 'plan-po-1' } },
      });
      expect(queryKeysForStudioEvent(event, queryClient)).toEqual([]);
    }
  });

  it('ignores an event without an orderId (no key of any order is invalidated)', () => {
    const queryClient = cacheWithOrderStatus({ 'po-1': orderStatusFixture() });
    for (const type of Object.values(EVENT)) {
      const withoutOrder = liveEventFixture({
        id: 'evt-no-order',
        type,
        subject: 'plan-po-1',
        data: { planItem: { id: 'pi-2', planId: 'plan-po-1', state: 'completed' } },
      });
      expect(queryKeysForStudioEvent(withoutOrder, queryClient)).toEqual([]);
      const emptyOrder = liveEventFixture({
        type,
        subject: 'plan-po-1',
        orderId: '',
        data: { planItem: { id: 'pi-2', planId: 'plan-po-1', state: 'completed' } },
      });
      expect(queryKeysForStudioEvent(emptyOrder, queryClient)).toEqual([]);
    }
  });

  it('derives planId from the cached orderStatus entry when the event payload omits it', () => {
    const queryClient = cacheWithOrderStatus({ 'po-1': orderStatusFixture({ planId: 'plan-po-1' }) });
    const event = liveEventFixture({
      id: 'evt-cache-fallback',
      type: EVENT.itemFallout,
      subject: 'pi-7',
      orderId: 'po-1',
      data: {
        planItem: { id: 'pi-7', state: 'fallout' },
        falloutTask: { id: 'ft-7', failureReason: 'adapter-timeout', attempts: 1 },
      },
    });
    expectKeys(queryKeysForStudioEvent(event, queryClient), [
      ['orderPlan', 'plan-po-1'],
      ['planJobs', 'plan-po-1'],
      ['orderStatus', 'po-1'],
      ['falloutTasks'],
      ['orderPlans', 'order', 'po-1'],
    ]);
  });

  it('omits the plan and job keys when no planId resolves (and ignores a malformed cached planId)', () => {
    const event = liveEventFixture({
      id: 'evt-no-plan',
      type: EVENT.itemStateChange,
      subject: 'pi-2',
      orderId: 'po-1',
      data: { planItem: { id: 'pi-2', state: 'completed' } },
    });
    for (const queryClient of [cacheWithOrderStatus({}), cacheWithOrderStatus({ 'po-1': { planId: 'bad/plan' } })]) {
      expectKeys(queryKeysForStudioEvent(event, queryClient), [
        ['orderStatus', 'po-1'],
        ['falloutTasks'],
        ['orderPlans', 'order', 'po-1'],
      ]);
    }
  });

  it('prefers the payload planId over the cached orderStatus planId', () => {
    const queryClient = cacheWithOrderStatus({ 'po-1': orderStatusFixture({ planId: 'plan-po-1' }) });
    const event = liveEventFixture({
      id: 'evt-payload-plan',
      type: EVENT.milestoneReached,
      subject: 'pi-2',
      orderId: 'po-1',
      data: {
        planItem: { id: 'pi-2', planId: 'plan-po-2' },
        milestone: { name: 'Activate security', stepId: 'activate-security' },
      },
    });
    expectKeys(queryKeysForStudioEvent(event, queryClient), [
      ['orderPlan', 'plan-po-2'],
      ['orderStatus', 'po-1'],
    ]);
  });

  it('resolves planId from either the data.planItem or the nested data.event.planItem payload shape', () => {
    const queryClient = cacheWithOrderStatus({});
    const nested = liveEventFixture({
      id: 'evt-nested',
      type: EVENT.itemStateChange,
      subject: 'pi-2',
      orderId: 'po-1',
      data: { event: { planItem: { id: 'pi-2', planId: 'plan-po-1', state: 'completed' } } },
    });
    expect(queryKeysForStudioEvent(nested, queryClient)).toContainEqual(['orderPlan', 'plan-po-1']);
  });

  it('an event for po-2 invalidates no po-1 key', () => {
    const queryClient = cacheWithOrderStatus({
      'po-1': orderStatusFixture({ planId: 'plan-po-1' }),
      'po-2': orderStatusFixture({ productOrderId: 'po-2', planId: 'plan-po-2' }),
    });
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    applyStudioEventToCache(
      liveEventFixture({
        id: 'evt-po-2',
        type: EVENT.itemStateChange,
        subject: 'pi-4',
        orderId: 'po-2',
        data: { planItem: { id: 'pi-4', planId: 'plan-po-2', state: 'skipped' } },
      }),
      queryClient,
    );
    const keys = invalidatedQueryKeys(invalidateSpy.mock.calls);
    expectKeys(keys, [
      ['orderPlan', 'plan-po-2'],
      ['planJobs', 'plan-po-2'],
      ['orderStatus', 'po-2'],
      ['falloutTasks'],
      ['orderPlans', 'order', 'po-2'],
    ]);
    const flattened = JSON.stringify(keys);
    expect(flattened).not.toContain('po-1');
    expect(flattened).not.toContain('plan-po-1');
  });

  it('never invalidates a bare orderPlan or orderStatus prefix and never duplicates a key', () => {
    const queryClient = cacheWithOrderStatus({ 'po-1': orderStatusFixture() });
    for (const type of Object.values(EVENT)) {
      const event = liveEventFixture({
        id: 'evt-prefix',
        type,
        subject: 'plan-po-1',
        orderId: 'po-1',
        data: { planItem: { id: 'pi-2', planId: 'plan-po-1', state: 'running' } },
      });
      const keys = queryKeysForStudioEvent(event, queryClient);
      for (const key of keys) {
        expect(key).not.toEqual(['orderPlan']);
        expect(key).not.toEqual(['orderStatus']);
        for (const part of key) {
          expect(typeof part === 'string' && part.length > 0).toBe(true);
        }
      }
      const serialized = keys.map((key) => JSON.stringify(key));
      expect(new Set(serialized).size).toBe(serialized.length);
    }
  });

  it('applyStudioEventToCache invalidates the mapped keys without patching cached data', () => {
    const queryClient = cacheWithOrderStatus({ 'po-1': orderStatusFixture() });
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    const setDataSpy = vi.spyOn(queryClient, 'setQueryData');
    applyStudioEventToCache(
      liveEventFixture({
        id: 'evt-apply',
        type: EVENT.itemStateChange,
        subject: 'pi-2',
        orderId: 'po-1',
        data: { planItem: { id: 'pi-2', planId: 'plan-po-1', state: 'completed' } },
      }),
      queryClient,
    );
    const keys = invalidatedQueryKeys(invalidateSpy.mock.calls);
    expectKeys(keys, [
      ['orderPlan', 'plan-po-1'],
      ['planJobs', 'plan-po-1'],
      ['orderStatus', 'po-1'],
      ['falloutTasks'],
      ['orderPlans', 'order', 'po-1'],
    ]);
    for (const key of keys) {
      expect(key).not.toEqual(['orderPlan']);
      expect(key).not.toEqual(['orderStatus']);
    }
    // Events are invalidation triggers only — the projection re-read is authoritative.
    expect(setDataSpy).not.toHaveBeenCalled();
    expect(queryClient.getQueryData(['orderStatus', 'po-1'])).toEqual(orderStatusFixture());
  });
});

/** Probe exercising the Studio wrapper's context and subscriptions. */
function LiveProbe({ orderId = 'po-1' }: { orderId?: string }) {
  const { connectionState, lastEventAt, subscribeOrder, subscribeFallout } = useLiveEvents();
  useEffect(() => subscribeOrder(orderId), [orderId, subscribeOrder]);
  useEffect(() => subscribeFallout(), [subscribeFallout]);
  return (
    <div>
      <span data-testid="probe-connection">{connectionState}</span>
      <span data-testid="probe-last-event">{lastEventAt === null ? 'none' : String(lastEventAt)}</span>
    </div>
  );
}

describe('studio__live_wrapper__provider', () => {
  it('connects with the caller JWT and registers /orders/po-1 and /ops/fallout (no follow-ups in Studio)', async () => {
    const transport = fakeTransport();
    renderStudioProviders(<LiveProbe />, { transport, getAccessToken: () => 'caller-cognito-jwt' });
    await waitFor(() => expect(screen.getByTestId('probe-connection')).toHaveTextContent('connected'));

    expect(transport.state.connects).toBe(1);
    expect(transport.state.tokens).toContain('caller-cognito-jwt');
    expect(transport.hasSubscription('/orders/po-1')).toBe(true);
    expect(transport.hasSubscription('/ops/fallout')).toBe(true);
    const paths = transport.state.subscriptions.flatMap((subscription) => subscription.paths).sort();
    expect(paths).toEqual(['/ops/fallout', '/orders/po-1']);
    // No follow-ups subscription in Studio.
    expect(paths.some((path) => path.startsWith('/users/'))).toBe(false);
  });

  it('skips an invalid order segment without sending a subscribe frame', async () => {
    for (const orderId of ['bad/id', '-po-1', 'a'.repeat(51)]) {
      const transport = fakeTransport();
      const rendered = renderStudioProviders(<LiveProbe orderId={orderId} />, { transport });
      await waitFor(() => expect(screen.getByTestId('probe-connection')).toHaveTextContent('connected'));
      expect(transport.hasSubscription(`/orders/${orderId}`)).toBe(false);
      expect(transport.state.subscriptions.flatMap((subscription) => subscription.paths)).toEqual(['/ops/fallout']);
      rendered.unmount();
    }
  });

  it('opens no transport when signed out (enabled is false)', () => {
    const transport = fakeTransport();
    renderStudioProviders(<LiveProbe />, { user: null, transport });
    expect(screen.getByTestId('probe-connection')).toHaveTextContent('disconnected');
    expect(transport.state.connects).toBe(0);
    expect(transport.state.subscriptions).toHaveLength(0);
  });

  it('applies a delivered event to the query cache through the wrapper onEvent', async () => {
    const transport = fakeTransport();
    const rendered = renderStudioProviders(<LiveProbe />, { transport });
    const { queryClient } = rendered;
    queryClient.setQueryData(['orderStatus', 'po-1'], orderStatusFixture());
    await waitFor(() => expect(screen.getByTestId('probe-connection')).toHaveTextContent('connected'));

    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    act(() => {
      transport.emit(
        liveEventFixture({
          id: 'evt-live-1',
          type: EVENT.itemStateChange,
          subject: 'pi-2',
          orderId: 'po-1',
          data: { planItem: { id: 'pi-2', planId: 'plan-po-1', state: 'completed' } },
        }),
      );
    });

    expect(screen.getByTestId('probe-last-event')).not.toHaveTextContent('none');
    const keys = invalidatedQueryKeys(invalidateSpy.mock.calls);
    expectKeys(keys, [
      ['orderPlan', 'plan-po-1'],
      ['planJobs', 'plan-po-1'],
      ['orderStatus', 'po-1'],
      ['falloutTasks'],
      ['orderPlans', 'order', 'po-1'],
    ]);
  });

  it('removes a subscription when its unsubscribe is called', async () => {
    const transport = fakeTransport();
    let unsubscribe: Unsubscribe | null = null;
    function CaptureProbe() {
      const { connectionState, subscribeOrder } = useLiveEvents();
      useEffect(() => {
        unsubscribe = subscribeOrder('po-1');
        return () => unsubscribe?.();
      }, [subscribeOrder]);
      return <span data-testid="probe-connection">{connectionState}</span>;
    }
    renderStudioProviders(<CaptureProbe />, { transport });
    await waitFor(() => expect(screen.getByTestId('probe-connection')).toHaveTextContent('connected'));
    expect(transport.hasSubscription('/orders/po-1')).toBe(true);

    act(() => {
      unsubscribe?.();
    });
    expect(transport.hasSubscription('/orders/po-1')).toBe(false);
  });

  it('renders the ui-kit provider context: indicator and stale banner from the first load without an endpoint', () => {
    renderStudioProviders(
      <>
        <LiveIndicator />
        <StaleBanner />
      </>,
      { endpoint: null },
    );
    expect(screen.getByTestId('live-indicator')).toHaveAttribute('data-state', 'disconnected');
    const banner = screen.getByTestId('live-stale-banner');
    expect(banner).toHaveAttribute('data-reason', 'not-configured');
    expect(banner).toHaveTextContent(
      'Live updates are not configured — data refreshes at most every 30 seconds.',
    );
  });

  it('shows the live indicator as connected and hides the stale banner once connected', async () => {
    const transport = fakeTransport();
    renderStudioProviders(
      <>
        <LiveIndicator />
        <StaleBanner />
      </>,
      { transport },
    );
    await waitFor(() => expect(screen.getByTestId('live-indicator')).toHaveAttribute('data-state', 'connected'));
    expect(screen.getByTestId('live-indicator')).toHaveTextContent('Live');
    expect(screen.queryByTestId('live-stale-banner')).not.toBeInTheDocument();
  });

  it('useLiveEvents throws when used outside the Studio provider', () => {
    function OrphanProbe() {
      useLiveEvents();
      return null;
    }
    expect(() => render(<OrphanProbe />)).toThrow('useLiveEvents must be used inside <LiveEventsProvider>');
  });
});

describe('studio__live_wrapper__render_helper', () => {
  it('renderStudioRoute mounts a real route-tree path through the Studio providers', async () => {
    await renderStudioRoute('/operations/reference-data');
    expect(screen.getByTestId('reference-data-screen')).toBeInTheDocument();
    expect(await screen.findByTestId('reference-data-empty-state')).toBeInTheDocument();
  });
});
