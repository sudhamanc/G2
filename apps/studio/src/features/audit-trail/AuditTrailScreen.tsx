/**
 * AuditTrailScreen — Galaxy Studio `/admin/audit` (task 2.4; design › UI ›
 * Audit trail screen, › Shared admin screen state machine, › Rendering
 * conventions, › Test design hooks; studio spec "Audit trail screen lists and
 * filters platform audit entries", "Audit trail screen shows model-registry
 * audit entries with changed fields", "Admin screens are usable only by
 * platform admins", "Admin screens show loading, empty and retryable failure
 * states"; threat-model S1, T1, R1, R2, E1, I3, I7, I8, V-1, V-6, V-12).
 *
 * - Wrapped in `<RoleGate roles={ADMIN_ROLES}>`: a gate miss renders the
 *   delivered `AccessRefused` (`access-refused`, naming `admin`) and the gated
 *   child never mounts, so zero requests are issued and no screen testid shows.
 * - Two independent list sections (`audit-trail-platform`, `audit-trail-registry`)
 *   each own their `DataTable` state, error and Retry; a non-403 failure keeps
 *   the other list's rows. Any 403 is screen-level `AccessRefused`
 *   (`audit-trail-access-refused`) with the server reason and correlation id and
 *   clears the `admin` query cache.
 * - `AuditFilters` edits a draft; only Apply updates the applied filters used
 *   by the read; Clear resets both. Opening an entry reads `GET /auditEntry/{id}`
 *   only while the detail dialog is open.
 * - Server order is relied on (no client sort); both lists read `limit=200`.
 */
import { useCallback, useEffect, useState, type MouseEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  AccessRefused,
  DataTable,
  EmptyState,
  StatusBadge,
  type ColumnDef,
} from '@galaxy/ui-kit';
import { AdminScreenFrame } from '@/components/AdminScreenFrame';
import { RoleGate } from '@/components/RoleGate';
import {
  ADMIN_LIST_LIMIT,
  EMPTY_AUDIT_FILTERS,
  type PlatformAuditFilters,
} from '@/features/admin-common/adminQueryKeys';
import { correlationIdOf, isForbidden, type RefusalState } from '@/features/admin-common/adminState';
import { useDialogFocusReturn } from '@/lib/a11y/useDialogFocusReturn';
import { ApiError } from '@/lib/api/errors';
import { ADMIN_ROLES } from '@/lib/roles';
import { AuditFilters } from './AuditFilters';
import { AuditEntryDetailDialog } from './AuditEntryDetailDialog';
import { formatChangedField, formatTimestamp, NO_VALUE } from './auditTrailFormat';
import {
  usePlatformAuditEntries,
  useRegistryAuditEntries,
  type AuditEntry,
  type RegistryAuditEntry,
} from './auditTrailQueries';

const TITLE = 'Audit trail';
const DESCRIPTION =
  'Platform audit entries and model-registry audit entries, newest first.';

const BUTTON_CLASS =
  'rounded-md border border-border bg-card px-2.5 py-1 text-xs font-medium text-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const FOOTER_CLASS = 'px-3 py-2 text-xs text-muted-foreground';

function refusalFromError(error: unknown): RefusalState | null {
  if (error instanceof ApiError && isForbidden(error)) {
    return { reason: error.reason, correlationId: correlationIdOf(error) };
  }
  return null;
}

function hasAppliedFilters(filters: PlatformAuditFilters): boolean {
  return (
    filters.actor !== '' ||
    filters.action !== '' ||
    filters.outcome !== '' ||
    filters.createdFrom !== '' ||
    filters.createdTo !== ''
  );
}

