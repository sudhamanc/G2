/**
 * AuditEntryDetailDialog — inspect one platform audit entry (design › UI ›
 * Audit trail screen; task 2.4).
 *
 * The detail read `GET /auditEntry/{id}` is enabled only while the dialog has
 * an id. States: loading skeleton (`audit-detail-loading`), 404 not found
 * (`audit-detail-not-found`, no error state), 403 screen refusal via
 * `onAccessRefused`, other failure `ErrorState` `audit-detail-error-state` with
 * the correlation id and a Retry that refetches that entry only, and success
 * renders the full record fields as text nodes.
 */
import { useEffect, type ReactNode } from 'react';
import { EmptyState, ErrorState, Modal, Skeleton, StatusBadge } from '@galaxy/ui-kit';
import { correlationIdOf, isForbidden } from '@/features/admin-common/adminState';
import { ApiError } from '@/lib/api/errors';
import { formatTimestamp } from './auditTrailFormat';
import { useAuditEntry } from './auditTrailQueries';

export interface AuditEntryDetailDialogProps {
  /** Controlled open state. */
  open: boolean;
  /** Called with the next open state (Escape, close button, overlay). */
  onOpenChange: (open: boolean) => void;
  /** The audit-entry id to read; the dialog mounts only with an id. */
  entryId: string;
  /** Called on a 403 so the screen can switch to its AccessRefused state. */
  onAccessRefused?: (error: ApiError) => void;
}

export function AuditEntryDetailDialog({
  open,
  onOpenChange,
  entryId,
  onAccessRefused,
}: AuditEntryDetailDialogProps) {
  const query = useAuditEntry(entryId);
  const error = query.error;
  const forbidden = error instanceof ApiError && isForbidden(error);
  const notFound = error instanceof ApiError && error.status === 404;

  useEffect(() => {
    if (forbidden && error instanceof ApiError) onAccessRefused?.(error);
  }, [forbidden, error, onAccessRefused]);

  let body: ReactNode = null;
  if (query.isPending) {
    body = (
      <div data-testid="audit-detail-loading" role="status" aria-label="Loading audit entry">
        <Skeleton className="h-6 w-full" />
        <Skeleton className="mt-2 h-6 w-2/3" />
      </div>
    );
  } else if (forbidden) {
    // The screen switches to its AccessRefused state and unmounts this dialog.
    body = null;
  } else if (notFound) {
    body = <EmptyState testId="audit-detail-not-found" title="Audit entry not found" />;
  } else if (error) {
    body = (
      <ErrorState
        testId="audit-detail-error-state"
        title="Could not load audit entry"
        error={error instanceof Error ? error : new Error('The audit entry read failed.')}
        correlationId={correlationIdOf(error)}
        onRetry={() => {
          void query.refetch();
        }}
      />
    );
  } else if (query.data) {
    const entry = query.data;
    body = (
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
        <dt className="font-medium text-foreground">Actor</dt>
        <dd data-testid="audit-detail-actor">{entry.actor}</dd>
        <dt className="font-medium text-foreground">Actor kind</dt>
        <dd data-testid="audit-detail-actor-kind">{entry.actorKind}</dd>
        <dt className="font-medium text-foreground">Action</dt>
        <dd data-testid="audit-detail-action">{entry.action}</dd>
        <dt className="font-medium text-foreground">Target</dt>
        <dd data-testid="audit-detail-target">{entry.target}</dd>
        <dt className="font-medium text-foreground">Outcome</dt>
        <dd>
          <StatusBadge
            status={entry.outcome}
            tone={entry.outcome === 'success' ? 'success' : 'danger'}
            label={entry.outcome}
            testId="audit-detail-outcome"
          />
        </dd>
        <dt className="font-medium text-foreground">Correlation id</dt>
        <dd>
          <code data-testid="audit-detail-correlation-id">{entry.correlationId}</code>
        </dd>
        <dt className="font-medium text-foreground">Created at</dt>
        <dd data-testid="audit-detail-created-at">{formatTimestamp(entry.createdAt)}</dd>
      </dl>
    );
  }

  return (
    <Modal
      open={open}
      onOpenChange={onOpenChange}
      title={`Audit entry ${entryId}`}
      description="Full record of the selected platform audit entry."
      testId="audit-detail-dialog"
    >
      {body}
    </Modal>
  );
}
