/**
 * FalloutQueueScreen — Studio `/operations/fallout` (task 2.7; design › UI ›
 * FalloutQueueScreen / States and data-testid conventions / Error model;
 * threat-model I4, D1).
 *
 * Role-gated root `fallout-queue-screen` with section `fallout-queue`. The
 * gated content reads the global open fallout queue with `useOpenFalloutTasks()`
 * (no `orderId`) and resolves step names and PONR through
 * `useJobsByPlan(distinct planIds of the open tasks)`, then renders the shared
 * `FalloutQueue` (rows and confirmed retry/skip/compensate actions). While open
 * it subscribes to the global `/ops/fallout` channel through `subscribeFallout()`.
 *
 * The action refusal/status banner state is owned here through
 * `useFalloutActions()` and rendered by `FalloutActionBanner` above the state
 * content, so a refused or resolved action that refreshes the last open task
 * out of the queue keeps its banner alongside `fallout-empty` (F-1) instead of
 * unmounting it with FalloutQueue.
 *
 * States follow the error precedence: any 403 (`isAccessRefused`) wins as the
 * shared `AccessRefused` with the TMF reason and correlation id and no data;
 * else the first non-403 failure renders `ErrorState` with its correlation id
 * and Retry refetching every failed projection query; while the queue is
 * pending `table-loading`; a settled empty queue renders `fallout-empty`
 * (EmptyState naming the next action). Every read is a projection read only
 * (fallout tasks + plan items, no execution history) and every query polls at
 * the 30 s `FALLBACK_POLL_MS` bound set by the hooks. A footer note appears
 * when `X-Total-Count` exceeds the returned rows.
 *
 * All server text is rendered as React text nodes (no `dangerouslySetInnerHTML`).
 */
import { useEffect } from 'react';
import { AccessRefused, EmptyState, ErrorState, Skeleton } from '@galaxy/ui-kit';
import { RoleGate } from '@/components/RoleGate';
import { useLiveEvents } from '@/lib/events/LiveEventsProvider';
import { ORDER_OPERATIONS_VIEW_ROLES } from '@/lib/roles';
import { ApiError } from '@/lib/api/errors';
import { FalloutActionBanner, FalloutQueue, useFalloutActions } from './FalloutQueue';
import { useJobsByPlan, useOpenFalloutTasks } from './queries';

const NETWORK_ERROR_MESSAGE = 'Could not reach the API.';

function FalloutQueueScreenContent() {
  const { subscribeFallout } = useLiveEvents();
  useEffect(() => subscribeFallout(), [subscribeFallout]);

  const tasks = useOpenFalloutTasks();
  const rows = tasks.data ?? [];
  const jobs = useJobsByPlan(rows.map((task) => task.planId));
  const actions = useFalloutActions();

  // Error precedence (design › Error model): any 403 wins as access refused
  // with no data; else the first non-403 failure renders the retryable error.
  const errors: Error[] = [];
  if (tasks.error) errors.push(tasks.error);
  if (jobs.error) errors.push(jobs.error);
  const refusal =
    errors.find(
      (error): error is ApiError => error instanceof ApiError && error.isAccessRefused,
    ) ?? null;
  const failure = errors.find((error) => !(error instanceof ApiError && error.isAccessRefused)) ?? null;
  const displayError =
    failure === null
      ? null
      : failure instanceof ApiError
        ? failure
        : new Error(NETWORK_ERROR_MESSAGE);
  const correlationId = failure instanceof ApiError ? failure.parsed.correlationId : null;

  function retry(): void {
    if (tasks.isError) void tasks.refetch();
    if (jobs.isError) void jobs.refetch();
  }

  const footer =
    tasks.totalCount !== null && tasks.totalCount > rows.length ? (
      <p className="text-xs text-muted-foreground">
        Showing the first 100 of {tasks.totalCount} open fallout tasks.
      </p>
    ) : null;

  return (
    <div data-testid="fallout-queue-screen" className="flex flex-col gap-4">
      <div>
        <h2 id="fallout-queue-heading" className="text-base font-semibold text-foreground">
          Fallout queue
        </h2>
        <p className="text-sm text-muted-foreground">
          Open fallout tasks across all orders, read from the orchestration fallout and plan-item
          projections. Data refreshes on the 30-second projection poll.
        </p>
      </div>

      <section
        aria-labelledby="fallout-queue-section-heading"
        data-testid="fallout-queue"
        className="flex flex-col gap-3"
      >
        <h3 id="fallout-queue-section-heading" className="text-sm font-semibold text-foreground">
          Open fallout tasks
        </h3>

        <FalloutActionBanner
          actionError={actions.actionError}
          actionStatus={actions.actionStatus}
        />

        {refusal ? (
          <AccessRefused
            message="You do not have permission to view the fallout queue."
            reason={refusal.reason}
            correlationId={refusal.parsed.correlationId}
          />
        ) : displayError ? (
          <ErrorState error={displayError} onRetry={retry} correlationId={correlationId} />
        ) : tasks.isLoading ? (
          <div data-testid="table-loading" role="status" aria-label="Loading">
            <Skeleton className="h-9 w-full" />
            <Skeleton className="mt-2 h-9 w-full" />
            <Skeleton className="mt-2 h-9 w-2/3" />
          </div>
        ) : rows.length === 0 ? (
          <EmptyState
            testId="fallout-empty"
            title="No open fallout tasks"
            description="Nothing needs an operator right now. Open an order from the Orders screen to follow its plan, or wait — new fallout tasks appear here as soon as an item fails."
          />
        ) : (
          <>
            <FalloutQueue
              tasks={rows}
              jobs={jobs.jobs}
              jobsPending={jobs.isPending}
              actions={actions}
            />
            {footer}
          </>
        )}
      </section>
    </div>
  );
}

export function FalloutQueueScreen() {
  return (
    <RoleGate roles={ORDER_OPERATIONS_VIEW_ROLES}>
      <FalloutQueueScreenContent />
    </RoleGate>
  );
}
