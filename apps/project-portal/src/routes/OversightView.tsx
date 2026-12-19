/**
 * /oversight — program-manager oversight (task 10.3).
 *
 * Lists the supervised PMs' projects (owner, state) with in-scope
 * assign/transfer actions. Projects outside the caller's oversight scope
 * never appear — the API never returns them (the PGM's read scope is its
 * decision-time customer union; design › UI).
 */
import { useState } from 'react';
import { Link } from '@tanstack/react-router';
import { DataTable, EmptyState, StatusBadge, type ColumnDef } from '@galaxy/ui-kit';
import { useOversightProjects, useTransferProject, type CustomerProject } from '@/hooks/queries';
import { useCapabilities } from '@/hooks/useCapabilities';
import { errorMessage } from '@/lib/api/errors';
import { RoleGate } from '@/components/RoleGate';
import { TargetOwnerDialog } from '@/components/TargetOwnerDialog';
import { ROLES } from '@/lib/roles';
import { readOnlyHidden } from '@/lib/readOnlyHidden';

function OversightContent() {
  const { data: projects, isLoading, error, refetch } = useOversightProjects();
  const transfer = useTransferProject();
  const { can } = useCapabilities();
  const [transferTarget, setTransferTarget] = useState<CustomerProject | null>(null);

  const columns: ColumnDef<CustomerProject>[] = [
    {
      header: 'Project',
      render: (p) => (
        <Link to="/projects/$projectId" params={{ projectId: p.id }} className="text-primary underline-offset-2 hover:underline">
          {p.name}
        </Link>
      ),
    },
    { header: 'Owner', render: (p) => p.ownerUserId ?? <em className="text-muted-foreground">unassigned</em>, cellTestId: 'oversight-owner' },
    { header: 'State', render: (p) => <StatusBadge status={p.state} testId={`oversight-state-${p.id}`} /> },
    {
      header: 'Actions',
      render: (p) =>
        can(readOnlyHidden.transferProject) ? (
          <button
            type="button"
            data-testid={`oversight-transfer-${p.id}`}
            onClick={() => setTransferTarget(p)}
            className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted"
          >
            Transfer
          </button>
        ) : null,
    },
  ];

  return (
    <section aria-labelledby="oversight-heading" className="flex flex-col gap-3">
      <h2 id="oversight-heading" className="text-base font-semibold text-foreground">Oversight — supervised PMs' projects</h2>
      {transfer.error ? (
        <p role="alert" data-testid="oversight-error" className="text-sm text-danger">
          {errorMessage(transfer.error)}
        </p>
      ) : null}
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
        <TargetOwnerDialog
          open
          onOpenChange={(open) => { if (!open) setTransferTarget(null); }}
          title={`Transfer "${transferTarget.name}"`}
          description="Hand this project to another project manager within your oversight scope."
          confirmLabel="Transfer"
          testIdPrefix="oversight-transfer"
          onSubmit={async (targetOwner) => {
            await transfer.mutateAsync({ projectId: transferTarget.id, targetOwner });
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