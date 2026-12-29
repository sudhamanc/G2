/**
 * /projects/:projectId — project detail (task 10.4), revised closure refusals
 * (task 10.9).
 *
 * Handoff + closure checklist panels (item state; completing actor +
 * timestamp; complete action with confirmation), gate indication, and the
 * ready-for-execution / close actions — a gate refusal (TMF 409) renders the
 * `openItems[]` named list instead of proceeding; the closure gate's
 * revised-spec refusals render `gate-missing-acceptance`
 * (MissingCustomerAcceptance) and `gate-no-closure-checklist`
 * (NoClosureChecklist) from the 409 reason/message. The reserved
 * `customerAcceptance` item carries the acceptance evidence field
 * (`checklist-acceptance-evidence`). Completing the last mandatory item clears
 * the gate via the checklist event + project refetch. Read-only users see the
 * panels without controls (task 10.5).
 *
 * Stored-XSS check (threat-model S15): checklist labels, evidence refs, task
 * titles and bypass reasons render as React text nodes — escaped by
 * construction; no raw HTML injection in this view.
 */
import { useEffect, useState } from 'react';
import { ConfirmAction, DataTable, EmptyState, ErrorState, Skeleton, StatusBadge, type ColumnDef } from '@galaxy/ui-kit';
import {
  useProject,
  useProjectChecklists,
  useProjectTasks,
  useMarkProjectReady,
  useCloseProject,
  useCompleteChecklistItem,
  useRecallTask,
  useBypassTask,
  useTransferTask,
  type ProjectChecklistItem,
  type ProjectTask,
} from '@/hooks/queries';
import { Link } from '@tanstack/react-router';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useLiveEvents } from '@/lib/events/LiveEventsProvider';
import { ApiError, errorMessage } from '@/lib/api/errors';
import { readOnlyHidden } from '@/lib/readOnlyHidden';
import { AgentChatPanel } from '@galaxy/ui-kit';
import { NotesPanel } from '@/components/notes/NotesPanel';
import { HierarchyPanel, UmbrellaRollupPanel } from '@/components/hierarchy/HierarchyPanel';
import { ProjectSitesPanel } from '@/components/hierarchy/SiteReleaseColumns';

function formatTimestamp(value?: string | null): string {
  if (!value) return '—';
  try {
    return new Date(value).toLocaleString();
  } catch {
    return value;
  }
}

// ------------------------------------------------------------- gate banner

function GateBanners({ readiness, state }: { readiness?: 'pending' | 'ready'; state: 'active' | 'closed' }) {
  return (
    <div className="flex flex-wrap gap-2">
      {state === 'closed' ? (
        <span data-testid="gate-banner-closed" role="status" className="rounded-md bg-cancelled-bg px-3 py-1.5 text-sm font-medium text-cancelled">
          Project closed — every mutation is refused (TMF 409).
        </span>
      ) : readiness === 'ready' ? (
        <span data-testid="gate-banner-ready" role="status" className="rounded-md bg-success-bg px-3 py-1.5 text-sm font-medium text-success">
          Ready for execution.
        </span>
      ) : (
        <span data-testid="gate-banner-pending" role="status" className="rounded-md bg-pending-bg px-3 py-1.5 text-sm font-medium text-pending">
          Not ready for execution yet — the handoff gate counts open mandatory items.
        </span>
      )}
    </div>
  );
}

/** The 409 refusal's named open items (task 10.4: "render the 409's openItems[] named list"). */
function GateOpenItems({ items }: { items: { id: string; label: string }[] }) {
  return (
    <div data-testid="gate-open-items" role="alert" className="rounded-md border border-jeopardy/40 bg-jeopardy-bg px-4 py-3">
      <p className="text-sm font-semibold text-foreground">The gate refused — open mandatory items:</p>
      <ul className="mt-1 list-disc space-y-0.5 ps-5 text-sm text-foreground">
        {items.map((item) => (
          <li key={item.id} data-testid={`gate-open-item-${item.id}`}>
            {item.label}
          </li>
        ))}
      </ul>
      <p className="mt-1 text-xs text-muted-foreground">Complete the items above, then retry.</p>
    </div>
  );
}

