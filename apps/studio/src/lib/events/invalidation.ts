/**
 * Studio live-events → TanStack Query invalidation map (design › UI › Studio
 * invalidation map; LLD-D3; threat-model S5, T4, T5, T6).
 *
 * Events are invalidation triggers only — the projection re-read is
 * authoritative, so this module never patches cached fields. Keys are derived
 * from the event's own identifiers (the `orderid` extension, the plan item
 * payload's `planId`, the plan-event `subject`), never from a wildcard prefix
 * across orders: an event of another order invalidates no key of the open
 * order, and an event without an order id invalidates nothing (the ≤ 30 s
 * fallback poll remains the backstop).
 *
 * Query-key shapes used by the Studio order-operations screens (task 2.3):
 *   ['orderPlans']                    plan-projection list
 *   ['orderPlans', 'order', orderId]  a plan lookup by order
 *   ['orderStatus', orderId]          the order-status roll-up
 *   ['orderPlan', planId]             one plan graph
 *   ['planJobs', planId]              plan items of one plan
 *   ['falloutTasks', ...]             open fallout queues (prefix for every queue)
 */
import type { QueryClient, QueryKey } from '@tanstack/react-query';
import { invalidateMappedKeys, type LiveEvent } from '@galaxy/ui-kit';

export const STUDIO_EVENT_TYPES = {
  planCreate: 'galaxy.orchestration.OrchestrationPlanCreateEvent',
  planStateChange: 'galaxy.orchestration.OrchestrationPlanStateChangeEvent',
  planItemStateChange: 'galaxy.orchestration.PlanItemStateChangeEvent',
  planItemFallout: 'galaxy.orchestration.PlanItemFalloutEvent',
  jeopardyRaised: 'galaxy.orchestration.PlanJeopardyRaisedEvent',
  jeopardyCleared: 'galaxy.orchestration.PlanJeopardyClearedEvent',
  milestoneReached: 'galaxy.orchestration.PlanMilestoneReachedEvent',
} as const;

/** Order and plan identifiers are validated before they become query-key parts. */
const IDENTIFIER_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;

type CacheReader = Pick<QueryClient, 'getQueryData'>;

function record(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function identifier(value: unknown): string | null {
  return typeof value === 'string' && IDENTIFIER_PATTERN.test(value) ? value : null;
}

/**
 * `LiveEvent.data` is the event body (`envelope.data.event`), so the plan item
 * sits at `data.planItem`. The envelope-nested `data.event.planItem` shape is
 * accepted too so either payload shape resolves the same plan id.
 */
function payloadPlanId(event: LiveEvent): string | null {
  const data = record(event.data);
  if (data === null) return null;
  const nested = record(data.event);
  const planItem = record(data.planItem) ?? (nested === null ? null : record(nested.planItem));
  return planItem === null ? null : identifier(planItem.planId);
}

function cachedPlanId(queryClient: CacheReader, orderId: string): string | null {
  const cached = record(queryClient.getQueryData(['orderStatus', orderId]));
  return cached === null ? null : identifier(cached.planId);
}

function resolvePlanId(event: LiveEvent, queryClient: CacheReader, orderId: string): string | null {
  return payloadPlanId(event) ?? cachedPlanId(queryClient, orderId);
}

/**
 * Pure mapping from one live event to the query keys it invalidates (design ›
 * UI › Studio invalidation map). Returns no keys for events without a valid
 * `orderId` and for unmapped event types.
 */
export function queryKeysForStudioEvent(event: LiveEvent, queryClient: CacheReader): QueryKey[] {
  const orderId = identifier(event.orderId);
  if (orderId === null) return [];

  const keys: QueryKey[] = [];
  const push = (...key: string[]) => keys.push(key);

  switch (event.type) {
    case STUDIO_EVENT_TYPES.planCreate: {
      push('orderPlans');
      push('orderPlans', 'order', orderId);
      push('orderStatus', orderId);
      break;
    }
    case STUDIO_EVENT_TYPES.planStateChange: {
      push('orderPlans');
      push('orderPlans', 'order', orderId);
      push('orderStatus', orderId);
      // The subject of a plan event is the plan id; only a valid id becomes a key.
      const planId = identifier(event.subject);
      if (planId !== null) push('orderPlan', planId);
      break;
    }
    case STUDIO_EVENT_TYPES.planItemStateChange:
    case STUDIO_EVENT_TYPES.planItemFallout: {
      const planId = resolvePlanId(event, queryClient, orderId);
      if (planId !== null) {
        push('orderPlan', planId);
        push('planJobs', planId);
      }
      push('orderStatus', orderId);
      // Prefix: the global queue and every order-scoped queue.
      push('falloutTasks');
      push('orderPlans', 'order', orderId);
      break;
    }
    case STUDIO_EVENT_TYPES.jeopardyRaised:
    case STUDIO_EVENT_TYPES.jeopardyCleared: {
      const planId = resolvePlanId(event, queryClient, orderId);
      if (planId !== null) push('orderPlan', planId);
      push('orderStatus', orderId);
      push('orderPlans');
      push('orderPlans', 'order', orderId);
      break;
    }
    case STUDIO_EVENT_TYPES.milestoneReached: {
      const planId = resolvePlanId(event, queryClient, orderId);
      if (planId !== null) push('orderPlan', planId);
      push('orderStatus', orderId);
      break;
    }
    default:
      // Unknown/unmapped types invalidate nothing specific; the ≤ 30 s fallback
      // poll keeps every view eventually consistent.
      break;
  }
  return keys;
}

/**
 * Apply one live event to the query cache: invalidate the mapped keys only —
 * no cache patches (the projection re-read is authoritative).
 */
export function applyStudioEventToCache(event: LiveEvent, queryClient: QueryClient): void {
  invalidateMappedKeys(queryClient, queryKeysForStudioEvent(event, queryClient));
}
