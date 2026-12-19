/**
 * GapIndicator — required-document checklist status for a project or one of
 * its sites (task 6.4; spec: "Required-document gaps are shown per project
 * and site"). Fed by `getDocumentRequirementStatus` (computed, read-only).
 *
 * Status is never conveyed by color alone (galaxy-ui rule): every required
 * type pairs an icon + label ("sow — satisfied" / "permit — missing") with a
 * tone, and carries `data-state="satisfied|missing"`. A product-ordering
 * outage (TMF 503 `UpstreamUnavailable`) renders the error state — the gate
 * is fail-closed, so a false "satisfied" is never shown.
 */
import { ErrorState, Skeleton, StatusBadge } from '@galaxy/ui-kit';
import { useDocumentRequirementStatus } from '@/hooks/documents';

export interface GapIndicatorProps {
  projectId: string;
  /** Site-scoped status when set; project-level otherwise. */
  siteId?: string;
  /** Container test hook: `gap-indicator-project` or `gap-indicator-<siteId>`. */
  testId: string;
  /** Optional heading (e.g. "Required documents" / site name). */
  label?: string;
}

export function GapIndicator({ projectId, siteId, testId, label }: GapIndicatorProps) {
  const status = useDocumentRequirementStatus(projectId, siteId);

  if (status.isLoading) {
    return (
      <div data-testid={`${testId}-loading`} role="status" aria-label="Loading required-document status">
        <Skeleton className="h-16 w-full" />
      </div>
    );
  }

  if (status.error || !status.data) {
    return (
      <ErrorState
        error={status.error ?? new Error('Required-document status unavailable')}
        onRetry={status.refetch}
        title="Required-document status unavailable"
        testId={`${testId}-error`}
      />
    );
  }

  const data = status.data;
  const items = Array.isArray(data.items) ? data.items : [];
  const missing = items.filter((item) => !item.satisfied);

  return (
    <section
      data-testid={testId}
      data-state={data.satisfied ? 'satisfied' : 'missing'}
      aria-label={label ?? 'Required-document status'}
      className={`flex flex-col gap-2 rounded-lg border px-4 py-3 ${
        data.satisfied ? 'border-success/40 bg-success-bg' : 'border-jeopardy/40 bg-jeopardy-bg'
      }`}
    >
      <p className="text-sm font-semibold text-foreground" data-testid={`${testId}-summary`} role="status">
        {label ? `${label}: ` : ''}
        {data.satisfied
          ? 'All required documents are satisfied.'
          : `${missing.length} required document ${missing.length === 1 ? 'type is' : 'types are'} missing.`}
      </p>
      {items.length === 0 ? (
        <p className="text-xs text-muted-foreground">No required document types are configured for this project.</p>
      ) : (
        <ul className="flex flex-wrap gap-2">
          {items.map((item) => (
            <li key={item.documentType} data-testid={`gap-item-${item.documentType}`} data-state={item.satisfied ? 'satisfied' : 'missing'}>
              <StatusBadge
                status={item.satisfied ? 'complete' : 'missing'}
                tone={item.satisfied ? 'success' : 'danger'}
                label={`${item.documentType} — ${item.satisfied ? 'satisfied' : 'missing'}`}
                testId={`gap-item-${item.documentType}-badge`}
              />
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
