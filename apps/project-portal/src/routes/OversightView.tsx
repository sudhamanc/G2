/**
 * /oversight — program-manager oversight (task 10.3; task 5.4 owners by name
 * and the eligible-people transfer picker).
 *
 * Lists the supervised PMs' projects (owner, state) with in-scope
 * assign/transfer actions. Projects outside the caller's oversight scope
 * never appear — the API never returns them (the PGM's read scope is its
 * decision-time customer union; design › UI).
 *
 * The owner column renders `ownerDisplayName` (ADV-5): a person's recorded
 * name, email address or identifier as the API resolved it, the owning group's
 * name for a group-owned project, and `unassigned` for an owner-less project.
 * `ownerUserId` is never substituted for a missing label. Transfer opens
 * `EligibleTargetDialog` (searchable list of eligible people; a platform admin
 * additionally gets the user-group tab); refusals render through
 * `RefusalNotice` (message, reason, correlation id; 403 as access refused).
 */
import { useState } from 'react';
import { Link } from '@tanstack/react-router';
import { DataTable, EmptyState, StatusBadge, type ColumnDef } from '@galaxy/ui-kit';
import {
  useAssignmentTargets,
  useOversightProjects,
  useTransferProject,
  type AssignmentTargetKind,
  type CustomerProject,
} from '@/hooks/queries';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useRoles } from '@/lib/auth/AuthProvider';
import { RoleGate } from '@/components/RoleGate';
import { EligibleTargetDialog } from '@/components/EligibleTargetDialog';
import { RefusalNotice } from '@/components/RefusalNotice';
import { ROLES } from '@/lib/roles';
import { readOnlyHidden } from '@/lib/readOnlyHidden';

/** Render a project's owner from the response's display-name fields; never from the identifier. */
function OwnerLabel({ project }: { project: CustomerProject }) {
  const label = project.ownerGroupId
    ? (project.ownerGroupName ?? project.ownerDisplayName)
    : project.ownerDisplayName;
  if (label) return <>{label}</>;
  if (project.ownerUserId) return <>—</>;
  return <em className="text-muted-foreground">unassigned</em>;
}

function OversightContent() {
  const { data: projects, isLoading, error, refetch } = useOversightProjects();
  const transfer = useTransferProject();
  const { can } = useCapabilities();
  const roles = useRoles();
  const isAdmin = roles.includes(ROLES.admin);
  const [transferTarget, setTransferTarget] = useState<CustomerProject | null>(null);
  const [targetKind, setTargetKind] = useState<AssignmentTargetKind>('person');
  const [targetSearch, setTargetSearch] = useState('');
  const targets = useAssignmentTargets({
    customerProjectId: transferTarget?.id,
    kind: targetKind,
    search: targetSearch,
  });

  const columns: ColumnDef<CustomerProject>[] = [
    {
      header: 'Project',
      render: (p) => (
        <Link to="/projects/$projectId" params={{ projectId: p.id }} className="text-primary underline-offset-2 hover:underline">
          {p.name}
        </Link>
      ),
    },
    { header: 'Owner', render: (p) => <OwnerLabel project={p} />, cellTestId: 'oversight-owner' },
    { header: 'State', render: (p) => <StatusBadge status={p.state} testId={`oversight-state-${p.id}`} /> },
    {
      header: 'Actions',
      render: (p) =>
        can(readOnlyHidden.transferProject) ? (
          <button
            type="button"
            data-testid={`oversight-transfer-${p.id}`}
            onClick={() => {
              setTransferTarget(p);
              setTargetKind('person');
              setTargetSearch('');
            }}
            className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted"
          >
            Transfer
          </button>
        ) : null,
    },
  ];

  // While the dialog is open a refusal renders inside it; once it closes the
  // view-level notice takes over (never two notices with the same test ids).
  const actionError = transferTarget ? null : transfer.error;

  return (
    <section aria-labelledby="oversight-heading" className="flex flex-col gap-3">
      <h2 id="oversight-heading" className="text-base font-semibold text-foreground">Oversight — supervised PMs' projects</h2>
      {actionError ? <RefusalNotice error={actionError} testId="oversight-error" /> : null}
      <DataTable
        caption="Projects of supervised project managers"
        columns={columns}
        rows={projects ?? []}
        rowKey={(p) => p.id}
        rowTestId="oversight-row"
        isLoading={isLoading}
        error={error}
        onRetry={refetch}
        empty={
          <EmptyState
            title="No supervised projects"
            description="Projects owned by the project managers you oversee will appear here. Projects outside your scope never do."
          />
        }
      />
      {transferTarget ? (
        <EligibleTargetDialog
          open
          onOpenChange={(open) => {
            if (!open) {
              setTransferTarget(null);
              setTargetKind('person');
              setTargetSearch('');
            }
          }}
          title={`Transfer "${transferTarget.name}"`}
          description="Hand this project to another project manager within your oversight scope. Out-of-scope transfers are refused (TMF 403)."
          confirmLabel="Transfer"
          testIdPrefix="oversight-transfer"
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
                ? { projectId: transferTarget.id, targetOwner: target.targetOwner }
                : { projectId: transferTarget.id, targetGroupId: target.targetGroupId };
            await transfer.mutateAsync(variables);
          }}
        />
      ) : null}
    </section>
  );
}

export function OversightView() {
  return (
    <RoleGate roles={[ROLES.programManager, ROLES.admin]}>
      <OversightContent />
    </RoleGate>
  );
}
