/**
 * /group-queue — the group queues (task 5.3; project-portal spec "Group queues
 * and group assignment in the portal"; design › UI › Project Portal).
 *
 * Lists the caller's covered group queues from `GET /groupQueue` — the API row
 * filters to the caller's member ∪ administered groups (every group for a
 * platform admin) and refuses any other caller with a 403 rendered as
 * `AccessRefused`. A segmented selector over the returned owning group names
 * narrows the list to one group; the default shows every returned queue grouped
 * by owning group name. Columns are the summary only (project, customer
 * reference, owning group, created date) — no sites, tasks or other project
 * detail (the queue grants no project access).
 *
 * Actions per row are gated by `useCapabilities().can(...)`:
 * - Claim (`ConfirmAction`) for a customerProjectManager holder;
 * - Assign (`EligibleTargetDialog`) for a customerProjectManager holder (a
 *   group admin is a user-group administrator whose token carries the
 *   project-manager role, so the role is the rendering gate) or a platform
 *   admin; the platform admin's dialog additionally offers the user-group
 *   tab;
 * - Transfer (`EligibleTargetDialog`) for a platform admin only.
 * Group/role affordances gate rendering only — the API's Cedar decision is the
 * enforcement (a plain member's assign is a 403 refusal rendered through
 * `RefusalNotice`); `internalReadOnly` sees no mutating control.
 *
 * After claim/assign/transfer the ownership hooks invalidate `['groupQueue']`,
 * `['queue']`, `['followUps']`, `['oversight']`, `['overdue']` and
 * `['project', projectId]`, so the assigning user's own view updates without a
 * reload. Another viewer's open queue converges on the delivered ≤ 30 s
 * fallback poll (`FALLBACK_POLL_MS`) — no event-only liveness is claimed here.
 *
 * Stored-XSS check (threat-model B11): every server string renders as a React
 * text node; this view injects no raw HTML.
 */
import { useMemo, useState } from 'react';
import { Link } from '@tanstack/react-router';
import {
  AccessRefused,
  ConfirmAction,
  DataTable,
  EmptyState,
  type ColumnDef,
} from '@galaxy/ui-kit';
import {
  useAssignmentTargets,
  useAssignProject,
  useClaimProject,
  useGroupQueue,
  useTransferProject,
  type AssignmentTargetKind,
  type GroupQueueEntry,
} from '@/hooks/queries';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useRoles } from '@/lib/auth/AuthProvider';
import { ROLES } from '@/lib/roles';
import { readOnlyHidden } from '@/lib/readOnlyHidden';
import { ApiError } from '@/lib/api/errors';
import { EligibleTargetDialog } from '@/components/EligibleTargetDialog';
import { RefusalNotice } from '@/components/RefusalNotice';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';

type TargetMode = 'assign' | 'transfer';

interface TargetDialogState {
  mode: TargetMode;
  project: GroupQueueEntry;
  kind: AssignmentTargetKind;
  search: string;
}

function formatDate(value?: string): string {
  if (!value) return '—';
  try {
    return new Date(value).toLocaleString();
  } catch {
    return value;
  }
}

function segmentButtonClass(active: boolean): string {
  return active
    ? 'rounded-md border border-border bg-muted px-3 py-1.5 text-sm font-medium text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary'
    : 'rounded-md border border-border bg-card px-3 py-1.5 text-sm text-muted-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
}

