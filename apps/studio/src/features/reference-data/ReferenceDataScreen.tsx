/**
 * ReferenceDataScreen — the shared reference-data registry screen,
 * parameterized by component (design › UI: one implementation, two component
 * scopes). The segmented control switches the type enum, the generated client
 * and the API base; everything else is identical.
 *
 * States (galaxy-ui quality bar): loading skeleton on the list; empty state
 * with the create CTA; error state with retry and the request's correlation
 * id; permission-denied affordances gated from `cognito:groups` (the server's
 * Cedar decision remains the ONLY enforcement — a server 403 still renders
 * the TMF error message).
 */
import { useState } from 'react';
import { ConfirmAction, DataTable, EmptyState, StatusBadge, type ColumnDef } from '@galaxy/ui-kit';
import { useAuth } from '@/lib/auth/AuthProvider';
import { ApiError } from '@/lib/api/errors';
import { REFERENCE_DATA_MANAGE_ROLES } from '@/lib/roles';
import {
  REFERENCE_DATA_COMPONENTS,
  type ReferenceDataComponent,
} from './referenceDataConfig';
import {
  useReferenceDataList,
  useRetireReferenceData,
  type ReferenceDataEntry,
} from './useReferenceData';
import { ReferenceDataFormDialog } from './ReferenceDataFormDialog';

const COMPONENT_LABELS: Record<ReferenceDataComponent, string> = {
  'product-catalog': 'Product catalog',
  'service-catalog': 'Service catalog',
};

function formatUpdatedAt(value: string | undefined): string {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

export function ReferenceDataScreen() {
  const [component, setComponent] = useState<ReferenceDataComponent>('product-catalog');
  const [statusFilter, setStatusFilter] = useState<'' | 'active' | 'retired'>('');
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editing, setEditing] = useState<ReferenceDataEntry | undefined>(undefined);
  const { user } = useAuth();
  const canManage = (user?.roles ?? []).some((role) => REFERENCE_DATA_MANAGE_ROLES.includes(role));

  const list = useReferenceDataList(component, statusFilter ? { status: statusFilter } : {});
  const retire = useRetireReferenceData(component);

  const correlationId = list.error instanceof ApiError ? list.error.parsed.correlationId : null;

  function openCreate() {
    setEditing(undefined);
    setDialogOpen(true);
  }

  function openEdit(entry: ReferenceDataEntry) {
    setEditing(entry);
    setDialogOpen(true);
  }

  const columns: ColumnDef<ReferenceDataEntry>[] = [
    { header: 'Type', render: (row) => row.type, cellTestId: 'reference-data-col-type' },
    {
      header: 'Code',
      // Additive hook: the design pins row/status testids on the entry `id`
      // (UUID); this code-keyed cell hook gives e2e a human-readable target.
      render: (row) => <code className="text-xs" data-testid={`reference-data-code-${row.code}`}>{row.code}</code>,
      cellTestId: 'reference-data-col-code',
    },
    { header: 'Name', render: (row) => row.name, cellTestId: 'reference-data-col-name' },
    {
      header: 'Status',
      render: (row) => (
        <StatusBadge
          status={row.status}
          tone={row.status === 'active' ? 'success' : 'cancelled'}
          testId={`reference-data-status-${row.id}`}
        />
      ),
      cellTestId: 'reference-data-col-status',
    },
    { header: 'Updated', render: (row) => formatUpdatedAt(row.updatedAt), cellTestId: 'reference-data-col-updated' },
    {
      header: 'Actions',
      render: (row) =>
        canManage ? (
          <div className="flex items-center gap-2">
            <button
              type="button"
              data-testid={`reference-data-edit-${row.id}`}
              onClick={() => openEdit(row)}
              className="rounded-md border border-border px-2.5 py-1 text-xs font-medium hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              Edit
            </button>
            {row.status === 'active' ? (
              <ConfirmAction
                label="Retire"
                destructive
                title={`Retire ${row.code}?`}
                description="Retired entries cannot be reactivated. The entry stays readable with its status exposed, and consumers enforce active-only references."
                confirmLabel="Retire entry"
                triggerTestId={`reference-data-retire-${row.id}`}
                dialogTestId={`reference-data-retire-dialog-${row.id}`}
                confirmTestId="reference-data-confirm-retire"
                onConfirm={async () => {
                  await retire.mutateAsync(row.id);
                }}
              />
            ) : null}
          </div>
        ) : null,
      cellTestId: 'reference-data-col-actions',
    },
  ];

  return (
    <div data-testid="reference-data-screen" className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold text-foreground">Reference data</h2>
          <p className="text-sm text-muted-foreground">
            Operational vocabulary maintained without a code release. Entries are retired, never deleted.
          </p>
        </div>
        <div
          data-testid="reference-data-component-toggle"
          role="group"
          aria-label="Component scope"
          className="inline-flex rounded-md border border-border p-0.5"
        >
          {REFERENCE_DATA_COMPONENTS.map((scope) => (
            <button
              key={scope}
              type="button"
              data-testid={`reference-data-component-${scope === 'product-catalog' ? 'product' : 'service'}`}
              aria-pressed={component === scope}
              onClick={() => setComponent(scope)}
              className={
                component === scope
                  ? 'rounded bg-primary px-3 py-1 text-sm font-medium text-primary-foreground'
                  : 'rounded px-3 py-1 text-sm text-foreground hover:bg-muted'
              }
            >
              {COMPONENT_LABELS[scope]}
            </button>
          ))}
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <label className="flex items-center gap-2 text-sm text-muted-foreground" htmlFor="reference-data-status-filter-label">
          Status
          <select
            id="reference-data-status-filter-label"
            data-testid="reference-data-status-filter"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value as '' | 'active' | 'retired')}
            className="rounded-md border border-border bg-background px-2 py-1 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          >
            <option value="">All statuses</option>
            <option value="active">Active</option>
            <option value="retired">Retired</option>
          </select>
        </label>
      </div>

      {!canManage ? (
        <p
          data-testid="reference-data-permission-note"
          className="rounded-md border border-border bg-muted/60 px-3 py-2 text-sm text-muted-foreground"
        >
          Read-only: creating, editing and retiring reference data requires the order-operations or admin role.
          (The server enforces this — the UI only mirrors it.)
        </p>
      ) : null}

      <div data-testid="reference-data-list">
        <DataTable
          caption={`Reference data entries — ${COMPONENT_LABELS[component]} scope`}
          columns={columns}
          rows={list.data ?? []}
          rowKey={(row) => row.id}
          rowTestId="reference-data-row"
          isLoading={list.isPending}
          error={list.error}
          onRetry={() => void list.refetch()}
          correlationId={correlationId}
          empty={
            <EmptyState
              title={`No ${component === 'product-catalog' ? 'product' : 'service'} reference data yet`}
              description="Create the first entry for this component. Types are fixed per component; entries within a type are pure data."
              testId="reference-data-empty-state"
              action={
                canManage ? (
                  <button
                    type="button"
                    data-testid="reference-data-empty-create"
                    onClick={openCreate}
                    className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
                  >
                    Create entry
                  </button>
                ) : null
              }
            />
          }
        />
      </div>

      {canManage ? (
        <div>
          <button
            type="button"
            data-testid="reference-data-create-button"
            onClick={openCreate}
            className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          >
            Create entry
          </button>
        </div>
      ) : null}

      <ReferenceDataFormDialog
        open={dialogOpen}
        onOpenChange={setDialogOpen}
        component={component}
        entry={editing}
      />
    </div>
  );
}
