/**
 * FalloutQueue — reusable open-fallout queue with confirmed retry, skip and
 * compensate actions (design › UI › Fallout actions; LLD-D5; threat-model T2,
 * T3, R1, R2). Used by the global queue (`/operations/fallout`) and the
 * order-scoped panel on the order detail screen.
 *
 * - Columns: Order (`productOrderId ?? '—'`), Plan item (`itemId`), Step
 *   (`job?.stepName ?? job?.stepId ?? '—'`), Reason (`failureReason` plus
 *   `failureCode` when present), Attempts (`attempts`), Actions.
 * - Step name and PONR come from the plan-item projection job map (order page:
 *   `plan.job[]`; global queue: `useJobsByPlan`). A task whose job is not yet in
 *   the map reads "Loading step…" while the job projection is pending and "—"
 *   once settled; Compensate is not offered until the job is known.
 * - Retry and Skip are always offered; Compensate only when
 *   `job?.pastPONR === false` (fail closed when the job is missing or
 *   `pastPONR !== false`). No cancel action.
 * - Each trigger is a `ConfirmAction` with the design copy. One
 *   `Idempotency-Key` is generated per confirmation dialog instance and sent on
 *   every submit attempt of that dialog; a new confirmation generates a new
 *   key. `ConfirmAction`'s busy guard prevents double submission.
 * - The action error/status banner state lives in `useFalloutActions()`, lifted
 *   out of this component so a screen can keep `FalloutActionBanner` mounted
 *   when a refresh empties the queue (F-1). On 200 the dialog closes, the error
 *   banner clears and the `role="status"` `fallout-action-status` message
 *   renders. On 409/403/404/400/5xx the caught `ApiError` sets the
 *   `role="alert"` `fallout-action-error` banner (reason, message, correlation
 *   id), the confirm resolves so the dialog closes, and the mutation's
 *   `onSettled` invalidations refresh the queue/order/plan. A network error
 *   renders the same banner without a correlation id.
 * - Standalone (no `actions` prop) FalloutQueue owns the state and renders the
 *   banner inline; with a controlled `actions` object the caller renders
 *   `FalloutActionBanner`, so it can sit alongside the empty state.
 *
 * All server text is rendered as React text nodes (no `dangerouslySetInnerHTML`).
 */
import { useMemo, useState } from 'react';
import { ConfirmAction, DataTable, type ColumnDef } from '@galaxy/ui-kit';
import { idempotencyKey } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import {
  useActOnFalloutTask,
  type FalloutActionName,
  type FalloutTaskProjection,
  type PlanJob,
} from './queries';

const ACTION_APPLIED_MESSAGE = 'Action applied — the projection is refreshing.';
const NETWORK_ERROR_MESSAGE = 'Could not reach the API.';

export interface FalloutActionErrorState {
  reason: string | null;
  message: string;
  correlationId: string | null;
}

/** Action command plus the refusal/status banner state for one queue view. */
export interface FalloutActions {
  actionError: FalloutActionErrorState | null;
  actionStatus: string | null;
  /** Run one confirmed action with the confirmation dialog's Idempotency-Key. */
  runAction: (
    task: FalloutTaskProjection,
    action: FalloutActionName,
    key: string,
  ) => Promise<void>;
}

/**
 * Owns the fallout action banner state and the action command. Living outside
 * `FalloutQueue` lets `FalloutQueueScreen` render `FalloutActionBanner`
 * alongside `fallout-empty` when a refused or resolved action refreshes the
 * last open task out of the global queue.
 */
export function useFalloutActions(): FalloutActions {
  const act = useActOnFalloutTask();
  const [actionError, setActionError] = useState<FalloutActionErrorState | null>(null);
  const [actionStatus, setActionStatus] = useState<string | null>(null);

  async function runAction(
    task: FalloutTaskProjection,
    action: FalloutActionName,
    key: string,
  ): Promise<void> {
    setActionError(null);
    setActionStatus(null);
    try {
      await act.mutateAsync({
        taskId: task.id,
        action,
        key,
        orderId: task.productOrderId,
        planId: task.planId,
      });
      setActionError(null);
      setActionStatus(ACTION_APPLIED_MESSAGE);
    } catch (err) {
      setActionStatus(null);
      if (err instanceof ApiError) {
        setActionError({
          reason: err.reason,
          message: err.parsed.message,
          correlationId: err.parsed.correlationId,
        });
      } else {
        setActionError({
          reason: null,
          message: NETWORK_ERROR_MESSAGE,
          correlationId: null,
        });
      }
      // Resolve so ConfirmAction closes; `onSettled` already invalidated the
      // fallout queue plus the order status / plan / plan-jobs keys.
    }
  }

  return { actionError, actionStatus, runAction };
}

