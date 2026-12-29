/**
 * Task 2.7 — FalloutQueueScreen (/operations/fallout): the global open fallout
 * queue with role gating, states, live subscription and confirmed actions
 * (design › UI › FalloutQueueScreen / States and data-testid conventions /
 * Error model; threat-model I4, D1).
 *
 * Verifies:
 * - the global queue lists ft-2 and ft-4 across both orders with order, item,
 *   step name (from the plan-item projection via useJobsByPlan), reason and
 *   attempt count, and omits resolved ft-1;
 * - projection reads only: `listFalloutTask { state: 'open', limit: 100 }` with
 *   no orderId plus `listJob { planId, limit: 100 }` per distinct plan, all
 *   polling at FALLBACK_POLL_MS;
 * - loading `table-loading`, empty `fallout-empty` (EmptyState naming the next
 *   action), refusal `access-refused` (role gate and server 403), error
 *   `error-state` + correlation id + Retry;
 * - subscribeFallout registers `/ops/fallout` while open (and unsubscribes on
 *   unmount); a live fallout event invalidates the queue and re-reads it;
 * - a confirmed action shows `fallout-action-status`; a 409 renders the
 *   `fallout-action-error` banner with reason, message and correlation id and
 *   refreshes the queue;
 * - footer note when X-Total-Count exceeds the returned rows;
 * - axe (WCAG 2.2 AA tags) clean on the loaded screen and with a confirmation
 *   dialog open.
 */
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { QueryClient } from '@tanstack/react-query';
import axe from 'axe-core';
import { describe, expect, it } from 'vitest';
import { FALLBACK_POLL_MS } from '@galaxy/ui-kit';
import { FalloutQueueScreen } from '@/features/order-operations/FalloutQueueScreen';
import type { FalloutTaskProjection, PlanJob } from '@/features/order-operations/queries';
import {
  falloutTaskFixture,
  jobFixture,
  liveEventFixture,
  type FakeClientOptions,
} from './helpers';
import { fakeTransport, renderStudioProviders } from './studioRender';

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/* -------------------------------------------------------------------------- */
/* Fixtures                                                                   */
/* -------------------------------------------------------------------------- */

const FT2 = falloutTaskFixture({ id: 'ft-2' });
const FT4 = falloutTaskFixture({ id: 'ft-4' });
const FT6 = falloutTaskFixture({ id: 'ft-6' });
const FT1 = falloutTaskFixture({ id: 'ft-1' }); // state: resolved

/** Seed plan items across both orders (pi-2/pi-4 pre-PONR, pi-6 past PONR). */
const JOBS: PlanJob[] = [
  jobFixture({ id: 'pi-1' }),
  jobFixture({ id: 'pi-2' }),
  jobFixture({ id: 'pi-3' }),
  jobFixture({ id: 'pi-4' }),
  jobFixture({ id: 'pi-5' }),
  jobFixture({ id: 'pi-6' }),
  jobFixture({ id: 'pi-7' }),
];

function jobsForPlan(planId: string): PlanJob[] {
  return JOBS.filter((job) => job.processFlowId === planId);
}

/* -------------------------------------------------------------------------- */
/* Helpers                                                                    */
/* -------------------------------------------------------------------------- */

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

/** GET handler for the global queue: open tasks + plan items per planId. */
function queueClients(
  openTasks: FalloutTaskProjection[],
  total: number | null = openTasks.length,
): FakeClientOptions {
  return {
    GET: async (path, query) => {
      if (path === '/falloutTask') return responseWithTotal(openTasks, total);
      if (path === '/job') {
        const planId = typeof query?.planId === 'string' ? query.planId : '';
        return { data: jobsForPlan(planId) };
      }
      return { data: [] };
    },
  };
}

function expectFallbackPoll(queryClient: QueryClient, queryKey: readonly unknown[]): void {
  const query = queryClient.getQueryCache().find({ queryKey, exact: true });
  expect(query).toBeDefined();
  const poll = query?.observers[0]?.options.refetchInterval;
  expect(poll).toBe(FALLBACK_POLL_MS);
  expect(poll).toBeGreaterThanOrEqual(30_000);
}