/** 409 MissingCustomerAcceptance — the closure refusal names the missing customer acceptance (task 10.9). */
function GateMissingAcceptance({ message }: { message: string }) {
  return (
    <div data-testid="gate-missing-acceptance" role="alert" className="rounded-md border border-jeopardy/40 bg-jeopardy-bg px-4 py-3">
      <p className="text-sm font-semibold text-foreground">Cannot close — customer acceptance is missing.</p>
      <p className="mt-1 text-sm text-foreground">{message}</p>
      <p className="mt-1 text-xs text-muted-foreground">
        Complete the customer-acceptance item (capturing the evidence reference), then retry.
      </p>
    </div>
  );
}

/** 409 NoClosureChecklist — the project has no closure checklist to gate on (task 10.9). */
function GateNoClosureChecklist({ message }: { message: string }) {
  return (
    <div data-testid="gate-no-closure-checklist" role="alert" className="rounded-md border border-jeopardy/40 bg-jeopardy-bg px-4 py-3">
      <p className="text-sm font-semibold text-foreground">Cannot close — the project has no closure checklist.</p>
      <p className="mt-1 text-sm text-foreground">{message}</p>
    </div>
  );
}

/** Render a gate refusal by its 409 reason/message (tasks 10.4, 10.9). */
function GateRefusal({ error }: { error: ApiError }) {
  switch (error.gateRefusal) {
    case 'missing-acceptance':
      return <GateMissingAcceptance message={error.parsed.message} />;
    case 'no-closure-checklist':
      return <GateNoClosureChecklist message={error.parsed.message} />;
    case 'open-items':
      return <GateOpenItems items={error.openItems} />;
    default:
      return (
        <p role="alert" data-testid="gate-action-error" className="text-sm text-danger">
          {error.parsed.message}
        </p>
      );
  }
}

// ---------------------------------------------------------- checklist panel

function ChecklistPanel({
  kind,
  items,
  projectId,
  canComplete,
}: {
  kind: 'handoff' | 'closure';
  items: ProjectChecklistItem[];
  projectId: string;
  canComplete: boolean;
}) {
  const complete = useCompleteChecklistItem();
  const [evidence, setEvidence] = useState('');

  const columns: ColumnDef<ProjectChecklistItem>[] = [
    {
      header: 'Item',
      render: (item) => (
        <span data-testid={`checklist-label-${item.id}`}>
          {item.label}
          {item.mandatory ? <span className="ms-1 text-xs text-muted-foreground">(mandatory)</span> : null}
        </span>
      ),
    },
    {
      header: 'State',
      render: (item) => <StatusBadge status={item.state} testId={`checklist-state-${item.id}`} />,
    },
    {
      header: 'Completed by',
      render: (item) =>
        item.state === 'complete' ? (
          <span data-testid={`checklist-completed-by-${item.id}`}>
            {item.completedByUserId ?? '—'} · {formatTimestamp(item.completedAt)}
          </span>
        ) : (
          '—'
        ),
    },
    {
      header: 'Actions',
      render: (item) => {
        if (item.state !== 'open' || !canComplete) return null;
        const isAcceptance = item.itemKey === 'customerAcceptance';
        return (
          <div className="flex flex-col gap-2">
            {isAcceptance ? (
              <label className="block text-sm">
                <span className="font-medium text-foreground">Evidence reference (customer acceptance)</span>
                <input
                  data-testid="checklist-acceptance-evidence"
                  value={evidence}
                  onChange={(e) => setEvidence(e.target.value)}
                  className="mt-1 w-full max-w-md rounded-md border border-border bg-background px-2 py-1.5 text-sm"
                  placeholder="Document reference captured with the acceptance (optional)"
                />
              </label>
            ) : null}
            <ConfirmAction
              label="Complete"
              title={`Complete "${item.label}"?`}
              description={
                isAcceptance
                  ? 'Completing the customer-acceptance item captures the acceptance record (immutable, archived).'
                  : 'The item will be marked complete with you as the completing actor.'
              }
              confirmLabel="Complete item"
              triggerTestId={`checklist-complete-${item.id}`}
              dialogTestId={`checklist-complete-dialog-${item.id}`}
              confirmTestId={`checklist-complete-confirm-${item.id}`}
              onConfirm={async () => {
                await complete.mutateAsync({
                  itemId: item.id,
                  evidenceReference: isAcceptance && evidence.trim() ? evidence.trim() : undefined,
                });
              }}
            />
          </div>
        );
      },
    },
  ];

  return (
    <section aria-labelledby={`${kind}-checklist-heading`} data-testid={`${kind}-checklist-panel`} className="flex flex-col gap-2">
      <h3 id={`${kind}-checklist-heading`} className="text-sm font-semibold text-foreground capitalize">
        {kind} checklist
      </h3>
      {complete.error ? (
        <p role="alert" data-testid={`${kind}-checklist-error`} className="text-sm text-danger">
          {errorMessage(complete.error)}
        </p>
      ) : null}
      <DataTable
        caption={`${kind} checklist items`}
        columns={columns}
        rows={items}
        rowKey={(item) => item.id}
        rowTestId="checklist-item"
        empty={<EmptyState title={`No ${kind} items`} description="This project has no instantiated checklist of this kind." />}
      />
      <p className="text-xs text-muted-foreground">Project: {projectId}</p>
    </section>
  );
}