function AuditTrailContent() {
  const queryClient = useQueryClient();
  const [appliedFilters, setAppliedFilters] = useState<PlatformAuditFilters>(EMPTY_AUDIT_FILTERS);
  const [inspectId, setInspectId] = useState<string | null>(null);
  // A11Y-1: the Inspect trigger that opened the detail dialog; kept after close
  // so the focus-return hook can restore focus on the open -> closed transition.
  const [detailTrigger, setDetailTrigger] = useState<HTMLElement | null>(null);
  const [refusal, setRefusal] = useState<RefusalState | null>(null);
  useDialogFocusReturn(inspectId !== null, detailTrigger);

  const platformQuery = usePlatformAuditEntries(appliedFilters);
  const registryQuery = useRegistryAuditEntries();

  // Any 403 from either read wins at screen level; a non-403 failure stays in
  // its own section.
  const readRefusal = refusalFromError(platformQuery.error) ?? refusalFromError(registryQuery.error);
  const activeRefusal = refusal ?? readRefusal;

  const refusalSignature = activeRefusal
    ? `${activeRefusal.reason}|${activeRefusal.correlationId ?? ''}`
    : null;
  // A 403 from any read, command or detail clears cached admin data so no audit
  // row survives the refusal.
  useEffect(() => {
    if (refusalSignature === null) return;
    queryClient.removeQueries({ predicate: (query) => query.queryKey[0] === 'admin' });
  }, [refusalSignature, queryClient]);

  const handleApply = useCallback((filters: PlatformAuditFilters) => {
    setAppliedFilters(filters);
  }, []);

  const handleClear = useCallback(() => {
    setAppliedFilters(EMPTY_AUDIT_FILTERS);
  }, []);

  const handleDetailOpenChange = useCallback((next: boolean) => {
    if (!next) setInspectId(null);
  }, []);

  const openDetail = useCallback((entryId: string, event: MouseEvent<HTMLButtonElement>) => {
    setDetailTrigger(event.currentTarget);
    setInspectId(entryId);
  }, []);

  const handleAccessRefused = useCallback((error: ApiError) => {
    setRefusal({ reason: error.reason, correlationId: correlationIdOf(error) });
    setInspectId(null);
  }, []);

  const platformRows = platformQuery.data?.items ?? [];
  const platformTotal = platformQuery.data?.total ?? null;
  const registryRows = registryQuery.data?.items ?? [];
  const registryTotal = registryQuery.data?.total ?? null;

  const platformColumns: ColumnDef<AuditEntry>[] = [
    { header: 'Actor', cellTestId: 'audit-actor', render: (entry) => entry.actor },
    { header: 'Action', cellTestId: 'audit-action', render: (entry) => entry.action },
    { header: 'Target', cellTestId: 'audit-target', render: (entry) => entry.target },
    {
      header: 'Outcome',
      render: (entry) => (
        <StatusBadge
          status={entry.outcome}
          tone={entry.outcome === 'success' ? 'success' : 'danger'}
          label={entry.outcome}
          testId={`audit-outcome-${entry.id}`}
        />
      ),
    },
    {
      header: 'Timestamp',
      cellTestId: 'audit-created-at',
      render: (entry) => formatTimestamp(entry.createdAt),
    },
    {
      header: 'Correlation id',
      cellTestId: 'audit-correlation-id',
      render: (entry) => <code>{entry.correlationId}</code>,
    },
    {
      header: 'Actions',
      render: (entry) => (
        <button
          type="button"
          data-testid={`audit-inspect-${entry.id}`}
          aria-label={`Inspect audit entry ${entry.id}`}
          onClick={(event) => openDetail(entry.id, event)}
          className={BUTTON_CLASS}
        >
          Inspect
        </button>
      ),
    },
  ];

  const registryColumns: ColumnDef<RegistryAuditEntry>[] = [
    { header: 'Actor', cellTestId: 'registry-audit-actor', render: (entry) => entry.actor },
    { header: 'Action', cellTestId: 'registry-audit-action', render: (entry) => entry.action },
    {
      header: 'Target type',
      cellTestId: 'registry-audit-target-type',
      render: (entry) => entry.targetType,
    },
    {
      header: 'Target name',
      cellTestId: 'registry-audit-target-name',
      render: (entry) => (entry.targetName ? entry.targetName : NO_VALUE),
    },
    {
      header: 'Changed fields',
      cellTestId: 'registry-audit-changed-fields',
      render: (entry) => {
        const changes = entry.changedFields ?? [];
        if (changes.length === 0) return NO_VALUE;
        return (
          <ul className="flex flex-col gap-0.5">
            {changes.map((change, index) => (
              <li
                key={`${change.field}-${index}`}
                data-testid={`registry-audit-change-${entry.id}-${index}`}
              >
                {formatChangedField(change)}
              </li>
            ))}
          </ul>
        );
      },
    },
    {
      header: 'Correlation id',
      cellTestId: 'registry-audit-correlation-id',
      render: (entry) => <code>{entry.correlationId}</code>,
    },
    {
      header: 'Timestamp',
      cellTestId: 'registry-audit-created-at',
      render: (entry) => formatTimestamp(entry.createdAt),
    },
  ];

  const platformFooter =
    platformTotal !== null && platformTotal > platformRows.length ? (
      <p data-testid="audit-platform-footer" className={FOOTER_CLASS}>
        Showing the newest {ADMIN_LIST_LIMIT} of {platformTotal} audit entries.
      </p>
    ) : undefined;

  const registryFooter =
    registryTotal !== null && registryTotal > registryRows.length ? (
      <p data-testid="audit-registry-footer" className={FOOTER_CLASS}>
        Showing the newest {ADMIN_LIST_LIMIT} of {registryTotal} registry audit entries.
      </p>
    ) : undefined;

  const filtersApplied = hasAppliedFilters(appliedFilters);

  return (
    <AdminScreenFrame testId="audit-trail-screen" title={TITLE} description={DESCRIPTION}>
      {activeRefusal ? (
        <AccessRefused
          testId="audit-trail-access-refused"
          reason={activeRefusal.reason}
          correlationId={activeRefusal.correlationId}
        />
      ) : (
        <>
          <section
            data-testid="audit-trail-platform"
            aria-labelledby="audit-trail-platform-heading"
            className="flex flex-col gap-3"
          >
            <h3 id="audit-trail-platform-heading" className="text-sm font-semibold text-foreground">
              Platform audit entries
            </h3>
            <AuditFilters onApply={handleApply} onClear={handleClear} />
            <DataTable
              caption="Platform audit entries"
              columns={platformColumns}
              rows={platformRows}
              rowKey={(entry) => entry.id}
              rowTestId="audit-row"
              isLoading={platformQuery.isPending}
              error={platformQuery.error}
              onRetry={() => {
                void platformQuery.refetch();
              }}
              correlationId={correlationIdOf(platformQuery.error)}
              empty={
                <EmptyState
                  testId="audit-platform-empty"
                  title="No audit entries match"
                  description={
                    filtersApplied
                      ? 'No platform audit entries match these filters.'
                      : 'No platform audit entries yet.'
                  }
                />
              }
              footer={platformFooter}
            />
          </section>

          <section
            data-testid="audit-trail-registry"
            aria-labelledby="audit-trail-registry-heading"
            className="flex flex-col gap-3"
          >
            <h3 id="audit-trail-registry-heading" className="text-sm font-semibold text-foreground">
              Model-registry audit entries
            </h3>
            <DataTable
              caption="Model-registry audit entries"
              columns={registryColumns}
              rows={registryRows}
              rowKey={(entry) => entry.id}
              rowTestId="registry-audit-row"
              isLoading={registryQuery.isPending}
              error={registryQuery.error}
              onRetry={() => {
                void registryQuery.refetch();
              }}
              correlationId={correlationIdOf(registryQuery.error)}
              empty={
                <EmptyState
                  testId="audit-registry-empty"
                  title="No registry audit entries yet"
                  description="Model-registry profile and binding changes are recorded here."
                />
              }
              footer={registryFooter}
            />
          </section>

          {inspectId !== null ? (
            <AuditEntryDetailDialog
              open
              entryId={inspectId}
              onOpenChange={handleDetailOpenChange}
              onAccessRefused={handleAccessRefused}
            />
          ) : null}
        </>
      )}
    </AdminScreenFrame>
  );
}

export function AuditTrailScreen() {
  return (
    <RoleGate roles={ADMIN_ROLES}>
      <AuditTrailContent />
    </RoleGate>
  );
}
