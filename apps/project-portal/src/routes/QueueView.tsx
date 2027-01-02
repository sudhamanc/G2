/**
 * /queue — the unassigned queue (task 10.1; task 5.4 eligible-target picker).
 *
 * DataTable of owner-less projects (customer reference, creation time);
 * claim with a confirm dialog (PM); assign/transfer for PGM/admin limited to
 * oversight scope (the API enforces scope with 403). Live removal on
 * assignment via the mutation's cache patch + the invalidation map.
 *
 * Assign and transfer open `EligibleTargetDialog`: a server-mode searchable
 * list of eligible people (display names and group names); a platform admin
 * additionally gets the user-group tab (the selected group is sent as
 * `targetGroupId`). No field accepts a typed identifier. Refusals render
 * through `RefusalNotice` (message, reason, correlation id; 403 as access
 * refused) and leave the project in the queue; `internalReadOnly` sees no
 * mutating control.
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
import {
  useAssignmentTargets,
  useUnassignedQueue,
  useClaimProject,
  useAssignProject,
  useTransferProject,
  type AssignmentTargetKind,
  type UnassignedQueueEntry,
} from '@/hooks/queries';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useRoles } from '@/lib/auth/AuthProvider';
import { ROLES, hasAnyRole } from '@/lib/roles';
import { RoleGate } from '@/components/RoleGate';
import { EligibleTargetDialog } from '@/components/EligibleTargetDialog';
import { RefusalNotice } from '@/components/RefusalNotice';
import { readOnlyHidden } from '@/lib/readOnlyHidden';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';

function formatDate(value?: string): string {
  if (!value) return '—';
  try {
    return new Date(value).toLocaleString();
  } catch {
    return value;
  }
}

type QueueDialog = { mode: 'assign' | 'transfer'; project: UnassignedQueueEntry };

function QueueContent() {
  const { data: projects, isLoading, error, refetch } = useUnassignedQueue();
  const claim = useClaimProject();
  const assign = useAssignProject();
  const transfer = useTransferProject();
  const groups = useRoles();
  const { can } = useCapabilities();
  const [dialog, setDialog] = useState<QueueDialog | null>(null);
  const [targetKind, setTargetKind] = useState<AssignmentTargetKind>('person');
  const [targetSearch, setTargetSearch] = useState('');
  const targets = useAssignmentTargets({
    customerProjectId: dialog?.project.id,
    kind: targetKind,
    search: targetSearch,
  });

  const isPm = groups.includes(ROLES.customerProjectManager);
  const isPgmOrAdmin = hasAnyRole(groups, [ROLES.programManager, ROLES.admin]);
  const isAdmin = groups.includes(ROLES.admin);

  function openDialog(mode: QueueDialog['mode'], project: UnassignedQueueEntry) {
    setDialog({ mode, project });
    setTargetKind('person');
    setTargetSearch('');
  }

  const columns: ColumnDef<UnassignedQueueEntry>[] = [
    { header: 'Project', render: (p) => p.name },
    { header: 'Customer', render: (p) => p.customerExternalId, cellTestId: 'queue-customer' },
    { header: 'Created', render: (p) => formatDate(p.createdDate) },
    {
      header: 'Actions',
      render: (p) => (
        <div className="flex flex-wrap gap-2">
          {isPm && can(readOnlyHidden.claim) ? (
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
          {isPgmOrAdmin && can(readOnlyHidden.assign) ? (
            <button
              type="button"
              data-testid={`queue-assign-${p.id}`}
              onClick={() => openDialog('assign', p)}
              className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted"
            >
              Assign
            </button>
          ) : null}
          {isPgmOrAdmin && can(readOnlyHidden.transferProject) ? (
            <button
              type="button"
              data-testid={`queue-transfer-${p.id}`}
              onClick={() => openDialog('transfer', p)}
              className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted"
            >
              Transfer
            </button>
          ) : null}
        </div>
      ),
    },
  ];

  // While a dialog is open a refusal renders inside it; once it closes the
  // view-level notice takes over (never two notices with the same test ids).
  const actionError = claim.error ?? (dialog ? null : (assign.error ?? transfer.error));

  return (
    <section aria-labelledby="queue-heading" className="flex flex-col gap-3">
      <div className="flex items-center justify-between">
        <h2 id="queue-heading" className="text-base font-semibold text-foreground">Unassigned queue</h2>
        <span className="text-xs text-muted-foreground" data-testid="queue-poll-interval">
          Fallback poll: {FALLBACK_POLL_MS / 1000}s
        </span>
      </div>
      {actionError ? <RefusalNotice error={actionError} testId="queue-action-error" /> : null}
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
        <EligibleTargetDialog
          open
          onOpenChange={(open) => {
            if (!open) {
              setDialog(null);
              setTargetKind('person');
              setTargetSearch('');
            }
          }}
          title={dialog.mode === 'assign' ? `Assign "${dialog.project.name}"` : `Transfer "${dialog.project.name}"`}
          description={
            dialog.mode === 'assign'
              ? 'Choose an eligible project manager covering this project’s customer. Out-of-scope assignments are refused (TMF 403).'
              : 'Hand this project to another eligible owner. The previous owner loses modify rights immediately.'
          }
          confirmLabel={dialog.mode === 'assign' ? 'Assign' : 'Transfer'}
          testIdPrefix={`queue-${dialog.mode}`}
          allowGroupTarget={isAdmin}
          entries={targets.data ?? []}
          onSearchChange={(kind, search) => {
            setTargetKind(kind);
            setTargetSearch(search);
          }}
          isLoading={targets.isLoading}
          error={targets.error}
          onRetry={() => void targets.refetch()}
          onSubmit={async (target) => {
            const variables =
              'targetOwner' in target
                ? { projectId: dialog.project.id, targetOwner: target.targetOwner }
                : { projectId: dialog.project.id, targetGroupId: target.targetGroupId };
            if (dialog.mode === 'assign') {
              await assign.mutateAsync(variables);
            } else {
              await transfer.mutateAsync(variables);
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
