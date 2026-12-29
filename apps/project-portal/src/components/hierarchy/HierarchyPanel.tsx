/**
 * HierarchyPanel — the project's rollout groups and releases (task 6.2,
 * design › UI › Project Portal).
 *
 * Rollout groups are sub-projects with an optional own project manager and
 * member sites; a group without an own PM is "Governed by project PM".
 * Releases are execution batches within a group, each carrying its state
 * (`pending` | `released`) and member sites. Reads go through the generated
 * project-management client (contract-first, no hand-written API types) with
 * TanStack Query; every list query carries the ≤30 s fallback poll
 * (`FALLBACK_POLL_MS`, never faster).
 *
 * Every CPQ-supplied string (site names, group names, release ids) renders as
 * a React text node — escaped by construction; no raw HTML injection.
 * Loading skeleton, empty ("No rollout groups yet") and error (TMF Error
 * banner with retry and correlation id) states are covered.
 *
 * The same module hosts the **umbrella roll-up** display: the project's
 * umbrella order (`orderClassification: umbrella`) with its rolled-up state
 * and its child orders (non-revision children referencing the umbrella). The
 * project's linked order ids come from the project-scoped milestone projection
 * (`GET /milestone?customerProjectId=` — PM customer scoping applies), and
 * each order is read by id through the generated product-ordering client
 * (auth-only contract; ids come from the scoped project read, never a global
 * order list). Every request carries the caller's in-memory Cognito JWT and a
 * correlation id; nothing is persisted to browser storage. The product-ordering
 * API base is stack configuration (`VITE_PRODUCT_ORDERING_API_BASE_URL`).
 *
 * Query keys (documented in `lib/events/invalidation.ts`):
 *   ['hierarchyGroups', projectId]    rollout groups of the project
 *   ['hierarchyReleases', projectId]  releases of the project
 *   ['umbrellaRollup', projectId]     umbrella orders + their child orders
 */
import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { createProductOrderingClient } from '@galaxy/api-clients';
import { DataTable, EmptyState, ErrorState, Skeleton, StatusBadge, type ColumnDef } from '@galaxy/ui-kit';
import type { components } from '@galaxy/api-clients/generated/project-management';
import type { components as ProductOrderingComponents } from '@galaxy/api-clients/generated/product-ordering';
import { useAuth } from '@/lib/auth/AuthProvider';
import { useApi } from '@/lib/api/clients';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';

type RolloutGroup = components['schemas']['RolloutGroup'];
type Release = components['schemas']['Release'];
type Milestone = components['schemas']['Milestone'];
type ProductOrder = ProductOrderingComponents['schemas']['ProductOrder'];

const PM_BASE = '/tmf-api/projectManagement/v5';
const PRODUCT_ORDERING_TMF_BASE = '/tmf-api/productOrderingManagement/v5';

/** The generated product-ordering client (openapi-fetch over the contract). */
export type ProductOrderingClient = ReturnType<typeof createProductOrderingClient>;

function correlationIdOf(error: unknown): string | null {
  return error instanceof ApiError ? error.parsed.correlationId : null;
}

/**
 * Resolve the fixed product-ordering API base URL (`VITE_PRODUCT_ORDERING_API_BASE_URL`,
 * stack configuration). Returns null when the deployment has not configured it —
 * the view then renders an explicit unavailable state instead of issuing a
 * request to the wrong host.
 */
function resolveOrderingBaseUrl(): string | null {
  const env = import.meta.env as Record<string, string | undefined>;
  const raw = (env.VITE_PRODUCT_ORDERING_API_BASE_URL ?? '').trim();
  if (raw.length === 0) return null;
  const trimmed = raw.replace(/\/+$/, '');
  const origin = typeof window !== 'undefined' ? window.location.origin : '';
  const absolute = /^https?:\/\//.test(trimmed) ? trimmed : `${origin}${trimmed}`;
  return `${absolute}${PRODUCT_ORDERING_TMF_BASE}`;
}

/**
 * Build the product-ordering client with an auth + correlation fetch wrapper:
 * the caller's in-memory token rides `Authorization` (never browser storage), every
 * request carries an `X-Correlation-Id`, and a non-2xx response becomes a
 * thrown `ApiError` carrying the TMF error body so the view renders the
 * server's message verbatim.
 */
