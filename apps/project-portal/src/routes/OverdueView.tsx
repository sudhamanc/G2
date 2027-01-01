/**
 * /overdue — overdue tasks (task 10.3; task 5.4 owners by name).
 *
 * Table of task, project, owner, due date and days past due, scoped per the
 * caller's role by the API (own projects / supervised / all / read-only
 * read). Rows link to the project. The owner cell renders `ownerDisplayName`
 * from the response — never the `owner` identifier.
 */
import { Link } from '@tanstack/react-router';
import { DataTable, EmptyState, StatusBadge, type ColumnDef } from '@galaxy/ui-kit';
import { useOverdueTasks } from '@/hooks/queries';
import { RoleGate } from '@/components/RoleGate';
import { ROLES } from '@/lib/roles';

function OverdueContent() {
  const { data: tasks, isLoading, error, refetch } = useOverdueTasks();

  const columns: ColumnDef<NonNullable<typeof tasks>[number]>[] = [
    { header: 'Task', render: (t) => t.title },
    {
      header: 'Project',
      render: (t) => (
        <Link to="/projects/$projectId" params={{ projectId: t.customerProjectId }} className="text-primary underline-offset-2 hover:underline">
          {t.customerExternalId ?? t.customerProjectId}
        </Link>
      ),
    },
    {
      header: 'Owner',
      render: (t) => {
        if (t.ownerDisplayName) {
          return <span data-testid={`overdue-owner-${t.id}`}>{t.ownerDisplayName}</span>;
        }
        if (t.owner) {
          // The identifier is never shown in place of a missing display name.
          return <span data-testid={`overdue-owner-${t.id}`}>—</span>;
        }
        return (
          <span data-testid={`overdue-owner-${t.id}`}>
            <em className="text-muted-foreground">unassigned</em>
          </span>
        );
      },
    },
    { header: 'Due date', render: (t) => new Date(t.dueDate).toLocaleDateString() },
    {
      header: 'Days past due',
      render: (t) => (
        <span data-testid={`overdue-days-${t.id}`} className="font-medium text-jeopardy">
          {t.daysPastDue}
        </span>
      ),
      align: 'end',
    },
    { header: 'Status', render: (t) => <StatusBadge status={t.status} testId={`overdue-status-${t.id}`} /> },
  ];

  return (
    <section aria-labelledby="overdue-heading" className="flex flex-col gap-3">
      <h2 id="overdue-heading" className="text-base font-semibold text-foreground">Overdue tasks</h2>
      <DataTable
        caption="Overdue tasks scoped to my role"
        columns={columns}
        rows={tasks ?? []}
        rowKey={(t) => t.id}
        rowTestId="overdue-row"
        isLoading={isLoading}
        error={error}
        onRetry={refetch}
        empty={
          <EmptyState
            title="Nothing overdue"
            description="No task past its due date in your scope. Nice."
          />
        }
      />
    </section>
  );
}

export function OverdueView() {
  return (
    <RoleGate roles={[ROLES.customerProjectManager, ROLES.programManager, ROLES.admin, ROLES.internalReadOnly]}>
      <OverdueContent />
    </RoleGate>
  );
}