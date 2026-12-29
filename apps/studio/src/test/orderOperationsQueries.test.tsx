/**
 * Task 2.3 — Studio order-operations TanStack Query hooks over the generated
 * orchestration client (design › UI › Queries, cache keys and fallback;
 * threat-model S1, T1, T2, D1).
 *
 * Verifies:
 * - every hook calls its generated operation through `params` only with the
 *   exact query/path (`limit` 100, lookup `limit` 10, `orderId`/`planId`
 *   filters), preserves projection order and surfaces `X-Total-Count`;
 * - every read carries the ≤ 30 s fallback poll (`FALLBACK_POLL_MS`);
 * - 404 ⇒ `data: null` only for `retrieveOrderStatus` and `retrieveProcessFlow`;
 * - 403/503 `ApiError`s are rethrown unchanged (status, reason, correlation id);
 * - `useJobsByPlan` queries each distinct plan once and combines the jobs into
 *   a `Map<jobId, Job>`;
 * - `useActOnFalloutTask` posts `{ action }` with the `Idempotency-Key` header
 *   and, on settle, invalidates the fallout queue plus the known order/plan
 *   keys; and
 * - no execution-history path is ever called.
 */
import type { ReactElement } from 'react';
import type { QueryClient } from '@tanstack/react-query';
import { waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { FALLBACK_POLL_MS } from '@galaxy/ui-kit';
import { ApiError } from '@/lib/api/errors';
import {
  falloutTaskFixture,
  jobFixture,
  orderStatusFixture,
  processFlowFixture,
  type FakeCall,
  type FakeClientOptions,
} from './helpers';
import { renderStudioProviders } from './studioRender';
import {
  useActOnFalloutTask,
  useJobsByPlan,
  useOpenFalloutTasks,
  useOrderPlan,
  useOrderPlanLookup,
  useOrderPlans,
  useOrderStatus,
  type FalloutTaskProjection,
  type JobsByPlanResult,
  type OrderPlan,
  type ProjectionListResult,
} from '@/features/order-operations/queries';

type TmfErrorResult = { error: Record<string, unknown> };

/** A TMF-shaped error result; the fake client throws it as an `ApiError`. */
function tmfError(status: number, reason: string, correlationId: string): TmfErrorResult {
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
function responseWithTotal<T>(data: T[], total: number | null): { data: T[]; response: Response } {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  if (total !== null) headers.set('X-Total-Count', String(total));
  return { data, response: new Response(null, { status: 200, headers }) };
}

/* -------------------------------------------------------------------------- */
/* Probes — one component per hook, capturing its latest result during render. */
/* -------------------------------------------------------------------------- */

function PlansProbe({ capture }: { capture: (result: ProjectionListResult<OrderPlan>) => void }) {
  capture(useOrderPlans());
  return null;
}

function PlanLookupProbe({
  orderId,
  capture,
}: {
  orderId: string;
  capture: (result: ProjectionListResult<OrderPlan>) => void;
}) {
  capture(useOrderPlanLookup(orderId));
  return null;
}

function OrderStatusProbe({
  orderId,
  capture,
}: {
  orderId: string;
  capture: (result: ReturnType<typeof useOrderStatus>) => void;
}) {
  capture(useOrderStatus(orderId));
  return null;
}

function OrderPlanProbe({
  planId,
  capture,
}: {
  planId: string;
  capture: (result: ReturnType<typeof useOrderPlan>) => void;
}) {
  capture(useOrderPlan(planId));
  return null;
}

function FalloutTasksProbe({
  orderId,
  capture,
}: {
  orderId?: string;
  capture: (result: ProjectionListResult<FalloutTaskProjection>) => void;
}) {
  capture(useOpenFalloutTasks(orderId));
  return null;
}

function JobsByPlanProbe({
  planIds,
  capture,
}: {
  planIds: readonly string[];
  capture: (result: JobsByPlanResult) => void;
}) {
  capture(useJobsByPlan(planIds));
  return null;
}

function FalloutActionProbe({
  capture,
}: {
  capture: (result: ReturnType<typeof useActOnFalloutTask>) => void;
}) {
  capture(useActOnFalloutTask());
  return null;
}

function AllReadsProbe() {
  useOrderPlans();
  useOrderPlanLookup('po-1');
  useOrderStatus('po-1');
  useOrderPlan('plan-po-1');
  useOpenFalloutTasks();
  useJobsByPlan(['plan-po-1']);
  return null;
}

interface CapturedHandle<T> {
  latest: () => T | undefined;
  calls: FakeCall[];
  queryClient: QueryClient;
}

function renderCaptured<T>(
  element: (capture: (value: T) => void) => ReactElement,
  clients: FakeClientOptions = {},
): CapturedHandle<T> {
  let latest: T | undefined;
  const rendered = renderStudioProviders(element((value) => {
    latest = value;
  }), { endpoint: null, clients });
  return { latest: () => latest, calls: rendered.calls, queryClient: rendered.queryClient };
}

/* -------------------------------------------------------------------------- */
/* Assertion helpers                                                           */
/* -------------------------------------------------------------------------- */

function expectFallbackPoll(queryClient: QueryClient, queryKey: readonly unknown[]): void {
  const query = queryClient.getQueryCache().find({ queryKey, exact: true });
  expect(query).toBeDefined();
  const poll = query?.observers[0]?.options.refetchInterval;
  expect(poll).toBe(FALLBACK_POLL_MS);
  expect(poll).toBeGreaterThanOrEqual(30_000);
}

function expectKeys(actual: readonly unknown[], expected: readonly unknown[]): void {
  const normalize = (keys: readonly unknown[]) => keys.map((key) => JSON.stringify(key)).sort();
  expect(normalize([...actual])).toEqual(normalize([...expected]));
}

function invalidatedQueryKeys(calls: readonly unknown[][]): unknown[] {
  return calls.map((call) => (call[0] as { queryKey?: unknown } | undefined)?.queryKey);
}

function asApiError(error: unknown): ApiError {
  expect(error).toBeInstanceOf(ApiError);
  if (!(error instanceof ApiError)) throw new Error('expected an ApiError');
  return error;
}

/* -------------------------------------------------------------------------- */
/* Fixtures                                                                   */
/* -------------------------------------------------------------------------- */

const PO1_PLAN = processFlowFixture({ id: 'plan-po-1', productOrderId: 'po-1' });
const PO2_PLAN = processFlowFixture({ id: 'plan-po-2', productOrderId: 'po-2' });
const STATUS_PO1 = orderStatusFixture();
const FT2 = falloutTaskFixture({ id: 'ft-2' });
const FT4 = falloutTaskFixture({ id: 'ft-4' });

/* -------------------------------------------------------------------------- */
/* Fallback poll bound                                                        */
/* -------------------------------------------------------------------------- */

describe('studio__order_operations_queries__fallback_poll', () => {
  it('uses the 30 s fallback poll constant and never polls faster', () => {
    expect(FALLBACK_POLL_MS).toBe(30_000);
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });
});

/* -------------------------------------------------------------------------- */
/* useOrderPlans                                                              */
/* -------------------------------------------------------------------------- */

describe('studio__order_operations_queries__order_plans_list', () => {
  it('lists processFlow with limit 100, preserves projection order and surfaces X-Total-Count', async () => {
    const handle = renderCaptured<ProjectionListResult<OrderPlan>>(
      (capture) => <PlansProbe capture={capture} />,
      { GET: async () => responseWithTotal([PO1_PLAN, PO2_PLAN], 150) },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    const result = handle.latest();

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe('/processFlow');
    expect(handle.calls[0]?.query).toEqual({ limit: 100 });
    expect(handle.calls[0]?.pathParams).toBeUndefined();

    expect(result?.data?.map((plan) => plan.id)).toEqual(['plan-po-1', 'plan-po-2']);
    expect(result?.totalCount).toBe(150);
    expect(result?.data?.length).toBe(2);
    expect(result?.totalCount).toBeGreaterThan(result?.data?.length ?? 0);

    const query = handle.queryClient.getQueryCache().find({ queryKey: ['orderPlans'], exact: true });
    expect(query?.queryKey).toEqual(['orderPlans']);
    expectFallbackPoll(handle.queryClient, ['orderPlans']);
  });

  it('reports totalCount null when the response omits X-Total-Count', async () => {
    const handle = renderCaptured<ProjectionListResult<OrderPlan>>(
      (capture) => <PlansProbe capture={capture} />,
      { GET: async () => ({ data: [PO1_PLAN] }) },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    expect(handle.latest()?.data).toEqual([PO1_PLAN]);
    expect(handle.latest()?.totalCount).toBeNull();
  });

  it('rethrows a 404 ApiError (404 ⇒ null only for retrieveOrderStatus/retrieveProcessFlow)', async () => {
    const handle = renderCaptured<ProjectionListResult<OrderPlan>>(
      (capture) => <PlansProbe capture={capture} />,
      { GET: async () => tmfError(404, 'NotFound', 'corr-404') },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = asApiError(handle.latest()?.error);
    expect(error.status).toBe(404);
    expect(error.reason).toBe('NotFound');
    expect(error.parsed.correlationId).toBe('corr-404');
    expect(handle.latest()?.data).toBeUndefined();
  });

  it('rethrows a 403 ApiError unchanged with its correlation id', async () => {
    const handle = renderCaptured<ProjectionListResult<OrderPlan>>(
      (capture) => <PlansProbe capture={capture} />,
      { GET: async () => tmfError(403, 'Forbidden', 'corr-3') },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = asApiError(handle.latest()?.error);
    expect(error.status).toBe(403);
    expect(error.reason).toBe('Forbidden');
    expect(error.parsed.correlationId).toBe('corr-3');
    expect(error.isAccessRefused).toBe(true);
  });
});

/* -------------------------------------------------------------------------- */
/* useOrderPlanLookup                                                         */
/* -------------------------------------------------------------------------- */

describe('studio__order_operations_queries__order_plan_lookup', () => {
  it('filtered listProcessFlow by orderId with limit 10', async () => {
    const handle = renderCaptured<ProjectionListResult<OrderPlan>>(
      (capture) => <PlanLookupProbe orderId="po-1" capture={capture} />,
      { GET: async () => responseWithTotal([PO1_PLAN], 1) },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe('/processFlow');
    expect(handle.calls[0]?.query).toEqual({ orderId: 'po-1', limit: 10 });
    expect(handle.calls[0]?.pathParams).toBeUndefined();
    expect(handle.latest()?.data?.map((plan) => plan.id)).toEqual(['plan-po-1']);
    expect(handle.latest()?.totalCount).toBe(1);

    const query = handle.queryClient.getQueryCache().find({
      queryKey: ['orderPlans', 'order', 'po-1'],
      exact: true,
    });
    expect(query?.queryKey).toEqual(['orderPlans', 'order', 'po-1']);
    expectFallbackPoll(handle.queryClient, ['orderPlans', 'order', 'po-1']);
  });

  it('is disabled without an orderId and issues no request', async () => {
    const handle = renderCaptured<ProjectionListResult<OrderPlan>>(
      (capture) => <PlanLookupProbe orderId="" capture={capture} />,
      { GET: async () => responseWithTotal([PO1_PLAN], 1) },
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.isPending).toBe(true);
  });

  it('rethrows a 403 ApiError unchanged with its correlation id', async () => {
    const handle = renderCaptured<ProjectionListResult<OrderPlan>>(
      (capture) => <PlanLookupProbe orderId="po-1" capture={capture} />,
      { GET: async () => tmfError(403, 'Forbidden', 'corr-3') },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = asApiError(handle.latest()?.error);
    expect(error.status).toBe(403);
    expect(error.reason).toBe('Forbidden');
    expect(error.parsed.correlationId).toBe('corr-3');
  });
});

/* -------------------------------------------------------------------------- */
/* useOrderStatus                                                             */
/* -------------------------------------------------------------------------- */

describe('studio__order_operations_queries__order_status', () => {
  it('reads orderStatus by orderId path param', async () => {
    const handle = renderCaptured<ReturnType<typeof useOrderStatus>>(
      (capture) => <OrderStatusProbe orderId="po-1" capture={capture} />,
      { GET: async () => ({ data: STATUS_PO1 }) },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe('/orderStatus/{orderId}');
    expect(handle.calls[0]?.pathParams).toEqual({ orderId: 'po-1' });
    expect(handle.calls[0]?.query).toBeUndefined();
    expect(handle.latest()?.data).toEqual(STATUS_PO1);

    const query = handle.queryClient.getQueryCache().find({ queryKey: ['orderStatus', 'po-1'], exact: true });
    expect(query?.queryKey).toEqual(['orderStatus', 'po-1']);
    expectFallbackPoll(handle.queryClient, ['orderStatus', 'po-1']);
  });

  it('treats 404 as data null, not an error', async () => {
    const handle = renderCaptured<ReturnType<typeof useOrderStatus>>(
      (capture) => <OrderStatusProbe orderId="po-1" capture={capture} />,
      { GET: async () => tmfError(404, 'NotFound', 'corr-404') },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    expect(handle.latest()?.data).toBeNull();
    expect(handle.latest()?.error).toBeNull();
    expect(handle.latest()?.isError).toBe(false);
  });

  it('rethrows a 503 ApiError unchanged with its correlation id', async () => {
    const handle = renderCaptured<ReturnType<typeof useOrderStatus>>(
      (capture) => <OrderStatusProbe orderId="po-1" capture={capture} />,
      { GET: async () => tmfError(503, 'ServiceUnavailable', 'corr-9') },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = asApiError(handle.latest()?.error);
    expect(error.status).toBe(503);
    expect(error.reason).toBe('ServiceUnavailable');
    expect(error.parsed.correlationId).toBe('corr-9');
  });

  it('is disabled without an orderId and issues no request', async () => {
    const handle = renderCaptured<ReturnType<typeof useOrderStatus>>(
      (capture) => <OrderStatusProbe orderId="" capture={capture} />,
      { GET: async () => ({ data: STATUS_PO1 }) },
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
  });
});

/* -------------------------------------------------------------------------- */
/* useOrderPlan                                                               */
/* -------------------------------------------------------------------------- */

describe('studio__order_operations_queries__order_plan', () => {
  it('reads processFlow by planId path param', async () => {
    const handle = renderCaptured<ReturnType<typeof useOrderPlan>>(
      (capture) => <OrderPlanProbe planId="plan-po-1" capture={capture} />,
      { GET: async () => ({ data: PO1_PLAN }) },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe('/processFlow/{id}');
    expect(handle.calls[0]?.pathParams).toEqual({ id: 'plan-po-1' });
    expect(handle.calls[0]?.query).toBeUndefined();
    expect(handle.latest()?.data).toEqual(PO1_PLAN);

    const query = handle.queryClient.getQueryCache().find({ queryKey: ['orderPlan', 'plan-po-1'], exact: true });
    expect(query?.queryKey).toEqual(['orderPlan', 'plan-po-1']);
    expectFallbackPoll(handle.queryClient, ['orderPlan', 'plan-po-1']);
  });

  it('treats 404 as data null, not an error', async () => {
    const handle = renderCaptured<ReturnType<typeof useOrderPlan>>(
      (capture) => <OrderPlanProbe planId="plan-po-1" capture={capture} />,
      { GET: async () => tmfError(404, 'NotFound', 'corr-404') },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    expect(handle.latest()?.data).toBeNull();
    expect(handle.latest()?.error).toBeNull();
    expect(handle.latest()?.isError).toBe(false);
  });

  it('rethrows a 403 ApiError unchanged with its correlation id', async () => {
    const handle = renderCaptured<ReturnType<typeof useOrderPlan>>(
      (capture) => <OrderPlanProbe planId="plan-po-1" capture={capture} />,
      { GET: async () => tmfError(403, 'Forbidden', 'corr-3') },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = asApiError(handle.latest()?.error);
    expect(error.status).toBe(403);
    expect(error.reason).toBe('Forbidden');
    expect(error.parsed.correlationId).toBe('corr-3');
  });

  it('is disabled without a planId and issues no request', async () => {
    const handle = renderCaptured<ReturnType<typeof useOrderPlan>>(
      (capture) => <OrderPlanProbe planId="" capture={capture} />,
      { GET: async () => ({ data: PO1_PLAN }) },
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
  });
});

/* -------------------------------------------------------------------------- */
/* useOpenFalloutTasks                                                        */
/* -------------------------------------------------------------------------- */

describe('studio__order_operations_queries__open_fallout_tasks', () => {
  it('reads the global open queue with state open and limit 100', async () => {
    const handle = renderCaptured<ProjectionListResult<FalloutTaskProjection>>(
      (capture) => <FalloutTasksProbe capture={capture} />,
      { GET: async () => responseWithTotal([FT2, FT4], 130) },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe('/falloutTask');
    expect(handle.calls[0]?.query).toEqual({ state: 'open', limit: 100 });
    expect(handle.calls[0]?.pathParams).toBeUndefined();
    expect(handle.latest()?.data?.map((task) => task.id)).toEqual(['ft-2', 'ft-4']);
    expect(handle.latest()?.totalCount).toBe(130);

    const query = handle.queryClient.getQueryCache().find({ queryKey: ['falloutTasks', 'open'], exact: true });
    expect(query?.queryKey).toEqual(['falloutTasks', 'open']);
    expectFallbackPoll(handle.queryClient, ['falloutTasks', 'open']);
  });

  it('adds the orderId filter and the order-scoped key when an orderId is given', async () => {
    const handle = renderCaptured<ProjectionListResult<FalloutTaskProjection>>(
      (capture) => <FalloutTasksProbe orderId="po-1" capture={capture} />,
      { GET: async () => responseWithTotal([FT2], 1) },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.path).toBe('/falloutTask');
    expect(handle.calls[0]?.query).toEqual({ state: 'open', limit: 100, orderId: 'po-1' });
    expect(handle.latest()?.data?.map((task) => task.id)).toEqual(['ft-2']);

    const query = handle.queryClient.getQueryCache().find({
      queryKey: ['falloutTasks', 'open', 'po-1'],
      exact: true,
    });
    expect(query?.queryKey).toEqual(['falloutTasks', 'open', 'po-1']);
    expectFallbackPoll(handle.queryClient, ['falloutTasks', 'open', 'po-1']);
  });

  it('rethrows a 503 ApiError unchanged with its correlation id', async () => {
    const handle = renderCaptured<ProjectionListResult<FalloutTaskProjection>>(
      (capture) => <FalloutTasksProbe capture={capture} />,
      { GET: async () => tmfError(503, 'ServiceUnavailable', 'corr-9') },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = asApiError(handle.latest()?.error);
    expect(error.status).toBe(503);
    expect(error.reason).toBe('ServiceUnavailable');
    expect(error.parsed.correlationId).toBe('corr-9');
  });
});

/* -------------------------------------------------------------------------- */
/* useJobsByPlan                                                              */
/* -------------------------------------------------------------------------- */

describe('studio__order_operations_queries__jobs_by_plan', () => {
  const jobsByPlan: Record<string, ReturnType<typeof jobFixture>[]> = {
    'plan-po-1': [jobFixture({ id: 'pi-2' }), jobFixture({ id: 'pi-3' })],
    'plan-po-2': [jobFixture({ id: 'pi-4' }), jobFixture({ id: 'pi-6' })],
  };

  it('lists jobs once per distinct plan with planId and limit 100 and combines them into a Map', async () => {
    const handle = renderCaptured<JobsByPlanResult>(
      (capture) => <JobsByPlanProbe planIds={['plan-po-1', 'plan-po-1', 'plan-po-2']} capture={capture} />,
      {
        GET: async (_path, query) => {
          const planId = typeof query?.planId === 'string' ? query.planId : '';
          return { data: jobsByPlan[planId] ?? [] };
        },
      },
    );

    await waitFor(() => expect(handle.latest()?.isPending).toBe(false));
    const result = handle.latest();

    expect(handle.calls).toHaveLength(2);
    for (const call of handle.calls) {
      expect(call.method).toBe('GET');
      expect(call.path).toBe('/job');
      expect(call.query).toEqual({ planId: call.query?.planId, limit: 100 });
    }
    expect(handle.calls.map((call) => call.query?.planId).sort()).toEqual(['plan-po-1', 'plan-po-2']);
    expect(handle.calls[0]?.query).toEqual({ planId: 'plan-po-1', limit: 100 });
    expect(handle.calls[1]?.query).toEqual({ planId: 'plan-po-2', limit: 100 });

    expect(result?.isError).toBe(false);
    expect(result?.error).toBeNull();
    expect(result?.isPending).toBe(false);
    expect(result?.jobs).toBeInstanceOf(Map);
    expect(Array.from(result?.jobs.keys() ?? []).sort()).toEqual(['pi-2', 'pi-3', 'pi-4', 'pi-6']);
    expect(result?.jobs.get('pi-2')?.stepName).toBe('Activate security');
    expect(result?.jobs.get('pi-2')?.ponr).toBe(true);
    expect(result?.jobs.get('pi-6')?.pastPONR).toBe(true);
    expect(result?.jobs.get('pi-4')?.processFlowId).toBe('plan-po-2');

    expectFallbackPoll(handle.queryClient, ['planJobs', 'plan-po-1']);
    expectFallbackPoll(handle.queryClient, ['planJobs', 'plan-po-2']);
  });

  it('rethrows a failing plan ApiError (503) with its correlation id and retries failed queries', async () => {
    let attempts = 0;
    const handle = renderCaptured<JobsByPlanResult>(
      (capture) => <JobsByPlanProbe planIds={['plan-po-1']} capture={capture} />,
      {
        GET: async (_path, query) => {
          attempts += 1;
          if (query?.planId === 'plan-po-1' && attempts === 1) {
            return tmfError(503, 'ServiceUnavailable', 'corr-9');
          }
          return { data: jobsByPlan['plan-po-1'] ?? [] };
        },
      },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const result = handle.latest();
    const error = asApiError(result?.error);
    expect(error.status).toBe(503);
    expect(error.reason).toBe('ServiceUnavailable');
    expect(error.parsed.correlationId).toBe('corr-9');
    expect(result?.isPending).toBe(false);
    expect(result?.jobs.size).toBe(0);

    await result?.refetch();
    await waitFor(() => expect(handle.latest()?.isError).toBe(false));
    expect(handle.latest()?.jobs.size).toBe(2);
    expect(handle.calls).toHaveLength(2);
  });

  it('issues no query for an empty plan list', async () => {
    const handle = renderCaptured<JobsByPlanResult>(
      (capture) => <JobsByPlanProbe planIds={[]} capture={capture} />,
      { GET: async () => ({ data: [] }) },
    );

    await waitFor(() => expect(handle.latest()?.isPending).toBe(false));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.jobs.size).toBe(0);
    expect(handle.latest()?.isError).toBe(false);
  });
});

/* -------------------------------------------------------------------------- */
/* useActOnFalloutTask                                                        */
/* -------------------------------------------------------------------------- */

describe('studio__order_operations_queries__fallout_action_mutation', () => {
  it('posts { action } with the Idempotency-Key header and invalidates the queue plus known order/plan keys', async () => {
    const handle = renderCaptured<ReturnType<typeof useActOnFalloutTask>>(
      (capture) => <FalloutActionProbe capture={capture} />,
      { POST: async () => ({ data: falloutTaskFixture({ id: 'ft-2', state: 'resolved', lastAction: 'retry' }) }) },
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');

    const mutation = handle.latest();
    expect(mutation).toBeDefined();
    await mutation?.mutateAsync({
      taskId: 'ft-2',
      action: 'retry',
      key: 'key-1',
      orderId: 'po-1',
      planId: 'plan-po-1',
    });

    expect(handle.queryClient.getMutationCache().find({ mutationKey: ['actOnFalloutTask'] })).toBeDefined();

    const posts = handle.calls.filter((call) => call.method === 'POST');
    expect(posts).toHaveLength(1);
    const post = posts[0];
    expect(post?.path).toBe('/falloutTask/{id}/actions');
    expect(post?.pathParams).toEqual({ id: 'ft-2' });
    expect(post?.body).toEqual({ action: 'retry' });
    expect(post?.headers).toEqual({ 'Idempotency-Key': 'key-1' });

    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(4));
    const keys = invalidatedQueryKeys(invalidateSpy.mock.calls);
    expectKeys(keys, [
      ['falloutTasks'],
      ['orderStatus', 'po-1'],
      ['orderPlan', 'plan-po-1'],
      ['planJobs', 'plan-po-1'],
    ]);
    const falloutCall = invalidateSpy.mock.calls.find(
      (call) => JSON.stringify((call[0] as { queryKey?: unknown } | undefined)?.queryKey) === JSON.stringify(['falloutTasks']),
    );
    // `['falloutTasks']` is a prefix (no `exact: true`), covering the global and every order-scoped queue.
    expect(falloutCall?.[0]).toEqual({ queryKey: ['falloutTasks'] });
  });

  it('invalidates only the fallout prefix when orderId and planId are unknown', async () => {
    const handle = renderCaptured<ReturnType<typeof useActOnFalloutTask>>(
      (capture) => <FalloutActionProbe capture={capture} />,
      { POST: async () => ({ data: falloutTaskFixture({ id: 'ft-4', state: 'resolved', lastAction: 'skip' }) }) },
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');

    const mutation = handle.latest();
    await mutation?.mutateAsync({ taskId: 'ft-4', action: 'skip', key: 'key-2' });

    const post = handle.calls.find((call) => call.method === 'POST');
    expect(post?.path).toBe('/falloutTask/{id}/actions');
    expect(post?.pathParams).toEqual({ id: 'ft-4' });
    expect(post?.body).toEqual({ action: 'skip' });
    expect(post?.headers).toEqual({ 'Idempotency-Key': 'key-2' });

    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(1));
    expect(invalidatedQueryKeys(invalidateSpy.mock.calls)).toEqual([['falloutTasks']]);
  });

  it('rethrows a 409 ApiError unchanged and still invalidates the queue and known keys on settle', async () => {
    const handle = renderCaptured<ReturnType<typeof useActOnFalloutTask>>(
      (capture) => <FalloutActionProbe capture={capture} />,
      { POST: async () => tmfError(409, 'Conflict', 'corr-4') },
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');

    const mutation = handle.latest();
    let caught: unknown;
    try {
      await mutation?.mutateAsync({
        taskId: 'ft-2',
        action: 'compensate',
        key: 'key-3',
        orderId: 'po-1',
        planId: 'plan-po-1',
      });
    } catch (error) {
      caught = error;
    }

    const apiError = asApiError(caught);
    expect(apiError.status).toBe(409);
    expect(apiError.reason).toBe('Conflict');
    expect(apiError.parsed.correlationId).toBe('corr-4');

    const post = handle.calls.find((call) => call.method === 'POST');
    expect(post?.body).toEqual({ action: 'compensate' });
    expect(post?.headers).toEqual({ 'Idempotency-Key': 'key-3' });

    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(4));
    expectKeys(invalidatedQueryKeys(invalidateSpy.mock.calls), [
      ['falloutTasks'],
      ['orderStatus', 'po-1'],
      ['orderPlan', 'plan-po-1'],
      ['planJobs', 'plan-po-1'],
    ]);
  });
});

/* -------------------------------------------------------------------------- */
/* Projection-only reads (no execution-history call)                          */
/* -------------------------------------------------------------------------- */

describe('studio__order_operations_queries__projection_reads_only', () => {
  it('calls only the projection operations and never an execution-history path', async () => {
    const rendered = renderStudioProviders(<AllReadsProbe />, {
      endpoint: null,
      clients: {
        GET: async (path, query) => {
          switch (path) {
            case '/processFlow': {
              return typeof query?.orderId === 'string'
                ? responseWithTotal([PO1_PLAN], 1)
                : responseWithTotal([PO1_PLAN, PO2_PLAN], 2);
            }
            case '/orderStatus/{orderId}':
              return { data: STATUS_PO1 };
            case '/processFlow/{id}':
              return { data: PO1_PLAN };
            case '/falloutTask':
              return responseWithTotal([FT2], 1);
            case '/job':
              return { data: [jobFixture({ id: 'pi-2' })] };
            default:
              return { data: [] };
          }
        },
      },
    });

    await waitFor(() => expect(rendered.calls).toHaveLength(6));

    const allowedPaths = new Set([
      '/processFlow',
      '/processFlow/{id}',
      '/orderStatus/{orderId}',
      '/falloutTask',
      '/job',
    ]);
    for (const call of rendered.calls) {
      expect(allowedPaths.has(call.path)).toBe(true);
      expect(call.path).not.toMatch(/execution|history/i);
    }
    expect(rendered.calls.some((call) => call.path.includes('execution'))).toBe(false);
  });
});
