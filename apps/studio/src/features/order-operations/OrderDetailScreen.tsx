/**
 * OrderDetailScreen — Studio `/operations/orders/$orderId` (task 2.6;
 * design › UI › OrderDetailScreen / Minimal plan-graph / States and
 * data-testid conventions / Error model; LLD-D4; threat-model S2, T1, I4, D1).
 *
 * - Role-gated (`ORDER_OPERATIONS_VIEW_ROLES`): a caller without the role sees
 *   the shared AccessRefused, issues zero reads and opens no subscription.
 * - Resolves the plan from the order lookup (`listProcessFlow?orderId=…`) and
 *   the order-status projection (`retrieveOrderStatus/{orderId}`): the plan id
 *   defaults to `orderStatus.planId ?? lookup[0].id`, and a plan selector
 *   renders only when the order has more than one plan; then the plan graph
 *   comes from `retrieveProcessFlow/{planId}` (`job[]`), rendered by the
 *   shared `PlanGraph`.
 * - The order-status panel renders the projection's state, jeopardy and item
 *   counts verbatim; when the graph exists and the order-status projection is
 *   absent (null) it renders `order-status-unavailable` instead — nothing is
 *   fabricated or computed client-side.
 * - States: `order-loading` while the lookup/status are pending,
 *   `plan-graph-loading` while the resolved plan is pending, `order-not-found`
 *   naming the order (empty lookup + null status, or a resolved plan that is
 *   null), `AccessRefused` on any 403 (reason + correlation id, no data) and
 *   `ErrorState` (correlation id + Retry refetching every failed query) for
 *   other failures. Precedence: 403 wins, then not-found, then error.
 * - The order-scoped fallout panel renders the shared `FalloutQueue` fed by
 *   `useOpenFalloutTasks(orderId)` and the plan's `job[]`.
 * - Subscribes `/orders/{orderId}` while open via `subscribeOrder(orderId)`;
 *   the channel segment is validated by the live wrapper (an invalid segment
 *   registers no subscription and the view relies on the ≤ 30 s poll).
 *
 * Every projection value is rendered as a React text node (no
 * `dangerouslySetInnerHTML`); the only URL/query values reach the API through
 * the generated client's `params` and the router param.
 */
import { useEffect, useState, type ReactNode } from 'react';
import { Link, useParams, type AnyRouter, type LinkOptions } from '@tanstack/react-router';
import {
  AccessRefused,
  EmptyState,
  ErrorState,
  PlanGraph,
  Skeleton,
  StatusBadge,
  type PlanGraphItem,
} from '@galaxy/ui-kit';
import { RoleGate } from '@/components/RoleGate';
import { ORDER_OPERATIONS_VIEW_ROLES } from '@/lib/roles';
import { ApiError } from '@/lib/api/errors';
import { useLiveEvents } from '@/lib/events/LiveEventsProvider';
import { FalloutQueue } from './FalloutQueue';
import {
  useOpenFalloutTasks,
  useOrderPlan,
  useOrderPlanLookup,
  useOrderStatus,
  type PlanJob,
} from './queries';

const ORDERS_LIST_PATH = '/operations/orders';
const NO_VALUE = '—';
const NETWORK_ERROR_MESSAGE = 'Could not reach the API.';

/**
 * The `/operations/orders` route is registered in task 2.8. Until the route
 * exists in the shared route tree, the link options are typed against
 * `AnyRouter` so this screen compiles ahead of that wiring; navigation still
 * goes through the router's route path, never a hand-built URL.
 */
function ordersListLinkOptions(): LinkOptions<AnyRouter> {
  return { to: ORDERS_LIST_PATH };
}

/** Parse a safe plan id from a projection value; empty/absent ids become null. */
function planIdOf(value: string | undefined | null): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

function toPlanGraphItems(jobs: readonly PlanJob[] | undefined): PlanGraphItem[] {
  return (jobs ?? []).map((job) => ({
    id: job.id,
    stepId: job.stepId ?? null,
    stepName: job.stepName ?? null,
    state: job.state,
    dependsOn: job.dependsOn,
    ponr: job.ponr,
    pastPONR: job.pastPONR,
    jeopardy: job.jeopardy,
    patternId: job.patternId ?? null,
    patternVersion: job.patternVersion ?? null,
    attempt: job.attempt ?? null,
  }));
}

/** One labeled order-status count; missing optional projection fields render "—". */
function CountItem({
  label,
  value,
  testId,
}: {
  label: string;
  value: number | undefined;
  testId: string;
}) {
  return (
    <div className="flex flex-col gap-0.5">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd data-testid={testId} className="text-base font-semibold tabular-nums text-foreground">
        {value != null ? value : NO_VALUE}
      </dd>
    </div>
  );
}