export function createPortalOrderingClient(getAccessToken: () => string | null): ProductOrderingClient {
  const baseUrl = resolveOrderingBaseUrl();
  if (!baseUrl) throw new Error('VITE_PRODUCT_ORDERING_API_BASE_URL is not configured');
  const authFetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const headers = new Headers(init?.headers);
    const token = getAccessToken();
    if (token) headers.set('Authorization', `Bearer ${token}`);
    if (!headers.has('X-Correlation-Id')) headers.set('X-Correlation-Id', crypto.randomUUID());
    const res = await fetch(input, { ...init, headers });
    if (!res.ok) {
      let body: unknown = null;
      try {
        body = await res.clone().json();
      } catch {
        body = null;
      }
      throw new ApiError(parseTmfError(res.status, body, res.headers.get('X-Correlation-Id')));
    }
    return res;
  };
  return createProductOrderingClient(baseUrl, { fetch: authFetch });
}

// ------------------------------------------------------------------ reads

/** The project's rollout groups. */
export function useProjectRolloutGroups(projectId: string) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['hierarchyGroups', projectId],
    queryFn: async (): Promise<RolloutGroup[]> => {
      const { data, error } = await pm.GET(`${PM_BASE}/rolloutGroup`, {
        params: { query: { customerProjectId: projectId, limit: 100 } },
      });
      if (error) throw new Error('listRolloutGroup failed');
      return (data ?? []) as RolloutGroup[];
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(projectId),
  });
}

/** The project's releases (execution batches). */
export function useProjectReleases(projectId: string) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['hierarchyReleases', projectId],
    queryFn: async (): Promise<Release[]> => {
      const { data, error } = await pm.GET(`${PM_BASE}/release`, {
        params: { query: { customerProjectId: projectId, limit: 100 } },
      });
      if (error) throw new Error('listRelease failed');
      return (data ?? []) as Release[];
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(projectId),
  });
}

export interface UmbrellaRollup {
  umbrella: ProductOrder;
  /** Non-revision child orders referencing the umbrella (`orderClassification: child`). */
  children: ProductOrder[];
}

/**
 * The project's umbrella orders and their child orders. The project's linked
 * order ids are read from the project-scoped milestone projection, then each
 * order is read by id from product-ordering (bounded by the project's orders;
 * umbrella-order revisions and child-order revisions are excluded from the
 * roll-up).
 */
export function useUmbrellaRollups(projectId: string, client: ProductOrderingClient | null) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['umbrellaRollup', projectId],
    enabled: Boolean(projectId && client),
    refetchInterval: FALLBACK_POLL_MS,
    queryFn: async (): Promise<UmbrellaRollup[]> => {
      if (!client) return [];
      const milestonesRes = await pm.GET(`${PM_BASE}/milestone`, {
        params: { query: { customerProjectId: projectId, limit: 100 } },
      });
      if (milestonesRes.error) throw new Error('listMilestone failed');
      const milestones = (milestonesRes.data ?? []) as Milestone[];
      const orderIds = [
        ...new Set(
          milestones
            .map((milestone) => milestone.orderId)
            .filter((id): id is string => typeof id === 'string' && id.length > 0),
        ),
      ];
      if (orderIds.length === 0) return [];
      const orders = await Promise.all(
        orderIds.map(async (orderId) => {
          const res = await client.GET('/productOrder/{id}', { params: { path: { id: orderId } } });
          if (res.error) throw new Error(`getProductOrder ${orderId} failed`);
          return res.data as ProductOrder | undefined;
        }),
      );
      const loaded = orders.filter((order): order is ProductOrder => Boolean(order));
      const umbrellas = loaded.filter((order) => order.orderClassification === 'umbrella');
      return umbrellas.map((umbrella) => ({
        umbrella,
        children: loaded.filter(
          (order) =>
            order.orderClassification === 'child' && order.parentOrderReference?.id === umbrella.id,
        ),
      }));
    },
  });
}

// ---------------------------------------------------------------- present

/** Release state badge — never color alone (StatusBadge carries icon + label). */
export function ReleaseStateBadge({ id, state }: { id: string; state: Release['state'] }) {
  return (
    <StatusBadge
      status={state}
      label={state}
      tone={state === 'released' ? 'success' : 'pending'}
      testId={`hierarchy-release-state-${id}`}
    />
  );
}

