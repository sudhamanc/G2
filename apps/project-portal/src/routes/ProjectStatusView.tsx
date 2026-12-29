/**
 * ProjectStatusView — Portal `/projects/$projectId/status` (task 3.5;
 * design › UI › Project Portal status view / Queries / States / Error model;
 * LLD-D6; threat-model I1, I4, D1).
 *
 * - No role gate beyond sign-in: the API's `readProjectData` assigned-customer
 *   row scoping is the enforcement. Sites and milestones are read only after
 *   the project read succeeds (`project.isSuccess`) so an unassigned caller
 *   triggers no downstream reads (LLD-D6; threat-model I1).
 * - Header from the project projection (name, customer external id, state
 *   badge, back link); sites table with rolled-up status and services (order
 *   items) with their status and order reference; milestones table with due
 *   date (UTC calendar date), state, jeopardy (label + icon, display-only
 *   over the projection) and reason, and achieved date.
 * - States / precedence: any query 403 (`isAccessRefused`) wins →
 *   `AccessRefused` (reason + correlation id) and no header/tables; then the
 *   project read 404 (rethrown `ApiError`, `project.isSuccess` stays false →
 *   site/milestone queries stay disabled) → `project-not-found`; then any
 *   other project read failure → `ErrorState` with correction id and Retry
 *   refetching every failed query; sites/milestones failures render inside
 *   their own `DataTable` with correlation id and Retry while the rest of the
 *   view stays.
 * - Live: subscribes `/projects/{projectId}` through `subscribeProject` while
 *   open (invalid segments register no subscription and the ≤ 30 s fallback
 *   poll converges). Every projection is rendered as a React text node (no
 *   raw HTML insertion); unknown statuses keep their raw label with the
 *   `pending` tone via `StatusBadge`.
 */
import { useEffect, type ReactNode } from 'react';
import { Link } from '@tanstack/react-router';
import {
  AccessRefused,
  DataTable,
  EmptyState,
  ErrorState,
  Skeleton,
  StatusBadge,
  type ColumnDef,
} from '@galaxy/ui-kit';
import {
  useProject,
  useProjectMilestones,
  useProjectSites,
  type CustomerProject,
  type Milestone,
  type ProjectSite,
  type ProjectionListResult,
} from '@/hooks/queries';
import { useLiveEvents } from '@/lib/events/LiveEventsProvider';
import { ApiError } from '@/lib/api/errors';

const NO_VALUE = '—';
const NETWORK_ERROR_MESSAGE = 'Could not reach the API.';
const PAGE_SIZE = 100;

function formatTimestamp(value?: string | null): string {
  if (!value) return NO_VALUE;
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString();
}

/** UTC calendar date `YYYY-MM-DD` of a date-time string, or `—` when absent/invalid. */
function formatUtcDate(value?: string | null): string {
  if (!value) return NO_VALUE;
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return NO_VALUE;
  return parsed.toISOString().slice(0, 10);
}

/** TMF `ApiError` renders its message; any other failure gets the generic network copy. */
function asDisplayError(error: Error | null): Error | null {
  if (!error) return null;
  return error instanceof ApiError ? error : new Error(NETWORK_ERROR_MESSAGE);
}

function correlationIdOf(error: Error | null): string | null {
  return error instanceof ApiError ? error.parsed.correlationId : null;
}

const SITE_COLUMNS: ColumnDef<ProjectSite>[] = [
  {
    header: 'Site',
    render: (site) => (
      <span data-testid={`project-site-name-${site.id}`}>
        {site.siteName}
        {site.siteCode ? <span className="ms-1 text-xs text-muted-foreground">{site.siteCode}</span> : null}
      </span>
    ),
  },
  {
    header: 'Rolled-up status',
    render: (site) => (
      <StatusBadge status={site.rolledUpStatus} testId={`project-site-status-${site.id}`} />
    ),
  },
  {
    header: 'Services',
    render: (site) => (
      <ul data-testid={`project-site-services-${site.id}`} className="flex flex-col gap-1">
        {(site.services ?? []).map((service) => (
          <li
            key={service.orderItemId}
            data-testid={`project-site-service-${site.id}-${service.orderItemId}`}
            className="flex flex-wrap items-center gap-2"
          >
            <span
              data-testid={`project-site-service-name-${site.id}-${service.orderItemId}`}
              className="text-sm text-foreground"
            >
              {service.name ?? NO_VALUE}
            </span>
            <StatusBadge
              status={service.fulfillmentStatus}
              testId={`project-site-service-status-${site.id}-${service.orderItemId}`}
            />
            <span
              data-testid={`project-site-service-order-${site.id}-${service.orderItemId}`}
              className="text-xs text-muted-foreground"
            >
              {service.orderId}
            </span>
          </li>
        ))}
      </ul>
    ),
  },
  {
    header: 'Last updated',
    render: (site) => (
      <span data-testid={`project-site-updated-${site.id}`}>{formatTimestamp(site.lastUpdated)}</span>
    ),
  },
];