export interface FalloutActionBannerProps {
  actionError: FalloutActionErrorState | null;
  actionStatus: string | null;
}

/** The `fallout-action-error` alert and `fallout-action-status` banners. */
export function FalloutActionBanner({ actionError, actionStatus }: FalloutActionBannerProps) {
  return (
    <>
      {actionError ? (
        <div
          role="alert"
          data-testid="fallout-action-error"
          className="flex items-start gap-2 rounded-lg border border-danger/40 bg-danger-bg px-5 py-4"
        >
          <svg
            viewBox="0 0 20 20"
            width="18"
            height="18"
            aria-hidden="true"
            className="mt-0.5 shrink-0 text-danger"
          >
            <path d="M10 3 18 17H2Z" fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" />
            <path d="M10 8.5v3.2M10 14.2v0.2" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
          </svg>
          <div className="flex flex-col gap-1">
            <p className="text-sm font-semibold text-foreground">Fallout action failed</p>
            {actionError.reason ? (
              <p className="text-sm text-foreground">
                Reason: <span data-testid="fallout-action-error-reason">{actionError.reason}</span>
              </p>
            ) : null}
            <p data-testid="fallout-action-error-message" className="text-sm text-muted-foreground">
              {actionError.message}
            </p>
            {actionError.correlationId ? (
              <p className="text-xs text-muted-foreground">
                Correlation id: <code data-testid="fallout-action-error-correlation-id">{actionError.correlationId}</code>
              </p>
            ) : null}
          </div>
        </div>
      ) : null}

      {actionStatus ? (
        <p
          role="status"
          data-testid="fallout-action-status"
          className="rounded-md border border-border bg-muted/60 px-4 py-2 text-sm text-foreground"
        >
          {actionStatus}
        </p>
      ) : null}
    </>
  );
}

export interface FalloutQueueProps {
  /** Open fallout tasks from the projection (API order preserved). */
  tasks: readonly FalloutTaskProjection[];
  /**
   * Plan-item projection jobs: a `ReadonlyMap<jobId, Job>` (global queue from
   * `useJobsByPlan`) or the order page's `plan.job[]` array.
   */
  jobs?: ReadonlyMap<string, PlanJob> | readonly PlanJob[];
  /** True while the job projection is still loading: unknown steps read "Loading step…". */
  jobsPending?: boolean;
  /**
   * Controlled action state from `useFalloutActions()`. When supplied the
   * caller renders `FalloutActionBanner` itself (so the banner can stay mounted
   * alongside an empty queue); otherwise FalloutQueue owns the state and renders
   * the banner inline.
   */
  actions?: FalloutActions;
}

function toJobMap(jobs: FalloutQueueProps['jobs']): ReadonlyMap<string, PlanJob> {
  if (!jobs) return new Map<string, PlanJob>();
  if (!Array.isArray(jobs)) return jobs as ReadonlyMap<string, PlanJob>;
  const map = new Map<string, PlanJob>();
  for (const job of jobs) map.set(job.id, job);
  return map;
}

/** Step column value; "Loading step…" while pending, "—" once settled and unknown. */
function stepLabel(job: PlanJob | undefined, jobsPending: boolean): string {
  if (!job) return jobsPending ? 'Loading step…' : '—';
  return job.stepName ?? job.stepId ?? '—';
}

function reasonLabel(task: FalloutTaskProjection): string {
  const reason = task.failureReason ?? '—';
  return task.failureCode ? `${reason} (${task.failureCode})` : reason;
}

function attemptsLabel(task: FalloutTaskProjection): string {
  return task.attempts != null ? String(task.attempts) : '—';
}

interface FalloutActionTriggerProps {
  taskId: string;
  action: FalloutActionName;
  label: string;
  title: string;
  description: string;
  confirmLabel: string;
  destructive?: boolean;
  /** Runs the confirmation with this dialog instance's Idempotency-Key. */
  onSubmit: (key: string) => Promise<void>;
}

