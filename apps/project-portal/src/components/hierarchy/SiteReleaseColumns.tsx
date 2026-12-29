/**
 * SiteReleaseColumns — the project's site table with the release lifecycle
 * state and derived change path columns (task 6.2, design › UI › Project
 * Portal; specification `project-management` › "Site release lifecycle state
 * and change path are exposed").
 *
 * - `releaseState` Badge: `unreleased` | `released`.
 * - `changePath` Badge: `inPlace` | `inFlightChange` | `changeOrder` —
 *   derived at read time by the API (never stored, ADR-0036) and rendered as
 *   returned.
 * - Per-site services and rolled-up status come from the site's **released
 *   execution orders only**: the API excludes umbrella-order items from
 *   `services[]` and from `rolledUpStatus`, and this view renders exactly what
 *   the API returns (no synthetic rows).
 *
 * Reads go through the generated project-management client with TanStack
 * Query; the list carries the ≤30 s fallback poll. Site names are CPQ-supplied
 * strings and render as React text nodes (escaped; no raw HTML injection).
 *
 * Query keys (documented in `lib/events/invalidation.ts`):
 *   ['projectSites', projectId]       the project's sites with services + roll-up
 */
import { useQuery } from '@tanstack/react-query';
import { DataTable, EmptyState, StatusBadge, type ColumnDef, type StatusTone } from '@galaxy/ui-kit';
import type { components } from '@galaxy/api-clients/generated/project-management';
import { useApi } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';

type ProjectSite = components['schemas']['ProjectSite'];
type SiteReleaseState = components['schemas']['SiteReleaseState'];
type SiteChangePath = components['schemas']['SiteChangePath'];

const PM_BASE = '/tmf-api/projectManagement/v5';

function correlationIdOf(error: unknown): string | null {
  return error instanceof ApiError ? error.parsed.correlationId : null;
}

/** The project's sites (each with release state, change path, services and roll-up). */
export function useProjectSites(projectId: string) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['projectSites', projectId],
    queryFn: async (): Promise<ProjectSite[]> => {
      const { data, error } = await pm.GET(`${PM_BASE}/projectSite`, {
        params: { query: { customerProjectId: projectId, limit: 100 } },
      });
      if (error) throw new Error('listProjectSite failed');
      return (data ?? []) as ProjectSite[];
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(projectId),
  });
}

// ------------------------------------------------------------- badges

/** Tone for the release lifecycle state — label + icon carry the meaning. */
export function releaseStateTone(state?: SiteReleaseState): StatusTone {
  return state === 'released' ? 'success' : 'pending';
}

/** Tone for the derived change path — label + icon carry the meaning. */
export function changePathTone(path?: SiteChangePath): StatusTone {
  switch (path) {
    case 'inFlightChange':
      return 'info';
    case 'changeOrder':
      return 'jeopardy';
    default:
      return 'pending';
  }
}

export function SiteReleaseStateBadge({ id, releaseState }: { id: string; releaseState?: SiteReleaseState }) {
  const state = releaseState ?? 'unreleased';
  return (
    <StatusBadge
      status={state}
      label={state}
      tone={releaseStateTone(state)}
      testId={`site-release-state-${id}`}
    />
  );
}

export function SiteChangePathBadge({ id, changePath }: { id: string; changePath?: SiteChangePath }) {
  const path = changePath ?? 'inPlace';
  return (
    <StatusBadge status={path} label={path} tone={changePathTone(path)} testId={`site-change-path-${id}`} />
  );
}

// ------------------------------------------------------------- columns

function SiteServices({ site }: { site: ProjectSite }) {
  const services = site.services ?? [];
  if (services.length === 0) return <span className="text-muted-foreground">—</span>;
  return (
    <ul className="flex flex-col gap-1">
      {services.map((service) => (
        <li
          key={`${service.orderId}-${service.orderItemId}`}
          data-testid={`site-service-${service.orderItemId}`}
          className="flex flex-wrap items-center gap-1.5"
        >
          <span>{service.name ?? service.orderItemId}</span>
          <StatusBadge
            status={service.fulfillmentStatus}
            label={service.fulfillmentStatus}
            testId={`site-service-status-${service.orderItemId}`}
          />
        </li>
      ))}
    </ul>
  );
}

/** The site table columns: site, release state, change path, services, roll-up. */
export function siteReleaseColumns(): ColumnDef<ProjectSite>[] {
  return [
    {
      header: 'Site',
      render: (site) => (
        <div className="flex flex-col">
          <span className="font-medium text-foreground">{site.siteName}</span>
          <span className="text-xs text-muted-foreground">{site.siteCode}</span>
        </div>
      ),
    },
    {
      header: 'Release state',
      render: (site) => <SiteReleaseStateBadge id={site.id} releaseState={site.releaseState} />,
    },
    {
      header: 'Change path',
      render: (site) => <SiteChangePathBadge id={site.id} changePath={site.changePath} />,
    },
    {
      header: 'Services (released execution orders)',
      render: (site) => <SiteServices site={site} />,
    },
    {
      header: 'Roll-up',
      render: (site) => (
        <StatusBadge status={site.rolledUpStatus} label={site.rolledUpStatus} testId={`site-rollup-${site.id}`} />
      ),
    },
  ];
}

// --------------------------------------------------------------- panel

export function ProjectSitesPanel({ projectId }: { projectId: string }) {
  const sites = useProjectSites(projectId);
  const columns = siteReleaseColumns();

  return (
    <section aria-labelledby="sites-heading" data-testid="sites-panel" className="flex flex-col gap-2">
      <div>
        <h3 id="sites-heading" className="text-sm font-semibold text-foreground">
          Sites
        </h3>
        <p className="text-xs text-muted-foreground">
          Per-site services and rolled-up status come from the site's released execution orders only — umbrella-order
          items never appear as site services and never change the roll-up.
        </p>
      </div>
      <DataTable
        caption="Project sites"
        columns={columns}
        rows={sites.data ?? []}
        rowKey={(site) => site.id}
        rowTestId="site-row"
        isLoading={sites.isLoading}
        error={sites.error as Error | null}
        onRetry={() => void sites.refetch()}
        correlationId={correlationIdOf(sites.error)}
        empty={
          <EmptyState
            title="No sites yet"
            description="Sites are registered from accepted orders' place references."
            testId="sites-empty"
          />
        }
      />
    </section>
  );
}
