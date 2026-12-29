/**
 * Studio order-operations TanStack Query hooks over the generated orchestration
 * client (design › UI › Queries, cache keys and fallback; LLD-D3; threat-model
 * S1, T1, T2, D1).
 *
 * Reads go only to the event-fed projection operations (`processFlow`, `job`,
 * `orderStatus`, `falloutTask`) through `useApi().orchestration` with
 * `params` only — never a hand-built URL and never an execution-history read.
 * Every query carries the ≤ 30 s fallback poll (`FALLBACK_POLL_MS`); live
 * events only invalidate these keys (`lib/events/invalidation.ts`), and the
 * projection re-read is authoritative.
 *
 * Error contract: only `retrieveOrderStatus` and `retrieveProcessFlow` treat
 * 404 as an absent projection (`data: null`). Every other failure rethrows the
 * `ApiError` unchanged so the views can render its status, TMF `reason` and
 * correlation id.
 *
 * List hooks keep `data` as the projection rows in API order and additionally
 * surface `totalCount` from the raw `X-Total-Count` response header for the
 * "Showing the first 100 …" footer note.
 */
import { useMutation, useQueries, useQuery, useQueryClient, type UseQueryResult } from '@tanstack/react-query';
import type { components as OrchestrationComponents } from '@galaxy/api-clients/generated/orchestration';
import { FALLBACK_POLL_MS } from '@galaxy/ui-kit';
import { useApi } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';

export type OrderPlan = OrchestrationComponents['schemas']['ProcessFlow'];
export type PlanJob = OrchestrationComponents['schemas']['Job'];
export type OrderStatusProjection = OrchestrationComponents['schemas']['OrderStatus'];
export type FalloutTaskProjection = OrchestrationComponents['schemas']['FalloutTask'];

/** The fallout actions this slice offers (no `cancel` — Fallout command rules). */
export type FalloutActionName = 'retry' | 'skip' | 'compensate';

/** Internal query payload; the hook result exposes the rows plus `totalCount`. */
interface ListPayload<T> {
  items: T[];
  totalCount: number | null;
}

export type ProjectionListResult<T> = Pick<
  UseQueryResult<T[]>,
  | 'status'
  | 'fetchStatus'
  | 'isPending'
  | 'isLoading'
  | 'isSuccess'
  | 'isError'
  | 'isFetching'
  | 'isRefetching'
  | 'isStale'
> & {
  /** Projection rows in the API's order; undefined while pending, `[]` once settled empty. */
  data: T[] | undefined;
  /** Raw `X-Total-Count` response header, or null when the response omitted it. */
  totalCount: number | null;
  /** Failure (`ApiError` rethrown unchanged) or null. */
  error: Error | null;
  /** Refetch this projection (Retry). */
  refetch: () => Promise<void>;
};

/** Re-throw the ApiError so the UI renders the SERVER's TMF message verbatim. */
function throwIfError(error: unknown): void {
  if (error instanceof ApiError) throw error;
}

/** Raw `X-Total-Count` header → number, or null when absent/malformed. */
function readTotalCount(response: Response | undefined): number | null {
  const raw = response?.headers.get('X-Total-Count');
  if (raw === null || raw === undefined || raw.trim() === '') return null;
  const parsed = Number.parseInt(raw, 10);
  return Number.isInteger(parsed) && parsed >= 0 ? parsed : null;
}

/** Map a list query result to rows + header total without losing query state. */
function toListResult<T>(query: UseQueryResult<ListPayload<T>>): ProjectionListResult<T> {
  return {
    data: query.data?.items,
    totalCount: query.data?.totalCount ?? null,
    status: query.status,
    fetchStatus: query.fetchStatus,
    isPending: query.isPending,
    isLoading: query.isLoading,
    isSuccess: query.isSuccess,
    isError: query.isError,
    isFetching: query.isFetching,
    isRefetching: query.isRefetching,
    isStale: query.isStale,
    error: query.error,
    refetch: async () => {
      await query.refetch();
    },
  };
}