function OrderDetailScreenContent() {
  // The route's `$orderId` param (typed loosely ahead of the 2.8 route registration).
  const params = useParams({ strict: false }) as unknown as Record<string, unknown>;
  const orderId = typeof params.orderId === 'string' ? params.orderId : '';
  const lookup = useOrderPlanLookup(orderId);
  const status = useOrderStatus(orderId);
  const plans = lookup.data ?? [];
  const [preferredPlanId, setPreferredPlanId] = useState<string | null>(null);

  // selectedPlanId defaults to orderStatus.planId ?? list[0].id until the
  // operator picks an option from the selector (only shown when >1 plan).
  const defaultPlanId = planIdOf(status.data?.planId) ?? planIdOf(plans[0]?.id);
  const selectedPlanId = preferredPlanId ?? defaultPlanId;

  const plan = useOrderPlan(selectedPlanId ?? '');
  const fallout = useOpenFalloutTasks(orderId);
  const { subscribeOrder } = useLiveEvents();

  // Subscribe to `/orders/{orderId}` while open; an invalid segment makes the
  // wrapper skip the subscription (no frame sent) and the 30 s poll converges.
  useEffect(() => subscribeOrder(orderId), [orderId, subscribeOrder]);

  const queryErrors: (Error | null)[] = [
    lookup.error,
    status.error,
    selectedPlanId ? plan.error : null,
    fallout.error,
  ];

  // Precedence: any 403 wins → AccessRefused with the TMF reason and
  // correlation id and no order, plan or fallout data.
  const refusal =
    queryErrors.find((error): error is ApiError => error instanceof ApiError && error.isAccessRefused) ?? null;

  // Not-found: lookup settled empty and order status is null (or lookup 404),
  // or a resolved plan resolved to null. Not-found wins over other errors.
  const lookupNotFound = lookup.error instanceof ApiError && lookup.error.status === 404;
  const lookupEmpty = (lookup.isSuccess && plans.length === 0) || lookupNotFound;
  const statusNull = status.isSuccess && status.data === null;
  const resolvedPlanNull = Boolean(selectedPlanId) && plan.isSuccess && plan.data === null;
  const orderNotFound = refusal === null && ((lookupEmpty && statusNull) || resolvedPlanNull);

  // First non-404 failure (TMF message + correlation id when the response
  // carried one; a network error renders the generic message with no id).
  const firstFailure =
    queryErrors.find((error) => {
      if (!error) return false;
      if (error instanceof ApiError && error.status === 404) return false;
      return true;
    }) ?? null;
  const displayError = firstFailure
    ? firstFailure instanceof ApiError
      ? firstFailure
      : new Error(NETWORK_ERROR_MESSAGE)
    : null;
  const errorCorrelationId = firstFailure instanceof ApiError ? firstFailure.parsed.correlationId : null;

  function retryFailedQueries(): void {
    const retries: Promise<unknown>[] = [];
    if (lookup.isError) retries.push(lookup.refetch());
    if (status.isError) retries.push(status.refetch());
    if (selectedPlanId && plan.isError) retries.push(plan.refetch());
    if (fallout.isError) retries.push(fallout.refetch());
    void Promise.all(retries);
  }

  const orderPending = Boolean(orderId) && (lookup.isPending || status.isPending);
  const planPending = Boolean(selectedPlanId) && plan.isPending;

  let body: ReactNode;
  if (refusal) {
    body = (
      <AccessRefused
        message="You do not have permission to view this order."
        reason={refusal.reason}
        correlationId={refusal.parsed.correlationId}
      />
    );
  } else if (orderNotFound) {
    body = (
      <EmptyState
        testId="order-not-found"
        title={`Order ${orderId} was not found`}
        description="No plan and no order status projection exist for this order yet. Check the order identifier or open an order from the plan list."
      />
    );
  } else if (displayError) {
    body = (
      <ErrorState
        title="Could not load this order"
        error={displayError}
        correlationId={errorCorrelationId}
        onRetry={retryFailedQueries}
      />
    );
  } else if (orderPending) {
    body = (
      <div data-testid="order-loading" role="status" aria-label="Loading order" className="flex flex-col gap-2">
        <Skeleton className="h-9 w-full" />
        <Skeleton className="h-24 w-full" />
      </div>
    );
  } else {
    body = (
      <>
        {plans.length > 1 ? (
          <div className="flex flex-col gap-1">
            <label htmlFor="order-plan-select" className="text-sm font-medium text-foreground">
              Plan
            </label>
            <select
              id="order-plan-select"
              data-testid="order-plan-selector"
              value={selectedPlanId ?? ''}
              onChange={(event) => setPreferredPlanId(event.target.value)}
              className="max-w-md rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              {plans.map((option) => (
                <option key={option.id} value={option.id}>
                  {option.id}
                  {option.generation != null ? ` — generation ${option.generation}` : ''}
                </option>
              ))}
            </select>
          </div>
        ) : null}

        {status.data ? (
          <section
            data-testid="order-status-panel"
            aria-labelledby="order-status-heading"
            className="flex flex-col gap-3 rounded-lg border border-border bg-card px-4 py-3"
          >
            <h3 id="order-status-heading" className="text-sm font-semibold text-foreground">
              Order status
            </h3>
            <div className="flex flex-wrap items-center gap-2">
              <StatusBadge status={status.data.state} testId="order-status-state" />
              {status.data.jeopardy ? (
                <StatusBadge status="jeopardy" label="In jeopardy" testId="order-status-jeopardy" />
              ) : (
                <span data-testid="order-status-jeopardy" className="text-xs text-muted-foreground">
                  {NO_VALUE}
                </span>
              )}
            </div>
            <dl className="grid grid-cols-2 gap-2 sm:grid-cols-5">
              <CountItem label="Total items" value={status.data.itemsTotal} testId="order-status-total" />
              <CountItem
                label="Completed"
                value={status.data.itemsCompleted}
                testId="order-status-completed"
              />
              <CountItem label="Failed" value={status.data.itemsFailed} testId="order-status-failed" />
              <CountItem label="Running" value={status.data.itemsRunning} testId="order-status-running" />
              <CountItem label="Pending" value={status.data.itemsPending} testId="order-status-pending" />
            </dl>
          </section>
        ) : plan.data ? (
          <p
            data-testid="order-status-unavailable"
            className="rounded-md border border-border bg-muted/60 px-4 py-2 text-sm text-foreground"
          >
            Order status is not available from the status projection yet — the plan graph is shown
            without a roll-up.
          </p>
        ) : null}

        <section aria-labelledby="plan-graph-heading" className="flex flex-col gap-3">
          <h3 id="plan-graph-heading" className="text-sm font-semibold text-foreground">
            Plan graph
          </h3>
          {planPending ? (
            <div
              data-testid="plan-graph-loading"
              role="status"
              aria-label="Loading plan graph"
              className="flex flex-col gap-2"
            >
              <Skeleton className="h-8 w-1/2" />
              <Skeleton className="h-16 w-full" />
              <Skeleton className="h-16 w-full" />
            </div>
          ) : plan.data ? (
            <PlanGraph
              items={toPlanGraphItems(plan.data.job)}
              generation={plan.data.generation}
              planState={plan.data.state}
              planJeopardy={plan.data.jeopardy}
              specification={plan.data.processFlowSpecification}
            />
          ) : null}
        </section>

        {plan.data ? (
          <section
            data-testid="order-fallout-panel"
            aria-labelledby="order-fallout-heading"
            className="flex flex-col gap-3"
          >
            <h3 id="order-fallout-heading" className="text-sm font-semibold text-foreground">
              Open fallout for order {orderId}
            </h3>
            {fallout.isPending ? (
              <div data-testid="table-loading" role="status" aria-label="Loading fallout tasks" className="flex flex-col gap-2">
                <Skeleton className="h-9 w-full" />
                <Skeleton className="h-9 w-full" />
              </div>
            ) : (
              <FalloutQueue tasks={fallout.data ?? []} jobs={plan.data.job ?? []} jobsPending={false} />
            )}
          </section>
        ) : null}
      </>
    );
  }

  return (
    <div data-testid="order-detail-screen" className="flex flex-col gap-4">
      <div className="flex flex-col gap-2">
        <Link
          {...ordersListLinkOptions()}
          data-testid="order-detail-back"
          className="text-sm text-primary underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
        >
          Back to orders
        </Link>
        <h2 id="order-detail-heading" className="text-base font-semibold text-foreground">
          Order <span data-testid="order-detail-order-id">{orderId}</span>
        </h2>
      </div>
      {body}
    </div>
  );
}

export function OrderDetailScreen() {
  return (
    <RoleGate roles={ORDER_OPERATIONS_VIEW_ROLES}>
      <OrderDetailScreenContent />
    </RoleGate>
  );
}