const MILESTONE_COLUMNS: ColumnDef<Milestone>[] = [
  {
    header: 'Milestone',
    render: (milestone) => (
      <span data-testid={`project-milestone-name-${milestone.id}`}>
        {milestone.name ?? NO_VALUE}
      </span>
    ),
  },
  {
    header: 'Due',
    render: (milestone) => (
      <span data-testid={`project-milestone-due-${milestone.id}`}>
        {formatUtcDate(milestone.dueDate)}
      </span>
    ),
  },
  {
    header: 'State',
    render: (milestone) => (
      <StatusBadge status={milestone.state} testId={`project-milestone-state-${milestone.id}`} />
    ),
  },
  {
    header: 'Jeopardy',
    render: (milestone) => (
      <div className="flex flex-col gap-1">
        {milestone.jeopardy === true ? (
          <StatusBadge
            status="jeopardy"
            label="In jeopardy"
            tone="jeopardy"
            testId={`project-milestone-jeopardy-${milestone.id}`}
          />
        ) : (
          <span data-testid={`project-milestone-jeopardy-${milestone.id}`}>{NO_VALUE}</span>
        )}
        {milestone.jeopardyReason ? (
          <span
            data-testid={`project-milestone-jeopardy-reason-${milestone.id}`}
            className="text-xs text-muted-foreground"
          >
            {milestone.jeopardyReason}
          </span>
        ) : null}
      </div>
    ),
  },
  {
    header: 'Achieved',
    render: (milestone) => (
      <span data-testid={`project-milestone-achieved-${milestone.id}`}>
        {milestone.achievedDate ? formatTimestamp(milestone.achievedDate) : NO_VALUE}
      </span>
    ),
  },
];

function totalNote(totalCount: number | null, rowCount: number, noun: string): ReactNode {
  if (totalCount === null || totalCount <= rowCount) return null;
  return (
    <p className="px-3 py-2 text-xs text-muted-foreground">
      Showing the first {PAGE_SIZE} of {totalCount} {noun}.
    </p>
  );
}

