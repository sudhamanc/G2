/**
 * /queue — the unassigned queue (task 10.1).
 *
 * DataTable of owner-less projects (customer reference, creation time);
 * claim with a confirm dialog (PM); assign/transfer for PGM/admin limited to
 * oversight scope (the API enforces scope with 403). Live removal on
 * assignment via the mutation's cache patch + the invalidation map.
 *
 * O-1 (threat-model §7 build note): this view makes NO event-only-liveness
 * claim for the whole queue — a viewer who does not cover a project's
 * customer cannot receive that project's channel events, so third-party
 * queue removals for such rows ride the delivered ≤30 s fallback poll
 * (`FALLBACK_POLL_MS`, asserted ≥ 30 s in the tests) and the follow-ups
 * channel.
 */
import { useState } from 'react';
import { ConfirmAction, DataTable, EmptyState, type ColumnDef } from '@galaxy/ui-kit';
import { useUnassignedQueue, useClaimProject, useAssignProject, useTransferProject, type UnassignedQueueEntry } from '@/hooks/queries';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useRoles } from '@/lib/auth/AuthProvider';
import { ROLES, hasAnyRole } from '@/lib/roles';
import { errorMessage } from '@/lib/api/errors';
import { RoleGate } from '@/components/RoleGate';
import { TargetOwnerDialog } from '@/components/TargetOwnerDialog';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';

function formatDate(value?: string): string {
  if (!value) return '—';
  try {
    return new Date(value).toLocaleString();
  } catch {
    return value;
  }
}

function QueueContent() {
  const { data: projects, isLoading, error, refetch } = useUnassignedQueue();
  const claim = useClaimProject();
  const assign = useAssignProject();
  const transfer = useTransferProject();
  const groups = useRoles();
  const { can } = useCapabilities();
  const [dialog, setDialog] = useState<{ mode: 'assign' | 'transfer'; project: UnassignedQueueEntry } | null>(null);

  const isPm = groups.includes(ROLES.customerProjectManager);
  const isPgmOrAdmin = hasAnyRole(groups, [ROLES.programManager, ROLES.admin]);

  const columns: ColumnDef<UnassignedQueueEntry>[] = [
    { header: 'Project', render: (p) => p.name },
    { header: 'Customer', render: (p) => p.customerExternalId, cellTestId: 'queue-customer' },
    { header: 'Created', render: (p) => formatDate(p.createdDate) },
    {
      header: 'Actions',
      render: (p) => (
        <div className="flex flex-wrap gap-2">
          {isPm && can('claim') ? (
            <ConfirmAction
              label="Claim"
              title={`Claim "${p.name}"?`}
              description="The project will be owned by you and leave the unassigned queue."
              confirmLabel="Claim project"
              triggerTestId={`queue-claim-${p.id}`}
              dialogTestId={`queue-claim-dialog-${p.id}`}
              confirmTestId={`queue-claim-confirm-${p.id}`}
              onConfirm={async () => {
                await claim.mutateAsync(p.id);
              }}
            />
          ) : null}
          {isPgmOrAdmin && can('assign') ? (
            <>
              <button
                type="button"
                data-testid={`queue-assign-${p.id}`}
                onClick={() => setDialog({ mode: 'assign', project: p })}
                className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted"
              >
                Assign
              </button>
              <button
                type="button"
                data-testid={`queue-transfer-${p.id}`}
                onClick={() => setDialog({ mode: 'transfer', project: p })}
                className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted"
              >
                Transfer
              </button>
            </>
          ) : null}
        </div>
      ),
    },
  ];

  return (
    <section aria-labelledby="queue-heading" className="flex flex-col gap-3">
      <div className="flex items-center justify-between">
        <h2 id="queue-heading" className="text-base font-semibold text-foreground">Unassigned queue</h2>
        <span className="text-xs text-muted-foreground" data-testid="queue-poll-interval">
          Fallback poll: {FALLBACK_POLL_MS / 1000}s
        </span>
      </div>
      {claim.error || assign.error || transfer.error ? (
        <p role="alert" data-testid="queue-action-error" className="text-sm text-danger">
          {errorMessage(claim.error ?? assign.error ?? transfer.error)}
        </p>
      ) : null}
      <DataTable
        caption="Unassigned projects"
        columns={columns}
        rows={projects ?? []}
        rowKey={(p) => p.id}
        rowTestId="queue-row"
        isLoading={isLoading}
        error={error}
        onRetry={refetch}
        empty={
          <EmptyState
            title="The queue is clear"
            description="Every project has an owner. New unassigned projects appear here as orders are accepted."
          />
        }
      />
      {dialog ? (
        <TargetOwnerDialog
          open
          onOpenChange={(open) => { if (!open) setDialog(null); }}
          title={dialog.mode === 'assign' ? `Assign "${dialog.project.name}"` : `Transfer "${dialog.project.name}"`}
          description={
            dialog.mode === 'assign'
              ? 'The target must be an active project manager covering this project’s customer. Out-of-scope assignments are refused (TMF 403).'
              : 'Hand this project to another project manager. The previous owner loses modify rights immediately.'
          }
          confirmLabel={dialog.mode === 'assign' ? 'Assign' : 'Transfer'}
          testIdPrefix={`queue-${dialog.mode}`}
          onSubmit={async (targetOwner) => {
            if (dialog.mode === 'assign') {
              await assign.mutateAsync({ projectId: dialog.project.id, targetOwner });
            } else {
              await transfer.mutateAsync({ projectId: dialog.project.id, targetOwner });
            }
          }}
        />
      ) : null}
    </section>
  );
}

export function QueueView() {
  return (
    <RoleGate roles={[ROLES.customerProjectManager, ROLES.programManager, ROLES.admin]}>
      <QueueContent />
    </RoleGate>
  );
}