/**
 * /follow-ups — every signed-in user's workspace (task 10.2; revised-spec
 * scope task 10.8 / OM-PM-42 / D-FOLLOWUPS-CHECKLISTS).
 *
 * Two panels only (owned projects / open or in-progress tasks incl. ad hoc)
 * from the computed `myFollowUps` aggregate — scoped to the caller by the
 * API. Checklist items are excluded from this view. Overdue flags + due
 * dates; links to the project; live add/remove as assignments and tasks
 * change (the per-user channel + the invalidation map + the ≤30 s fallback
 * poll). Owners render `ownerDisplayName` from the response (task 5.4).
 *
 * Stored-XSS check (threat-model S15): task titles render as React text
 * nodes — escaped by construction; there is no `dangerouslySetInnerHTML`
 * anywhere in this view.
 */
import { Link } from '@tanstack/react-router';
import { DataTable, EmptyState, StatusBadge, type ColumnDef } from '@galaxy/ui-kit';
import { useMyFollowUps, type MyFollowUps } from '@/hooks/queries';
import { useAuth } from '@/lib/auth/AuthProvider';
import type { components } from '@galaxy/api-clients/generated/project-management';

type FollowUpProject = components['schemas']['MyFollowUpProject'];
type FollowUpTask = components['schemas']['MyFollowUpTask'];

function Panel({
  title,
  testId,
  children,
}: {
  title: string;
  testId: string;
  children: React.ReactNode;
}) {
  return (
    <section aria-labelledby={`${testId}-heading`} data-testid={testId} className="flex flex-col gap-2">
      <h3 id={`${testId}-heading`} className="text-sm font-semibold text-foreground">{title}</h3>
      {children}
    </section>
  );
}

function ProjectLink({ projectId, children }: { projectId: string; children: React.ReactNode }) {
  return (
    <Link to="/projects/$projectId" params={{ projectId }} className="text-primary underline-offset-2 hover:underline">
      {children}
    </Link>
  );
}

export function FollowUpsView() {
  const { user } = useAuth();
  const userId = user?.sub ?? '';
  const { data, isLoading, error, refetch } = useMyFollowUps(userId);

  if (!data) {
    return (
      <section aria-labelledby="followups-heading" className="flex flex-col gap-4">
        <h2 id="followups-heading" className="text-base font-semibold text-foreground">My follow-ups</h2>
        {error ? (
          <p role="alert" className="text-sm text-danger">Could not load follow-ups. Retry shortly.</p>
        ) : (
          <p className="text-sm text-muted-foreground" role="status">Loading…</p>
        )}
      </section>
    );
  }

  const aggregate = data as MyFollowUps;
  const projectColumns: ColumnDef<FollowUpProject>[] = [
    { header: 'Project', render: (p) => <ProjectLink projectId={p.id}>{p.name}</ProjectLink> },
    { header: 'Customer', render: (p) => p.customerExternalId },
    {
      header: 'Owner',
      render: (p) =>
        p.ownerDisplayName ? (
          <span data-testid={`followup-project-owner-${p.id}`}>{p.ownerDisplayName}</span>
        ) : (
          <span data-testid={`followup-project-owner-${p.id}`}>
            <em className="text-muted-foreground">unassigned</em>
          </span>
        ),
    },
    { header: 'State', render: (p) => <StatusBadge status={p.state} testId={`followup-project-state-${p.id}`} /> },
    { header: 'Readiness', render: (p) => <StatusBadge status={p.executionReadiness ?? 'pending'} testId={`followup-project-readiness-${p.id}`} /> },
  ];
  const taskColumns: ColumnDef<FollowUpTask>[] = [
    { header: 'Task', render: (t) => <ProjectLink projectId={t.customerProjectId}>{t.title}</ProjectLink> },
    {
      header: 'Owner',
      render: (t) =>
        t.ownerDisplayName ? (
          <span data-testid={`followup-task-owner-${t.id}`}>{t.ownerDisplayName}</span>
        ) : (
          <span data-testid={`followup-task-owner-${t.id}`}>
            <em className="text-muted-foreground">unassigned</em>
          </span>
        ),
    },
    { header: 'Status', render: (t) => <StatusBadge status={t.status} testId={`followup-task-status-${t.id}`} /> },
    { header: 'Due', render: (t) => (t.dueDate ? new Date(t.dueDate).toLocaleDateString() : '—') },
    {
      header: 'Overdue',
      render: (t) =>
        t.overdue ? (
          <span data-testid={`followup-overdue-${t.id}`}>
            <StatusBadge status="overdue" label="Overdue" testId={`followup-overdue-badge-${t.id}`} />
          </span>
        ) : (
          <span data-testid={`followup-overdue-${t.id}`}>—</span>
        ),
    },
  ];
  return (
    <section aria-labelledby="followups-heading" className="flex flex-col gap-6">
      <div className="flex items-center justify-between">
        <h2 id="followups-heading" className="text-base font-semibold text-foreground">My follow-ups</h2>
        <button type="button" data-testid="followups-refresh" onClick={() => void refetch()} className="rounded-md border border-border px-2.5 py-1 text-xs hover:bg-muted">
          Refresh
        </button>
      </div>
      <Panel title="Owned projects" testId="followups-panel-projects">
        <DataTable
          caption="Projects I own"
          columns={projectColumns}
          rows={aggregate.projects}
          rowKey={(p) => p.id}
          rowTestId="followup-project-row"
          isLoading={isLoading}
          empty={<EmptyState title="No owned projects" description="Claim a project from the unassigned queue to get started." />}
        />
      </Panel>
      <Panel title="Open or in-progress tasks (including ad hoc)" testId="followups-panel-tasks">
        <DataTable
          caption="Tasks assigned to me"
          columns={taskColumns}
          rows={aggregate.tasks}
          rowKey={(t) => t.id}
          rowTestId="followup-task-row"
          isLoading={isLoading}
          empty={<EmptyState title="No open tasks" description="Tasks assigned to you will appear here." />}
        />
      </Panel>
    </section>
  );
}