/* -------------------------------------------------------------------------- */
/* Reads                                                                      */
/* -------------------------------------------------------------------------- */

/** Plan-projection list on the orders screen (`GET /processFlow`, limit 100). */
export function useOrderPlans(): ProjectionListResult<OrderPlan> {
  const client = useApi().orchestration;
  const query = useQuery({
    queryKey: ['orderPlans'],
    queryFn: async (): Promise<ListPayload<OrderPlan>> => {
      const res = await client.GET('/processFlow', { params: { query: { limit: 100 } } });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listProcessFlow failed');
      }
      return { items: res.data ?? [], totalCount: readTotalCount(res.response) };
    },
    refetchInterval: FALLBACK_POLL_MS,
  });
  return toListResult(query);
}

/** A plan lookup by product order (`GET /processFlow?orderId=…`, limit 10). */
export function useOrderPlanLookup(orderId: string): ProjectionListResult<OrderPlan> {
  const client = useApi().orchestration;
  const query = useQuery({
    queryKey: ['orderPlans', 'order', orderId],
    queryFn: async (): Promise<ListPayload<OrderPlan>> => {
      const res = await client.GET('/processFlow', { params: { query: { orderId, limit: 10 } } });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listProcessFlow failed');
      }
      return { items: res.data ?? [], totalCount: readTotalCount(res.response) };
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(orderId),
  });
  return toListResult(query);
}

/**
 * The order-status roll-up (`GET /orderStatus/{orderId}`). A 404 means the
 * projection does not exist yet: resolved as `data: null`, not an error.
 */
export function useOrderStatus(orderId: string): UseQueryResult<OrderStatusProjection | null> {
  const client = useApi().orchestration;
  return useQuery({
    queryKey: ['orderStatus', orderId],
    queryFn: async (): Promise<OrderStatusProjection | null> => {
      try {
        const res = await client.GET('/orderStatus/{orderId}', { params: { path: { orderId } } });
        if (res.error) {
          throwIfError(res.error);
          throw new Error('retrieveOrderStatus failed');
        }
        return res.data ?? null;
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) return null;
        throw error;
      }
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(orderId),
  });
}

/**
 * One plan with its embedded `job[]` (`GET /processFlow/{id}`). A 404 means
 * the plan does not exist: resolved as `data: null`, not an error.
 */
export function useOrderPlan(planId: string): UseQueryResult<OrderPlan | null> {
  const client = useApi().orchestration;
  return useQuery({
    queryKey: ['orderPlan', planId],
    queryFn: async (): Promise<OrderPlan | null> => {
      try {
        const res = await client.GET('/processFlow/{id}', { params: { path: { id: planId } } });
        if (res.error) {
          throwIfError(res.error);
          throw new Error('retrieveProcessFlow failed');
        }
        return res.data ?? null;
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) return null;
        throw error;
      }
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(planId),
  });
}

/**
 * Open fallout tasks (`GET /falloutTask?state=open`, limit 100) — global route
 * (`orderId` omitted) and order-scoped panel (`orderId` given).
 */