async function expectNoViolations(container: HTMLElement) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
}

/* -------------------------------------------------------------------------- */
/* Global open queue across orders                                            */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_fallout__global_open_queue_only', () => {
  it('lists ft-2 and ft-4 across both orders with step, reason and attempts and omits resolved ft-1', async () => {
    const openTasks = [FT2, FT4, FT1].filter((task) => task.state === 'open');
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: queueClients(openTasks),
    });

    expect(await screen.findByTestId('fallout-queue-screen')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-queue')).toBeInTheDocument();

    expect(await screen.findByTestId('fallout-row-ft-2')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-row-ft-4')).toBeInTheDocument();
    expect(screen.queryByTestId('fallout-row-ft-1')).not.toBeInTheDocument();

    expect(screen.getByTestId('fallout-order-ft-2')).toHaveTextContent('po-1');
    expect(screen.getByTestId('fallout-item-ft-2')).toHaveTextContent('pi-2');
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security'),
    );
    expect(screen.getByTestId('fallout-reason-ft-2')).toHaveTextContent('adapter-timeout');
    expect(screen.getByTestId('fallout-attempts-ft-2')).toHaveTextContent('3');

    expect(screen.getByTestId('fallout-order-ft-4')).toHaveTextContent('po-2');
    expect(screen.getByTestId('fallout-item-ft-4')).toHaveTextContent('pi-4');
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-4')).toHaveTextContent('Design connectivity'),
    );
    expect(screen.getByTestId('fallout-reason-ft-4')).toHaveTextContent('callback-timeout');
    expect(screen.getByTestId('fallout-attempts-ft-4')).toHaveTextContent('1');

    // The global open queue is read with no orderId and limit 100.
    const taskGets = rendered.calls.filter((call) => call.path === '/falloutTask');
    expect(taskGets).toHaveLength(1);
    expect(taskGets[0]?.method).toBe('GET');
    expect(taskGets[0]?.query).toEqual({ state: 'open', limit: 100 });
    expect(taskGets[0]?.pathParams).toBeUndefined();

    // Step names and PONR are resolved through listJob once per distinct plan.
    const jobGets = rendered.calls.filter((call) => call.path === '/job');
    expect(jobGets.map((call) => call.query?.planId).sort()).toEqual(['plan-po-1', 'plan-po-2']);
    expect(jobGets.every((call) => call.query?.limit === 100)).toBe(true);

    // Projection reads only — no execution-history or other operation is called.
    expect(
      rendered.calls.every(
        (call) => call.method === 'GET' && (call.path === '/falloutTask' || call.path === '/job'),
      ),
    ).toBe(true);

    // Every query polls at the 30 s fallback bound.
    expectFallbackPoll(rendered.queryClient, ['falloutTasks', 'open']);
    expectFallbackPoll(rendered.queryClient, ['planJobs', 'plan-po-1']);
    expectFallbackPoll(rendered.queryClient, ['planJobs', 'plan-po-2']);

    rendered.unmount();
  });

  it('resolves PONR from the plan-item projection: Compensate offered pre-PONR only', async () => {
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: queueClients([FT2, FT6]),
    });

    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-6')).toHaveTextContent('Cut over service'),
    );

    expect(screen.getByTestId('fallout-action-compensate-ft-2')).toBeInTheDocument();
    expect(screen.queryByTestId('fallout-action-compensate-ft-6')).not.toBeInTheDocument();
    expect(screen.getByTestId('fallout-action-retry-ft-6')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-action-skip-ft-6')).toBeInTheDocument();
    expect(screen.queryByTestId('fallout-action-cancel-ft-6')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Loading, empty, error and refusal states                                   */
/* -------------------------------------------------------------------------- */

describe('studio__fallout_queue_screen__loading_state', () => {
  it('shows table-loading while the global open fallout queue is pending', async () => {
    let resolveTasks: ((value: { data?: unknown }) => void) | undefined;
    const pending = new Promise<{ data?: unknown }>((resolve) => {
      resolveTasks = resolve;
    });
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: {
        GET: async (path) => (path === '/falloutTask' ? pending : { data: [] }),
      },
    });

    expect(screen.getByTestId('table-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('fallout-empty')).not.toBeInTheDocument();

    await act(async () => {
      resolveTasks?.({ data: [FT2] });
    });
    expect(await screen.findByTestId('fallout-row-ft-2')).toBeInTheDocument();
    expect(screen.queryByTestId('table-loading')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

describe('studio__fallout_queue_screen__empty_state', () => {
  it('shows fallout-empty naming the next action when no tasks are open', async () => {
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: queueClients([], 0),
    });

    const empty = await screen.findByTestId('fallout-empty');
    expect(empty).toHaveTextContent(/no open fallout tasks/i);
    expect(empty).toHaveTextContent(/open an order/i);
    expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('table-loading')).not.toBeInTheDocument();
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('access-refused')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

describe('studio__fallout_queue_screen__error_state_and_retry', () => {
  it('shows error-state with the correlation id on a 503 and Retry re-reads the queue', async () => {
    let taskGets = 0;
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: {
        GET: async (path, query) => {
          if (path === '/falloutTask') {
            taskGets += 1;
            if (taskGets === 1) return tmfError(503, 'ServiceUnavailable', 'corr-9');
            return responseWithTotal([FT2], 1);
          }
          if (path === '/job') {
            const planId = typeof query?.planId === 'string' ? query.planId : '';
            return { data: jobsForPlan(planId) };
          }
          return { data: [] };
        },
      },
    });

    const errorState = await screen.findByTestId('error-state');
    expect(errorState).toHaveAttribute('role', 'alert');
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-9');
    expect(screen.getByTestId('error-retry')).toBeInTheDocument();
    expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId('error-retry'));

    expect(await screen.findByTestId('fallout-row-ft-2')).toBeInTheDocument();
    expect(taskGets).toBe(2);
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();

    rendered.unmount();
  });

  it('renders a generic API-unreachable error without a correlation id', async () => {
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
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

  it('a plan-item projection failure shows error-state with its correlation id and Retry refetches the jobs', async () => {
    let jobGets = 0;
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: {
        GET: async (path, query) => {
          if (path === '/falloutTask') return responseWithTotal([FT2], 1);
          if (path === '/job') {
            jobGets += 1;
            if (jobGets === 1) return tmfError(503, 'ServiceUnavailable', 'corr-10');
            const planId = typeof query?.planId === 'string' ? query.planId : '';
            return { data: jobsForPlan(planId) };
          }
          return { data: [] };
        },
      },
    });

    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-10');
    expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId('error-retry'));

    expect(await screen.findByTestId('fallout-row-ft-2')).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security'),
    );
    expect(jobGets).toBe(2);
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

describe('studio__fallout_queue_screen__server_403_access_refused', () => {
  it('renders access-refused with reason and correlation id and no tasks on a 403 from the queue read', async () => {
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: { GET: async () => tmfError(403, 'Forbidden', 'corr-3') },
    });

    expect(await screen.findByTestId('access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-3');
    expect(screen.getByTestId('fallout-queue-screen')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-queue')).toBeInTheDocument();
    expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('fallout-action-retry-ft-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();

    rendered.unmount();
  });

  it('any 403 wins: a 403 on the plan-item projection renders access-refused with no rows', async () => {
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: {
        GET: async (path) => {
          if (path === '/falloutTask') return responseWithTotal([FT2], 1);
          if (path === '/job') return tmfError(403, 'Forbidden', 'corr-7');
          return { data: [] };
        },
      },
    });

    expect(await screen.findByTestId('access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-7');
    expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Role gate                                                                  */
/* -------------------------------------------------------------------------- */

describe('studio__fallout_queue_screen__role_gate', () => {
  it('shows access-refused with zero reads and no live subscription for a role outside ORDER_OPERATIONS_VIEW_ROLES', () => {
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      user: { sub: 'u-2', groups: ['catalogManager'] },
      clients: queueClients([FT2]),
      endpoint: 'wss://events.test',
    });

    expect(screen.getByTestId('access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-message')).toHaveTextContent(/orderOperations/);
    expect(screen.getByTestId('access-refused-message')).toHaveTextContent(/admin/);
    expect(rendered.calls).toHaveLength(0);
    expect(rendered.transport.state.subscriptions).toHaveLength(0);
    expect(screen.queryByTestId('fallout-queue-screen')).not.toBeInTheDocument();
    expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument();

    rendered.unmount();
  });

  it.each(['integrationEngineer', 'customerProjectManager'])('refuses %s with zero reads', (group) => {
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      user: { sub: 'u-2', groups: [group] },
      clients: queueClients([FT2]),
      endpoint: 'wss://events.test',
    });
    expect(screen.getByTestId('access-refused')).toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);
    expect(rendered.transport.state.subscriptions).toHaveLength(0);
    rendered.unmount();
  });

  it.each(['admin', 'order-operations'])('renders the queue for %s', async (group) => {
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      user: { sub: 'ops-1', groups: [group] },
      clients: queueClients([FT2]),
      endpoint: null,
    });
    expect(await screen.findByTestId('fallout-row-ft-2')).toBeInTheDocument();
    expect(rendered.calls.length).toBeGreaterThan(0);
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Live subscription                                                          */
/* -------------------------------------------------------------------------- */

describe('studio__fallout_queue_screen__live_subscription', () => {
  it('subscribes to /ops/fallout while open and unsubscribes on unmount', async () => {
    const transport = fakeTransport();
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: 'wss://events.test',
      transport,
      clients: queueClients([FT2, FT4]),
    });

    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() => expect(transport.hasSubscription('/ops/fallout')).toBe(true));
    expect(transport.state.subscriptions).toHaveLength(1);
    expect(transport.state.subscriptions[0]?.paths).toEqual(['/ops/fallout']);
    expect(transport.hasSubscription('/orders/po-1')).toBe(false);
    expect(transport.hasSubscription('/orders/po-2')).toBe(false);

    rendered.unmount();
    expect(transport.hasSubscription('/ops/fallout')).toBe(false);
  });

  it('a live fallout event invalidates the queue and re-reads the projection', async () => {
    const transport = fakeTransport();
    let taskGets = 0;
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: 'wss://events.test',
      transport,
      clients: {
        GET: async (path, query) => {
          if (path === '/falloutTask') {
            taskGets += 1;
            return taskGets === 1 ? responseWithTotal([FT2], 1) : responseWithTotal([FT2, FT4], 2);
          }
          if (path === '/job') {
            const planId = typeof query?.planId === 'string' ? query.planId : '';
            return { data: jobsForPlan(planId) };
          }
          return { data: [] };
        },
      },
    });

    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() => expect(transport.hasSubscription('/ops/fallout')).toBe(true));
    const baseline = taskGets;

    await act(async () => {
      transport.emit(
        liveEventFixture({
          id: 'evt-live-1',
          type: 'galaxy.orchestration.PlanItemFalloutEvent',
          subject: 'pi-4',
          orderId: 'po-2',
          data: { event: { planItem: { planId: 'plan-po-2' } } },
        }),
      );
    });

    await waitFor(() => expect(taskGets).toBeGreaterThan(baseline));
    await waitFor(() => expect(screen.getByTestId('fallout-row-ft-4')).toBeInTheDocument());

    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Action banners and queue refresh                                           */
/* -------------------------------------------------------------------------- */

describe('studio__fallout_queue_screen__action_status_banner', () => {
  it('a confirmed action shows fallout-action-status and refreshes the queue', async () => {
    const user = userEvent.setup();
    let taskGets = 0;
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: {
        GET: async (path, query) => {
          if (path === '/falloutTask') {
            taskGets += 1;
            return taskGets === 1
              ? responseWithTotal([FT2, FT4], 2)
              : responseWithTotal([FT4], 1);
          }
          if (path === '/job') {
            const planId = typeof query?.planId === 'string' ? query.planId : '';
            return { data: jobsForPlan(planId) };
          }
          return { data: [] };
        },
        POST: async () => ({
          data: falloutTaskFixture({ id: 'ft-2', state: 'resolved', lastAction: 'retry' }),
        }),
      },
    });

    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security'),
    );

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-retry-ft-2'));

    const status = await screen.findByTestId('fallout-action-status');
    expect(status).toHaveAttribute('role', 'status');
    expect(status).toHaveTextContent('Action applied — the projection is refreshing.');

    const post = rendered.calls.find((call) => call.method === 'POST');
    expect(post?.path).toBe('/falloutTask/{id}/actions');
    expect(post?.pathParams).toEqual({ id: 'ft-2' });
    expect(post?.body).toEqual({ action: 'retry' });
    expect(post?.headers?.['Idempotency-Key']).toMatch(UUID_RE);

    await waitFor(() => expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument());
    expect(screen.getByTestId('fallout-row-ft-4')).toBeInTheDocument();
    expect(screen.queryByTestId('fallout-action-error')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

describe('studio__order_ops_fallout__conflict_shown_queue_refreshed', () => {
  it('a 409 Conflict renders the banner with reason and correlation id and refreshes the queue', async () => {
    const user = userEvent.setup();
    let taskGets = 0;
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: {
        GET: async (path, query) => {
          if (path === '/falloutTask') {
            taskGets += 1;
            return taskGets === 1
              ? responseWithTotal([FT2, FT4], 2)
              : responseWithTotal([FT4], 1);
          }
          if (path === '/job') {
            const planId = typeof query?.planId === 'string' ? query.planId : '';
            return { data: jobsForPlan(planId) };
          }
          return { data: [] };
        },
        POST: async () => ({
          error: {
            status: 409,
            code: 'Conflict',
            reason: 'Conflict',
            message: 'The task is already resolved.',
            correlationId: 'corr-4',
          },
        }),
      },
    });

    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security'),
    );

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-retry-ft-2'));

    const banner = await screen.findByTestId('fallout-action-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('fallout-action-error-reason')).toHaveTextContent('Conflict');
    expect(within(banner).getByTestId('fallout-action-error-message')).toHaveTextContent(
      'The task is already resolved.',
    );
    expect(within(banner).getByTestId('fallout-action-error-correlation-id')).toHaveTextContent(
      'corr-4',
    );

    const post = rendered.calls.find((call) => call.method === 'POST');
    expect(post?.path).toBe('/falloutTask/{id}/actions');
    expect(post?.pathParams).toEqual({ id: 'ft-2' });
    expect(post?.body).toEqual({ action: 'retry' });
    expect(post?.headers?.['Idempotency-Key']).toMatch(UUID_RE);

    await waitFor(() => expect(screen.queryByTestId('fallout-action-dialog-retry-ft-2')).not.toBeInTheDocument());
    await waitFor(() => expect(taskGets).toBeGreaterThanOrEqual(2));
    await waitFor(() => expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument());
    expect(screen.getByTestId('fallout-row-ft-4')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-action-error')).toBeInTheDocument();

    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Action banner survives a refresh that empties the global queue (F-1)       */
/* -------------------------------------------------------------------------- */

describe('studio__fallout_queue_screen__refusal_banner_kept_when_queue_empties', () => {
  it('a 409 on the last open task refreshes to fallout-empty while the refusal banner stays visible', async () => {
    const user = userEvent.setup();
    let taskGets = 0;
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: {
        GET: async (path, query) => {
          if (path === '/falloutTask') {
            taskGets += 1;
            return taskGets === 1 ? responseWithTotal([FT2], 1) : responseWithTotal([], 0);
          }
          if (path === '/job') {
            const planId = typeof query?.planId === 'string' ? query.planId : '';
            return { data: jobsForPlan(planId) };
          }
          return { data: [] };
        },
        POST: async () => ({
          error: {
            status: 409,
            code: 'Conflict',
            reason: 'Conflict',
            message: 'The task is already resolved.',
            correlationId: 'corr-4',
          },
        }),
      },
    });

    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security'),
    );

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-retry-ft-2'));

    // Wait for the onSettled invalidation refetch to settle to the empty queue.
    expect(await screen.findByTestId('fallout-empty')).toBeInTheDocument();
    await waitFor(() => expect(taskGets).toBeGreaterThanOrEqual(2));
    expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument();

    // The refusal banner stays alongside the empty state with reason and correlation id.
    const banner = screen.getByTestId('fallout-action-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('fallout-action-error-reason')).toHaveTextContent('Conflict');
    expect(within(banner).getByTestId('fallout-action-error-message')).toHaveTextContent(
      'The task is already resolved.',
    );
    expect(within(banner).getByTestId('fallout-action-error-correlation-id')).toHaveTextContent(
      'corr-4',
    );

    const post = rendered.calls.find((call) => call.method === 'POST');
    expect(post?.path).toBe('/falloutTask/{id}/actions');
    expect(post?.pathParams).toEqual({ id: 'ft-2' });
    expect(post?.body).toEqual({ action: 'retry' });
    expect(post?.headers?.['Idempotency-Key']).toMatch(UUID_RE);

    rendered.unmount();
  });
});

describe('studio__fallout_queue_screen__status_banner_kept_when_queue_empties', () => {
  it('a 200 on the last open task refreshes to fallout-empty while fallout-action-status stays visible', async () => {
    const user = userEvent.setup();
    let taskGets = 0;
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: {
        GET: async (path, query) => {
          if (path === '/falloutTask') {
            taskGets += 1;
            return taskGets === 1 ? responseWithTotal([FT2], 1) : responseWithTotal([], 0);
          }
          if (path === '/job') {
            const planId = typeof query?.planId === 'string' ? query.planId : '';
            return { data: jobsForPlan(planId) };
          }
          return { data: [] };
        },
        POST: async () => ({
          data: falloutTaskFixture({ id: 'ft-2', state: 'resolved', lastAction: 'retry' }),
        }),
      },
    });

    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security'),
    );

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-retry-ft-2'));

    expect(await screen.findByTestId('fallout-empty')).toBeInTheDocument();
    await waitFor(() => expect(taskGets).toBeGreaterThanOrEqual(2));
    expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument();

    const status = screen.getByTestId('fallout-action-status');
    expect(status).toHaveAttribute('role', 'status');
    expect(status).toHaveTextContent('Action applied — the projection is refreshing.');
    expect(screen.queryByTestId('fallout-action-error')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Footer note                                                                */
/* -------------------------------------------------------------------------- */

describe('studio__fallout_queue_screen__footer_note', () => {
  it('shows the first-100 footer note only when X-Total-Count exceeds the returned rows', async () => {
    const capped = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: queueClients([FT2, FT4], 150),
    });
    await screen.findByTestId('fallout-row-ft-2');
    expect(
      screen.getByText(/Showing the first 100 of 150 open fallout tasks\./),
    ).toBeInTheDocument();
    capped.unmount();

    const complete = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: queueClients([FT2, FT4], 2),
    });
    await screen.findByTestId('fallout-row-ft-2');
    expect(screen.queryByText(/Showing the first 100/)).not.toBeInTheDocument();
    complete.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Accessibility (axe, WCAG 2.2 AA)                                           */
/* -------------------------------------------------------------------------- */

describe('studio__fallout_queue_screen__accessibility', () => {
  it('is axe-clean with the global queue loaded', async () => {
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: queueClients([FT2, FT4]),
    });
    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-4')).toHaveTextContent('Design connectivity'),
    );
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with a confirmation dialog open', async () => {
    const user = userEvent.setup();
    const rendered = renderStudioProviders(<FalloutQueueScreen />, {
      endpoint: null,
      clients: queueClients([FT2, FT4]),
    });
    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() =>
      expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security'),
    );

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await screen.findByTestId('fallout-action-dialog-retry-ft-2');
    await expectNoViolations(document.body);
    rendered.unmount();
  });
});