function siteLabel(site: { id: string; siteCode?: string; siteName?: string }): string {
  return site.siteName ?? site.siteCode ?? site.id;
}

function GroupCard({ group }: { group: RolloutGroup }) {
  const members = group.memberSites ?? [];
  return (
    <article
      data-testid={`hierarchy-group-${group.id}`}
      aria-label={`Rollout group ${group.name}`}
      className="rounded-lg border border-border bg-card px-4 py-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h5 className="text-sm font-semibold text-foreground" data-testid={`hierarchy-group-name-${group.id}`}>
          {group.name}
        </h5>
        <span className="text-xs text-muted-foreground" data-testid={`hierarchy-group-id-${group.id}`}>
          {group.id}
        </span>
      </div>
      <p className="mt-1 text-xs text-muted-foreground" data-testid={`hierarchy-group-manager-${group.id}`}>
        {group.ownProjectManagerUserId ? `Own PM: ${group.ownProjectManagerUserId}` : 'Governed by project PM'}
      </p>
      <p className="mt-2 text-xs font-medium text-foreground">Member sites</p>
      {members.length === 0 ? (
        <p className="text-xs text-muted-foreground" data-testid={`hierarchy-group-members-empty-${group.id}`}>
          No member sites
        </p>
      ) : (
        <ul className="ms-4 list-disc space-y-0.5 text-xs text-foreground">
          {members.map((site) => (
            <li key={site.id} data-testid={`hierarchy-group-site-${site.id}`} className="flex flex-wrap items-center gap-1.5">
              <span>{siteLabel(site)}</span>
              {site.releaseState ? (
                <StatusBadge
                  status={site.releaseState}
                  label={site.releaseState}
                  tone={site.releaseState === 'released' ? 'success' : 'pending'}
                  testId={`hierarchy-group-site-state-${site.id}`}
                />
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </article>
  );
}

const releaseColumns: ColumnDef<Release>[] = [
  { header: 'Release', render: (release) => <code className="text-xs">{release.id}</code> },
  { header: 'State', render: (release) => <ReleaseStateBadge id={release.id} state={release.state} /> },
  {
    header: 'Sites',
    render: (release) => {
      const sites = release.sites ?? [];
      return sites.length === 0 ? '—' : <span>{sites.map((site) => siteLabel(site)).join(', ')}</span>;
    },
  },
];

export function HierarchyPanel({ projectId }: { projectId: string }) {
  const groups = useProjectRolloutGroups(projectId);
  const releases = useProjectReleases(projectId);
  const groupRows = groups.data ?? [];

  return (
    <section aria-labelledby="hierarchy-heading" data-testid="hierarchy-panel" className="flex flex-col gap-4">
      <div>
        <h3 id="hierarchy-heading" className="text-sm font-semibold text-foreground">
          Rollout groups and releases
        </h3>
        <p className="text-xs text-muted-foreground">
          Rollout groups are sub-projects with their own project manager; releases are execution batches that move their
          sites from unreleased to released.
        </p>
      </div>

      <div aria-labelledby="rollout-groups-heading" className="flex flex-col gap-2">
        <h4 id="rollout-groups-heading" className="text-sm font-semibold text-foreground">
          Rollout groups
        </h4>
        {groups.isLoading ? (
          <div data-testid="hierarchy-groups-loading" role="status" aria-label="Loading rollout groups">
            <Skeleton className="h-16 w-full" />
            <Skeleton className="mt-2 h-16 w-2/3" />
          </div>
        ) : groups.error ? (
          <ErrorState
            error={groups.error as Error}
            onRetry={() => void groups.refetch()}
            correlationId={correlationIdOf(groups.error)}
            title="Could not load rollout groups"
            testId="hierarchy-groups-error"
          />
        ) : groupRows.length === 0 ? (
          <EmptyState
            title="No rollout groups yet"
            description="Rollout groups are sub-projects with their own project manager. Create one to organise this project's sites."
            testId="hierarchy-groups-empty"
          />
        ) : (
          <div className="flex flex-col gap-3">
            {groupRows.map((group) => (
              <GroupCard key={group.id} group={group} />
            ))}
          </div>
        )}
      </div>

      <div aria-labelledby="releases-heading" className="flex flex-col gap-2">
        <h4 id="releases-heading" className="text-sm font-semibold text-foreground">
          Releases
        </h4>
        <DataTable
          caption="Releases"
          columns={releaseColumns}
          rows={releases.data ?? []}
          rowKey={(release) => release.id}
          rowTestId="hierarchy-release"
          isLoading={releases.isLoading}
          error={releases.error as Error | null}
          onRetry={() => void releases.refetch()}
          correlationId={correlationIdOf(releases.error)}
          empty={<EmptyState title="No releases yet" description="Releases appear here once created for a rollout group." testId="hierarchy-releases-empty" />}
        />
      </div>
    </section>
  );
}

// ------------------------------------------------------ umbrella roll-up

export interface UmbrellaRollupPanelProps {
  projectId: string;
}

export function UmbrellaRollupPanel({ projectId }: UmbrellaRollupPanelProps) {
  const { getAccessToken } = useAuth();
  const baseConfigured = resolveOrderingBaseUrl() !== null;
  const client = useMemo(
    () => (baseConfigured ? createPortalOrderingClient(getAccessToken) : null),
    [getAccessToken, baseConfigured],
  );
  const rollups = useUmbrellaRollups(projectId, client);
  const rows = rollups.data ?? [];

  return (
    <section aria-labelledby="umbrella-heading" data-testid="umbrella-panel" className="flex flex-col gap-2">
      <div>
        <h3 id="umbrella-heading" className="text-sm font-semibold text-foreground">
          Umbrella roll-up
        </h3>
        <p className="text-xs text-muted-foreground">
          The umbrella order's state rolls up from its child orders. Umbrella-order items are planning scope and are not
          fulfilled directly.
        </p>
      </div>
      {!client ? (
        <EmptyState
          title="Umbrella roll-up unavailable"
          description="The product-ordering API base URL is not configured for this deployment."
          testId="umbrella-unconfigured"
        />
      ) : rollups.isLoading ? (
        <div data-testid="umbrella-loading" role="status" aria-label="Loading umbrella roll-up">
          <Skeleton className="h-20 w-full" />
          <Skeleton className="mt-2 h-12 w-2/3" />
        </div>
      ) : rollups.error ? (
        <ErrorState
          error={rollups.error as Error}
          onRetry={() => void rollups.refetch()}
          correlationId={correlationIdOf(rollups.error)}
          title="Could not load the umbrella roll-up"
          testId="umbrella-error"
        />
      ) : rows.length === 0 ? (
        <EmptyState
          title="No umbrella order"
          description="This project has no umbrella order — its orders are fulfilled directly."
          testId="umbrella-empty"
        />
      ) : (
        <div className="flex flex-col gap-3">
          {rows.map(({ umbrella, children }) => (
            <article
              key={umbrella.id}
              data-testid={`umbrella-order-${umbrella.id}`}
              aria-label={`Umbrella order ${umbrella.id}`}
              className="rounded-lg border border-border bg-card px-4 py-3"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h5 className="text-sm font-semibold text-foreground">
                  Umbrella order <code data-testid={`umbrella-id-${umbrella.id}`}>{umbrella.id}</code>
                </h5>
                <StatusBadge status={umbrella.state} label={umbrella.state} testId={`umbrella-rollup-state-${umbrella.id}`} />
              </div>
              {children.length === 0 ? (
                <p className="mt-2 text-xs text-muted-foreground" data-testid={`umbrella-children-empty-${umbrella.id}`}>
                  No child orders yet
                </p>
              ) : (
                <ul className="mt-2 flex flex-col gap-1.5" aria-label={`Child orders of umbrella ${umbrella.id}`}>
                  {children.map((child) => (
                    <li
                      key={child.id}
                      data-testid={`umbrella-child-${child.id}`}
                      className="flex flex-wrap items-center gap-2 text-xs text-foreground"
                    >
                      <code>{child.id}</code>
                      <StatusBadge
                        status={child.state}
                        label={child.state}
                        testId={`umbrella-child-state-${child.id}`}
                      />
                      <span className="text-muted-foreground">
                        {(child.place ?? [])
                          .map((place) => place.code ?? place.name)
                          .filter((label): label is string => Boolean(label))
                          .join(', ') || '—'}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </article>
          ))}
        </div>
      )}
    </section>
  );
}