/**
 * One confirmation trigger. The Idempotency-Key belongs to the dialog instance
 * and is reused on every submit attempt of that dialog; it rotates after the
 * confirmation settles so the next confirmation gets a fresh key.
 */
function FalloutActionTrigger({
  taskId,
  action,
  label,
  title,
  description,
  confirmLabel,
  destructive = false,
  onSubmit,
}: FalloutActionTriggerProps) {
  const [key, setKey] = useState(() => idempotencyKey());

  async function handleConfirm(): Promise<void> {
    const confirmationKey = key;
    try {
      await onSubmit(confirmationKey);
    } finally {
      // The dialog closes once this resolves; the next confirmation is a new one.
      setKey(idempotencyKey());
    }
  }

  return (
    <ConfirmAction
      label={label}
      title={title}
      description={description}
      confirmLabel={confirmLabel}
      destructive={destructive}
      triggerTestId={`fallout-action-${action}-${taskId}`}
      dialogTestId={`fallout-action-dialog-${action}-${taskId}`}
      confirmTestId={`fallout-action-confirm-${action}-${taskId}`}
      onConfirm={handleConfirm}
    />
  );
}

export function FalloutQueue({ tasks, jobs, jobsPending = false, actions }: FalloutQueueProps) {
  // Hooks stay unconditional; the controlled `actions` object replaces this
  // instance's own state and banner when the caller renders the banner itself.
  const ownActions = useFalloutActions();
  const queueActions = actions ?? ownActions;
  const jobMap = useMemo(() => toJobMap(jobs), [jobs]);

  const columns: ColumnDef<FalloutTaskProjection>[] = [
    {
      header: 'Order',
      cellTestId: 'fallout-order',
      render: (task) => task.productOrderId ?? '—',
    },
    {
      header: 'Plan item',
      cellTestId: 'fallout-item',
      render: (task) => task.itemId,
    },
    {
      header: 'Step',
      cellTestId: 'fallout-step',
      render: (task) => stepLabel(jobMap.get(task.itemId), jobsPending),
    },
    {
      header: 'Reason',
      cellTestId: 'fallout-reason',
      render: (task) => reasonLabel(task),
    },
    {
      header: 'Attempts',
      cellTestId: 'fallout-attempts',
      align: 'end',
      render: (task) => attemptsLabel(task),
    },
    {
      header: 'Actions',
      render: (task) => {
        const job = jobMap.get(task.itemId);
        const step = stepLabel(job, jobsPending);
        return (
          <div className="flex flex-wrap items-center gap-2">
            <FalloutActionTrigger
              taskId={task.id}
              action="retry"
              label="Retry"
              title={`Retry fallout for "${step}"?`}
              description="Re-runs the failed step on a new attempt. The action is audited with you as the operator."
              confirmLabel="Retry item"
              onSubmit={(key) => queueActions.runAction(task, 'retry', key)}
            />
            <FalloutActionTrigger
              taskId={task.id}
              action="skip"
              label="Skip"
              title={`Skip "${step}"?`}
              description="Marks the item skipped and releases its dependants. The projection reflects the result."
              confirmLabel="Skip item"
              destructive
              onSubmit={(key) => queueActions.runAction(task, 'skip', key)}
            />
            {job?.pastPONR === false ? (
              <FalloutActionTrigger
                taskId={task.id}
                action="compensate"
                label="Compensate"
                title={`Compensate "${step}"?`}
                description="Runs the pattern's compensation steps in reverse order. Offered only before the point of no return; the server enforces it."
                confirmLabel="Compensate item"
                destructive
                onSubmit={(key) => queueActions.runAction(task, 'compensate', key)}
              />
            ) : null}
          </div>
        );
      },
    },
  ];

  return (
    <div className="flex flex-col gap-3">
      {actions ? null : (
        <FalloutActionBanner
          actionError={ownActions.actionError}
          actionStatus={ownActions.actionStatus}
        />
      )}

      <DataTable
        caption="Open fallout tasks"
        columns={columns}
        rows={[...tasks]}
        rowKey={(task) => task.id}
        rowTestId="fallout-row"
      />
    </div>
  );
}