function ProjectStatusContent({
  project,
  projectId,
  sites,
  milestones,
}: {
  project: CustomerProject;
  projectId: string;
  sites: ProjectionListResult<ProjectSite>;
  milestones: ProjectionListResult<Milestone>;
}) {
  const siteRows = sites.data ?? [];
  const milestoneRows = milestones.data ?? [];
  return (
    <>
      <header className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-3">
          <h2
            id="project-status-heading"
            data-testid="project-status-name"
            className="text-base font-semibold text-foreground"
          >
            {project.name}
          </h2>
          <StatusBadge status={project.state} testId="project-status-state" />
        </div>
        <p data-testid="project-status-customer" className="text-sm text-muted-foreground">
          Customer: {project.customerExternalId}
        </p>
        <Link
          to="/projects/$projectId"
          params={{ projectId }}
          data-testid="project-status-back"
          className="text-sm text-primary underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
        >
          Back to project
        </Link>
      </header>

      <section
        aria-labelledby="project-sites-heading"
        data-testid="project-sites-section"
        className="flex flex-col gap-2"
      >
        <h3 id="project-sites-heading" className="text-sm font-semibold text-foreground">
          Sites
        </h3>
        <DataTable<ProjectSite>
          caption="Project sites with rolled-up status and services"
          columns={SITE_COLUMNS}
          rows={siteRows}
          rowKey={(site) => site.id}
          rowTestId="project-site-row"
          isLoading={sites.isLoading}
          error={asDisplayError(sites.error)}
          onRetry={() => void sites.refetch()}
          correlationId={correlationIdOf(sites.error)}
          empty={
            <EmptyState
              testId="project-sites-empty"
              title="No sites are registered for this project"
              description="Sites appear once orders for this project are accepted."
            />
          }
          footer={totalNote(sites.totalCount, siteRows.length, 'sites')}
        />
      </section>

      <section
        aria-labelledby="project-milestones-heading"
        data-testid="project-milestones-section"
        className="flex flex-col gap-2"
      >
        <h3 id="project-milestones-heading" className="text-sm font-semibold text-foreground">
          Milestones
        </h3>
        <DataTable<Milestone>
          caption="Project milestones with due date, state and jeopardy"
          columns={MILESTONE_COLUMNS}
          rows={milestoneRows}
          rowKey={(milestone) => milestone.id}
          rowTestId="project-milestone-row"
          isLoading={milestones.isLoading}
          error={asDisplayError(milestones.error)}
          onRetry={() => void milestones.refetch()}
          correlationId={correlationIdOf(milestones.error)}
          empty={
            <EmptyState
              testId="project-milestones-empty"
              title="No milestones for this project"
              description="Milestones appear once orders for this project are accepted."
            />
          }
          footer={totalNote(milestones.totalCount, milestoneRows.length, 'milestones')}
        />
      </section>
    </>
  );
}

export function ProjectStatusView({ projectId }: { projectId: string }) {
  const { subscribeProject } = useLiveEvents();
  const project = useProject(projectId);
  const sites = useProjectSites(projectId, project.isSuccess);
  const milestones = useProjectMilestones(projectId, project.isSuccess);

  // Live: subscribe the project channel while this view is open.
  useEffect(() => subscribeProject(projectId), [projectId, subscribeProject]);

  const queryErrors: (Error | null)[] = [project.error, sites.error, milestones.error];

  // Any 403 wins → AccessRefused with the TMF reason and correlation id and
  // no header or tables.
  const refusal =
    queryErrors.find((error): error is ApiError => error instanceof ApiError && error.isAccessRefused) ??
    null;

  // Unknown project: useProject rethrows the 404 ApiError unchanged (LLD-D6);
  // project.isSuccess stays false so the site/milestone queries stay disabled.
  const projectNotFound = project.error instanceof ApiError && project.error.status === 404;

  // Other project read failure → view-level ErrorState with correlation id and
  // Retry refetching every failed query.
  const projectFailure =
    project.error && refusal === null && !projectNotFound ? asDisplayError(project.error) : null;

  function retryFailedQueries(): void {
    const retries: Promise<unknown>[] = [];
    if (project.isError) retries.push(project.refetch());
    if (sites.isError) retries.push(sites.refetch());
    if (milestones.isError) retries.push(milestones.refetch());
    void Promise.all(retries);
  }

  let body: ReactNode;
  if (refusal) {
    body = (
      <AccessRefused
        message="You do not have permission to view this project."
        reason={refusal.reason}
        correlationId={refusal.parsed.correlationId}
      />
    );
  } else if (projectNotFound) {
    body = (
      <EmptyState
        testId="project-not-found"
        title={`Project ${projectId} was not found`}
        description="Check the project identifier or open the project from your portfolio."
      />
    );
  } else if (projectFailure) {
    body = (
      <ErrorState
        title="Could not load this project"
        error={projectFailure}
        correlationId={correlationIdOf(project.error)}
        onRetry={retryFailedQueries}
      />
    );
  } else if (project.isPending || !project.data) {
    body = (
      <div
        data-testid="project-status-loading"
        role="status"
        aria-label="Loading project status"
        className="flex flex-col gap-3"
      >
        <Skeleton className="h-8 w-1/2" />
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-24 w-full" />
      </div>
    );
  } else {
    body = (
      <ProjectStatusContent
        project={project.data}
        projectId={projectId}
        sites={sites}
        milestones={milestones}
      />
    );
  }

  return (
    <div data-testid="project-status-view" className="flex flex-col gap-4">
      {body}
    </div>
  );
}