export function GroupQueueView() {
  const { data, isLoading, error, refetch } = useGroupQueue();
  const { can } = useCapabilities();
  const roles = useRoles();
  const claim = useClaimProject();
  const assign = useAssignProject();
  const transfer = useTransferProject();
  const [selectedGroup, setSelectedGroup] = useState<string | null>(null);
  const [dialog, setDialog] = useState<TargetDialogState | null>(null);

  // Eligible targets for the open dialog only (disabled while no dialog is
  // open or the scope is empty — the hook sends no request then).
  const targets = useAssignmentTargets({
    customerProjectId: dialog?.project.id,
    kind: dialog?.kind ?? 'person',
    search: dialog?.search ?? '',
  });

  const rows = useMemo(() => data ?? [], [data]);
  const groupNames = useMemo(
    () => Array.from(new Set(rows.map((row) => row.ownerGroupName))).sort((a, b) => a.localeCompare(b)),
    [rows],
  );
  const activeGroup = selectedGroup !== null && groupNames.includes(selectedGroup) ? selectedGroup : null;
  const filteredRows = useMemo(() => {
    const scoped = activeGroup === null ? rows : rows.filter((row) => row.ownerGroupName === activeGroup);
    return [...scoped].sort((a, b) => {
      const byGroup = a.ownerGroupName.localeCompare(b.ownerGroupName);
      if (byGroup !== 0) return byGroup;
      return a.createdDate.localeCompare(b.createdDate);
    });
  }, [rows, activeGroup]);

  const isPm = roles.includes(ROLES.customerProjectManager);
  const isAdmin = roles.includes(ROLES.admin);
  // Claim: project-manager holders. Assign: project-manager holders (a group
  // admin carries this role) or platform admins. Transfer: platform admins.
  const showClaim = isPm && can(readOnlyHidden.claim);
  const showAssign = (isPm || isAdmin) && can(readOnlyHidden.assign);
  const showTransfer = isAdmin && can(readOnlyHidden.transferProject);

  const header = (
    <div className="flex items-center justify-between">
      <h2 id="group-queue-heading" className="text-base font-semibold text-foreground">
        Group queues
      </h2>
      <span className="text-xs text-muted-foreground" data-testid="group-queue-poll-interval">
        Fallback poll: {FALLBACK_POLL_MS / 1000}s
      </span>
    </div>
  );

  // Any 403 on the queue read → AccessRefused with the TMF reason and
  // correlation id and no queue entries (spec: other callers see no group queue).
  const refusal = error instanceof ApiError && error.isAccessRefused ? error : null;
  if (refusal) {
    return (
      <section aria-labelledby="group-queue-heading" className="flex flex-col gap-3">
        {header}
        <AccessRefused
          message="You do not have permission to view a group queue."
          reason={refusal.reason}
          correlationId={refusal.parsed.correlationId}
        />
      </section>
    );
  }

  const columns: ColumnDef<GroupQueueEntry>[] = [
    {
      header: 'Project',
      cellTestId: 'group-queue-project',
      render: (entry) => (
        <Link
          to="/projects/$projectId"
          params={{ projectId: entry.id }}
          className="text-primary underline-offset-2 hover:underline"
        >
          {entry.name}
        </Link>
      ),
    },
    { header: 'Customer', cellTestId: 'group-queue-customer', render: (entry) => entry.customerExternalId },
    { header: 'Owning group', cellTestId: 'group-queue-owning-group', render: (entry) => entry.ownerGroupName },
    { header: 'Created', cellTestId: 'group-queue-created', render: (entry) => formatDate(entry.createdDate) },
    {
      header: 'Actions',
      render: (entry) => (
        <div className="flex flex-wrap gap-2">
          {showClaim ? (
            <ConfirmAction
              label="Claim"
              title={`Claim "${entry.name}"?`}
              description="The project will be owned by you and leave this group's queue."
              confirmLabel="Claim project"
              triggerTestId={`group-queue-claim-${entry.id}`}
              dialogTestId={`group-queue-claim-dialog-${entry.id}`}
              confirmTestId={`group-queue-claim-confirm-${entry.id}`}
              onConfirm={async () => {
                await claim.mutateAsync(entry.id);
              }}
            />
          ) : null}
          {showAssign ? (
            <button
              type="button"
              data-testid={`group-queue-assign-${entry.id}`}
              onClick={() => setDialog({ mode: 'assign', project: entry, kind: 'person', search: '' })}
              className="rounded-md border border-border bg-card px-3 py-1.5 text-sm font-medium text-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              Assign
            </button>
          ) : null}
          {showTransfer ? (
            <button
              type="button"
              data-testid={`group-queue-transfer-${entry.id}`}
              onClick={() => setDialog({ mode: 'transfer', project: entry, kind: 'person', search: '' })}
              className="rounded-md border border-border bg-card px-3 py-1.5 text-sm font-medium text-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              Transfer
            </button>
          ) : null}
        </div>
      ),
    },
  ];

  return (
    <section aria-labelledby="group-queue-heading" className="flex flex-col gap-3">
      {header}
      {groupNames.length > 0 ? (
        <div
          role="group"
          aria-label="Filter by owning user group"
          data-testid="group-queue-group-selector"
          className="flex flex-wrap gap-1"
        >
          <button
            type="button"
            data-testid="group-queue-group-all"
            aria-pressed={activeGroup === null}
            onClick={() => setSelectedGroup(null)}
            className={segmentButtonClass(activeGroup === null)}
          >
            All groups
          </button>
          {groupNames.map((name) => (
            <button
              key={name}
              type="button"
              data-testid={`group-queue-group-${name}`}
              aria-pressed={activeGroup === name}
              onClick={() => setSelectedGroup(name)}
              className={segmentButtonClass(activeGroup === name)}
            >
              {name}
            </button>
          ))}
        </div>
      ) : null}
      {claim.error ? <RefusalNotice error={claim.error} /> : null}
      <DataTable
        caption="Projects waiting in the caller's group queues"
        columns={columns}
        rows={filteredRows}
        rowKey={(entry) => entry.id}
        rowTestId="group-queue-row"
        isLoading={isLoading}
        error={error}
        onRetry={refetch}
        correlationId={error instanceof ApiError ? error.parsed.correlationId : null}
        empty={
          <EmptyState
            title="No projects are waiting in a group queue"
            description="Projects assigned to a group you belong to or administer wait here until a member claims them or a group admin assigns them."
          />
        }
      />
      {dialog ? (
        <EligibleTargetDialog
          open
          onOpenChange={(open) => {
            if (!open) setDialog(null);
          }}
          title={
            dialog.mode === 'assign'
              ? `Assign "${dialog.project.name}"`
              : `Transfer "${dialog.project.name}"`
          }
          description={
            dialog.mode === 'assign'
              ? 'Choose an eligible member of the group. Only eligible people are offered; out-of-scope assignments are refused.'
              : 'Hand this project to another eligible person or user group.'
          }
          confirmLabel={dialog.mode === 'assign' ? 'Assign' : 'Transfer'}
          testIdPrefix={`group-queue-${dialog.mode}`}
          allowGroupTarget={isAdmin}
          entries={targets.data ?? []}
          onSearchChange={(kind, search) =>
            setDialog((current) => (current ? { ...current, kind, search } : current))
          }
          isLoading={targets.isLoading}
          error={targets.error}
          onRetry={() => void targets.refetch()}
          onSubmit={async (target) => {
            const variables =
              'targetOwner' in target
                ? { projectId: dialog.project.id, targetOwner: target.targetOwner }
                : { projectId: dialog.project.id, targetGroupId: target.targetGroupId };
            if (dialog.mode === 'assign') await assign.mutateAsync(variables);
            else await transfer.mutateAsync(variables);
          }}
        />
      ) : null}
    </section>
  );
}