// -------------------------------------------------------------- task panel

function TaskPanel({ projectId, tasks }: { projectId: string; tasks: ProjectTask[] }) {
  const { can } = useCapabilities();
  const recall = useRecallTask();
  const bypass = useBypassTask();
  const transfer = useTransferTask();
  const [transferTarget, setTransferTarget] = useState<ProjectTask | null>(null);
  const [targetOwner, setTargetOwner] = useState('');

  const error = recall.error ?? bypass.error ?? transfer.error;

  const columns: ColumnDef<ProjectTask>[] = [
    { header: 'Task', render: (t) => t.title },
    { header: 'Owner', render: (t) => t.owner ?? <em className="text-muted-foreground">unassigned</em> },
    { header: 'Status', render: (t) => <StatusBadge status={t.status} testId={`task-status-${t.id}`} /> },
    { header: 'Due', render: (t) => (t.dueDate ? formatTimestamp(t.dueDate) : '—') },
    {
      header: 'Actions',
      render: (t) => {
        const terminal = t.status === 'completed' || t.status === 'bypassed';
        return (
          <div className="flex flex-wrap gap-2">
            {can(readOnlyHidden.recallTask) && !terminal ? (
              <ConfirmAction
                label="Recall"
                title={`Recall "${t.title}"?`}
                description="The task returns to the project's open pool with no owner."
                confirmLabel="Recall task"
                triggerTestId={`task-recall-${t.id}`}
                dialogTestId={`task-recall-dialog-${t.id}`}
                confirmTestId={`task-recall-confirm-${t.id}`}
                onConfirm={async () => {
                  await recall.mutateAsync({ taskId: t.id, projectId });
                }}
              />
            ) : null}
            {can(readOnlyHidden.bypassTask) && !terminal ? (
              <ConfirmAction
                label="Bypass"
                title={`Bypass "${t.title}"?`}
                description="A bypass leaves open and overdue counts and is never deleted. The reason is recorded with actor and timestamp."
                confirmLabel="Bypass task"
                destructive
                requireReason
                reasonLabel="Bypass reason (mandatory)"
                reasonTestId={`task-bypass-reason-${t.id}`}
                triggerTestId={`task-bypass-${t.id}`}
                dialogTestId={`task-bypass-dialog-${t.id}`}
                confirmTestId={`task-bypass-confirm-${t.id}`}
                onConfirm={async (reason) => {
                  await bypass.mutateAsync({ taskId: t.id, projectId, extra: reason });
                }}
              />
            ) : null}
            {can(readOnlyHidden.transferTask) && !terminal ? (
              <button
                type="button"
                data-testid={`task-transfer-${t.id}`}
                onClick={() => { setTransferTarget(t); setTargetOwner(''); }}
                className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted"
              >
                Transfer
              </button>
            ) : null}
          </div>
        );
      },
    },
  ];

  return (
    <section aria-labelledby="tasks-heading" data-testid="tasks-panel" className="flex flex-col gap-2">
      <h3 id="tasks-heading" className="text-sm font-semibold text-foreground">Tasks</h3>
      {error ? (
        <p role="alert" data-testid="tasks-error" className="text-sm text-danger">
          {errorMessage(error)}
        </p>
      ) : null}
      <DataTable
        caption="Project tasks"
        columns={columns}
        rows={tasks}
        rowKey={(t) => t.id}
        rowTestId="task-row"
        empty={<EmptyState title="No tasks" description="Tasks created on this project will appear here." />}
      />
      {transferTarget ? (
        <div data-testid="task-transfer-dialog" className="rounded-md border border-border bg-card p-4">
          <p className="text-sm font-semibold text-foreground">Transfer "{transferTarget.title}"</p>
          <label className="mt-2 block text-sm">
            <span className="font-medium">Target user (active user id)</span>
            <input
              data-testid="task-transfer-target"
              value={targetOwner}
              onChange={(e) => setTargetOwner(e.target.value)}
              className="mt-1 w-full rounded-md border border-border bg-background px-2 py-1.5 text-sm"
            />
          </label>
          <div className="mt-3 flex gap-2">
            <button
              type="button"
              data-testid="task-transfer-confirm"
              disabled={!targetOwner.trim()}
              onClick={async () => {
                await transfer.mutateAsync({ taskId: transferTarget.id, projectId, extra: targetOwner.trim() });
                setTransferTarget(null);
              }}
              className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground disabled:opacity-50"
            >
              Transfer
            </button>
            <button
              type="button"
              data-testid="task-transfer-cancel"
              onClick={() => setTransferTarget(null)}
              className="rounded-md border border-border px-3 py-1.5 text-sm"
            >
              Cancel
            </button>
          </div>
        </div>
      ) : null}
    </section>
  );
}