export function useOpenFalloutTasks(orderId?: string): ProjectionListResult<FalloutTaskProjection> {
  const client = useApi().orchestration;
  const query = useQuery({
    queryKey: orderId ? ['falloutTasks', 'open', orderId] : ['falloutTasks', 'open'],
    queryFn: async (): Promise<ListPayload<FalloutTaskProjection>> => {
      const res = await client.GET('/falloutTask', {
        params: {
          query: { state: 'open', limit: 100, ...(orderId ? { orderId } : {}) },
        },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listFalloutTask failed');
      }
      return { items: res.data ?? [], totalCount: readTotalCount(res.response) };
    },
    refetchInterval: FALLBACK_POLL_MS,
  });
  return toListResult(query);
}

/* -------------------------------------------------------------------------- */
/* Jobs by plan (global fallout queue step names and PONR)                    */
/* -------------------------------------------------------------------------- */

export interface JobsByPlanResult {
  /** Every plan item of the requested plans, keyed by job id. */
  jobs: Map<string, PlanJob>;
  /** True while any plan's job query is still pending. */
  isPending: boolean;
  /** True when at least one plan's job query failed. */
  isError: boolean;
  /** First failure across the plan queries (`ApiError` rethrown unchanged), or null. */
  error: Error | null;
  /** Refetch every failed plan query (Retry). */
  refetch: () => Promise<void>;
}

interface JobQueryResultLike {
  data?: PlanJob[];
  error: Error | null;
  isPending: boolean;
  isError: boolean;
  refetch: () => Promise<unknown>;
}

function combineJobsByPlan(results: readonly JobQueryResultLike[]): JobsByPlanResult {
  const jobs = new Map<string, PlanJob>();
  for (const result of results) {
    for (const job of result.data ?? []) jobs.set(job.id, job);
  }
  const failed = results.filter((result) => result.isError);
  return {
    jobs,
    isPending: results.some((result) => result.isPending),
    isError: failed.length > 0,
    error: failed.length > 0 ? (failed[0]?.error ?? null) : null,
    refetch: async () => {
      await Promise.all(failed.map((result) => result.refetch()));
    },
  };
}

/** Plan items per distinct plan (`GET /job?planId=…`, limit 100) as a Map. */
export function useJobsByPlan(planIds: readonly string[]): JobsByPlanResult {
  const client = useApi().orchestration;
  const distinctPlanIds = Array.from(new Set(planIds.filter((planId) => planId.length > 0)));
  return useQueries({
    queries: distinctPlanIds.map((planId) => ({
      queryKey: ['planJobs', planId],
      queryFn: async (): Promise<PlanJob[]> => {
        const res = await client.GET('/job', { params: { query: { planId, limit: 100 } } });
        if (res.error) {
          throwIfError(res.error);
          throw new Error('listJob failed');
        }
        return res.data ?? [];
      },
      refetchInterval: FALLBACK_POLL_MS,
    })),
    combine: combineJobsByPlan,
  });
}

/* -------------------------------------------------------------------------- */
/* Fallout action command                                                     */
/* -------------------------------------------------------------------------- */

export interface ActOnFalloutTaskVariables {
  taskId: string;
  action: FalloutActionName;
  /** One `Idempotency-Key` per confirmation dialog instance. */
  key: string;
  orderId?: string;
  planId?: string;
}

/**
 * `POST /falloutTask/{id}/actions` with body `{ action }` and the confirmation
 * dialog's `Idempotency-Key`. On settle (success or refusal) invalidate the
 * fallout queues (prefix) plus the known order status / plan / plan-jobs keys.
 */
export function useActOnFalloutTask() {
  const client = useApi().orchestration;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['actOnFalloutTask'],
    mutationFn: async (variables: ActOnFalloutTaskVariables): Promise<FalloutTaskProjection> => {
      const { data, error } = await client.POST('/falloutTask/{id}/actions', {
        params: {
          path: { id: variables.taskId },
          header: { 'Idempotency-Key': variables.key },
        },
        body: { action: variables.action },
      });
      if (error) {
        throwIfError(error);
        throw new Error('actOnFalloutTask failed');
      }
      return data as FalloutTaskProjection;
    },
    onSettled: (_data, _error, variables) => {
      void queryClient.invalidateQueries({ queryKey: ['falloutTasks'] });
      if (variables.orderId) {
        void queryClient.invalidateQueries({ queryKey: ['orderStatus', variables.orderId] });
      }
      if (variables.planId) {
        void queryClient.invalidateQueries({ queryKey: ['orderPlan', variables.planId] });
        void queryClient.invalidateQueries({ queryKey: ['planJobs', variables.planId] });
      }
    },
  });
}