// ------------------------------------------------------------ main detail

export function ProjectDetailView({ projectId }: { projectId: string }) {
  const { can } = useCapabilities();
  const { subscribeProject } = useLiveEvents();
  const project = useProject(projectId);
  const checklists = useProjectChecklists(projectId);
  const tasks = useProjectTasks(projectId);
  const markReady = useMarkProjectReady();
  const close = useCloseProject();
  const [gateError, setGateError] = useState<ApiError | null>(null);

  // Live: subscribe the project channel while this view is open (delivered
  // channel, now carrying the three new event types).
  useEffect(() => subscribeProject(projectId), [projectId, subscribeProject]);

  function resetGateError() {
    setGateError(null);
  }

  function handleGateError(err: unknown) {
    setGateError(err instanceof ApiError ? err : null);
  }

  if (project.isLoading) {
    return (
      <div data-testid="project-loading" role="status" className="flex flex-col gap-3">
        <Skeleton className="h-8 w-1/2" />
        <Skeleton className="h-24 w-full" />
      </div>
    );
  }
  if (project.error || !project.data) {
    return <ErrorState error={project.error ?? new Error('Project not found')} onRetry={project.refetch} />;
  }

  const proj = project.data;
  const gateBusy = markReady.isPending || close.isPending;

  return (
    <section aria-labelledby="project-heading" className="flex flex-col gap-6">
      <header className="flex flex-col gap-2">
        <h2 id="project-heading" className="text-base font-semibold text-foreground" data-testid="project-name">
          {proj.name}
        </h2>
        <p className="text-sm text-muted-foreground" data-testid="project-customer">
          Customer: {proj.customerExternalId} · Source: {proj.source}
        </p>
        <div className="flex flex-wrap gap-2">
          <StatusBadge status={proj.state} testId="project-state" />
          <StatusBadge status={proj.executionReadiness ?? 'pending'} label={proj.executionReadiness === 'ready' ? 'Ready' : 'Not ready'} testId="project-readiness" />
        </div>
        <GateBanners readiness={proj.executionReadiness} state={proj.state} />
        <div className="flex flex-wrap items-center gap-4">
          <Link
            to="/projects/$projectId/documents"
            params={{ projectId }}
            className="text-sm font-medium text-foreground underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            data-testid="project-documents-link"
          >
            Documents →
          </Link>
          <Link
            to="/projects/$projectId/status"
            params={{ projectId }}
            className="text-sm font-medium text-foreground underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            data-testid="project-status-link"
          >
            Project status →
          </Link>
        </div>
      </header>

      {/* Gate actions — ready-for-execution and close; a refusal names the open items. */}
      {proj.state === 'active' ? (
        <div className="flex flex-col gap-2">
          <div className="flex flex-wrap gap-2">
            {can(readOnlyHidden.readyForExecution) ? (
              <ConfirmAction
                label="Mark ready for execution"
                title="Mark this project ready for execution?"
                description="The handoff gate counts open mandatory items inside the gate transaction. Open items refuse the transition and are named."
                confirmLabel="Mark ready"
                triggerTestId="ready-for-execution"
                dialogTestId="ready-dialog"
                confirmTestId="ready-confirm"
                onConfirm={async () => {
                  resetGateError();
                  try {
                    await markReady.mutateAsync(projectId);
                  } catch (err) {
                    handleGateError(err);
                    throw err;
                  }
                }}
              />
            ) : null}
            {can(readOnlyHidden.closeProject) ? (
              <ConfirmAction
                label="Close project"
                title="Close this project?"
                description="The closure gate counts open mandatory closure items. A closed project rejects every further mutation."
                confirmLabel="Close project"
                destructive
                triggerTestId="close-project"
                dialogTestId="close-dialog"
                confirmTestId="close-confirm"
                onConfirm={async () => {
                  resetGateError();
                  try {
                    await close.mutateAsync(projectId);
                  } catch (err) {
                    handleGateError(err);
                    throw err;
                  }
                }}
              />
            ) : null}
          </div>
          {gateError ? <GateRefusal error={gateError} /> : null}
          {markReady.isSuccess || close.isSuccess ? (
            <p role="status" data-testid="gate-action-success" className="text-sm text-success">
              Done — the project state refreshed.
            </p>
          ) : null}
          {gateBusy ? <p className="text-xs text-muted-foreground" role="status">Working…</p> : null}
        </div>
      ) : null}

      {/* Project hierarchy: rollout groups and releases, site release state
          and change path, umbrella roll-up (task 6.2). */}
      <HierarchyPanel projectId={projectId} />
      <ProjectSitesPanel projectId={projectId} />
      <UmbrellaRollupPanel projectId={projectId} />

      {/* Checklist panels. */}
      <div className="grid gap-6 md:grid-cols-2">
        <ChecklistPanel
          kind="handoff"
          projectId={projectId}
          items={checklists.data?.handoffItems ?? []}
          canComplete={can(readOnlyHidden.checklistComplete) && proj.state === 'active'}
        />
        <ChecklistPanel
          kind="closure"
          projectId={projectId}
          items={checklists.data?.closureItems ?? []}
          canComplete={can(readOnlyHidden.checklistComplete) && proj.state === 'active'}
        />
      </div>

      <TaskPanel projectId={projectId} tasks={tasks.data ?? []} />

      {/* Project-level notes panel (task 6.5). Site/order notes panels mount
          the same component on the site and order pages when those land. */}
      <NotesPanel target={{ customerProjectId: projectId }} targetKey="project" title="Project notes" />

      <AgentChatPanel projectId={projectId} />
    </section>
  );
}