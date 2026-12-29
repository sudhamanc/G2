/**
 * Task 3.4 — Portal query hooks over the generated project-management client
 * (design › UI › Queries, cache keys and fallback; threat-model S1, I1, I4, D1).
 *
 * Verifies:
 * - `useProject` success path (key, poll, path) is unchanged and every failure
 *   rethrows the `ApiError` unchanged (status, reason, correlation id);
 * - `useProjectSites` / `useProjectMilestones` call the exact generated
 *   operations with `{ customerProjectId, limit: 100 }`, their exact keys and
 *   the ≤ 30 s fallback poll (`FALLBACK_POLL_MS`), preserve projection order
 *   and surface `X-Total-Count` from the raw response;
 * - both list hooks are disabled while the project query is not successful
 *   (`enabled = Boolean(projectId) && enabled`) so an unassigned caller
 *   triggers no site/milestone reads;
 * - 403/404/503 `ApiError`s from any read are rethrown unchanged.
 */
import type { ReactElement } from 'react';
import { QueryClient, QueryClientProvider, type UseQueryResult } from '@tanstack/react-query';
import { render, waitFor } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { components } from '@galaxy/api-clients/generated/project-management';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import { ClientsProvider, type GalaxyClients, type ProjectManagementClient } from '@/lib/api/clients';
import {
  fakeIdentityClient,
  fakePmClient,
  milestoneFixture,
  projectFixture,
  siteFixture,
  type FakeCall,
  type FakeClient,
} from '@/test/helpers';
import {
  useProject,
  useProjectMilestones,
  useProjectSites,
  type ProjectionListResult,
} from '@/hooks/queries';

type CustomerProject = components['schemas']['CustomerProject'];
type ProjectSite = components['schemas']['ProjectSite'];
type Milestone = components['schemas']['Milestone'];

const PROJ1 = projectFixture({ id: 'proj-1', name: 'Acme rollout', customerExternalId: 'ext-cust-9', state: 'active' });
const SITE_A = siteFixture({ id: 'site-a' });
const SITE_B = siteFixture({ id: 'site-b' });
const MS1 = milestoneFixture({ id: 'ms-1' });
const MS2 = milestoneFixture({ id: 'ms-2' });
const CUSTOMER_PROJECT_PATH = '/tmf-api/projectManagement/v5/customerProject/{id}';
const SITES_PATH = '/tmf-api/projectManagement/v5/projectSite';
const MILESTONE_PATH = '/tmf-api/projectManagement/v5/milestone';

/** A generated-client GET response shape with a raw header value. */
function responseWithHeader<T>(data: T[], headerValue: string | null): { data: T[]; response: Response } {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  if (headerValue !== null) headers.set('X-Total-Count', headerValue);
  return { data, response: new Response(null, { status: 200, headers }) };
}

/** A generated-client GET response shape with a raw `X-Total-Count` header. */
function responseWithTotal<T>(data: T[], total: number | null): { data: T[]; response: Response } {
  return responseWithHeader(data, total === null ? null : String(total));
}

type TmfErrorResult = { error: Record<string, unknown> };

/** A TMF-shaped error result; the fake client throws it as an `ApiError`. */
function tmfError(status: number, reason: string, correlationId: string): TmfErrorResult {
  return {
    error: {
      status,
      code: reason,
      reason,
      message: `${reason} from project-management`,
      correlationId,
    },
  };
}

interface CapturedHandle<T> {
  latest: () => T | undefined;
  calls: FakeCall[];
  queryClient: QueryClient;
}

function renderHookTree<T>(
  client: ProjectManagementClient,
  element: (capture: (value: T) => void) => ReactElement,
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } }),
  calls: FakeCall[] = [],
): CapturedHandle<T> {
  let latest: T | undefined;
  render(
    <QueryClientProvider client={queryClient}>
      <ClientsProvider clients={{ pm: client, identity: fakeIdentityClient() } satisfies GalaxyClients}>
        {element((value) => {
          latest = value;
        })}
      </ClientsProvider>
    </QueryClientProvider>,
  );
  return { latest: () => latest, calls, queryClient };
}

function renderQueryHook<T>(
  element: (capture: (value: T) => void) => ReactElement,
  pm: FakeClient,
): CapturedHandle<T> {
  return renderHookTree<T>(pm.client, element, undefined, pm.calls);
}

/** Build an `ApiError` carrying the TMF fields (status, reason, correlation id). */
function apiErrorOf(status: number, reason: string, correlationId: string): ApiError {
  return new ApiError(
    parseTmfError(
      status,
      { code: reason, reason, message: `${reason} from project-management` },
      correlationId,
    ),
  );
}

/** A client whose generated GET resolves `{ error: ApiError }` instead of
 *  throwing from the fetch wrapper (the other return shape openapi-fetch allows). */
function resolvingErrorClient(error: ApiError): ProjectManagementClient {
  return {
    GET: async () => ({ data: undefined, error }),
  } as unknown as ProjectManagementClient;
}

function asApiError(error: unknown): ApiError {
  expect(error).toBeInstanceOf(ApiError);
  if (!(error instanceof ApiError)) throw new Error('expected an ApiError');
  return error;
}

function expectFallbackPoll(queryClient: QueryClient, queryKey: readonly unknown[]): void {
  const query = queryClient.getQueryCache().find({ queryKey, exact: true });
  expect(query).toBeDefined();
  const poll = query?.observers[0]?.options.refetchInterval;
  expect(poll).toBe(FALLBACK_POLL_MS);
  expect(poll).toBeGreaterThanOrEqual(30_000);
}

/* -------------------------------------------------------------------------- */
/* Probes                                                                     */
/* -------------------------------------------------------------------------- */

function ProjectProbe({
  projectId,
  capture,
}: {
  projectId: string;
  capture: (result: UseQueryResult<CustomerProject>) => void;
}) {
  capture(useProject(projectId));
  return null;
}

function SitesProbe({
  projectId,
  enabled,
  capture,
}: {
  projectId: string;
  enabled: boolean;
  capture: (result: ProjectionListResult<ProjectSite>) => void;
}) {
  capture(useProjectSites(projectId, enabled));
  return null;
}

function MilestonesProbe({
  projectId,
  enabled,
  capture,
}: {
  projectId: string;
  enabled: boolean;
  capture: (result: ProjectionListResult<Milestone>) => void;
}) {
  capture(useProjectMilestones(projectId, enabled));
  return null;
}

interface StatusQueries {
  project: UseQueryResult<CustomerProject>;
  sites: ProjectionListResult<ProjectSite>;
  milestones: ProjectionListResult<Milestone>;
}

/** Mirrors the view's wiring: downstream reads enabled only on project success. */
function StatusQueriesProbe({
  projectId,
  capture,
}: {
  projectId: string;
  capture: (result: StatusQueries) => void;
}) {
  const project = useProject(projectId);
  const sites = useProjectSites(projectId, project.isSuccess);
  const milestones = useProjectMilestones(projectId, project.isSuccess);
  capture({ project, sites, milestones });
  return null;
}

function BothListsProbe({
  projectId,
  capture,
}: {
  projectId: string;
  capture: (result: { sites: ProjectionListResult<ProjectSite>; milestones: ProjectionListResult<Milestone> }) => void;
}) {
  const sites = useProjectSites(projectId, true);
  const milestones = useProjectMilestones(projectId, true);
  capture({ sites, milestones });
  return null;
}

const listErrorCases: Array<[number, string, string]> = [
  [403, 'Forbidden', 'corr-3'],
  [404, 'NotFound', 'corr-404'],
  [503, 'ServiceUnavailable', 'corr-9'],
];

/* -------------------------------------------------------------------------- */
/* useProject                                                                 */
/* -------------------------------------------------------------------------- */

describe('portal__project_queries__use_project', () => {
  it('keeps the existing success path: key, path, 30 s poll and project data', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === CUSTOMER_PROJECT_PATH ? { data: PROJ1 } : { data: [] }),
    });
    const handle = renderQueryHook<UseQueryResult<CustomerProject>>(
      (capture) => <ProjectProbe projectId="proj-1" capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe(CUSTOMER_PROJECT_PATH);
    expect(handle.calls[0]?.query).toBeUndefined();
    expect(handle.latest()?.data).toEqual(PROJ1);

    const query = handle.queryClient.getQueryCache().find({ queryKey: ['project', 'proj-1'], exact: true });
    expect(query?.queryKey).toEqual(['project', 'proj-1']);
    expectFallbackPoll(handle.queryClient, ['project', 'proj-1']);
  });

  const errorCases: Array<[number, string, string]> = [
    [403, 'Forbidden', 'corr-3'],
    [404, 'NotFound', 'corr-404'],
    [503, 'ServiceUnavailable', 'corr-9'],
  ];

  it.each(errorCases)(
    'rethrows a %i ApiError unchanged with its status, reason and correlation id',
    async (status, reason, correlationId) => {
      const pm = fakePmClient({
        GET: async (path) => (path === CUSTOMER_PROJECT_PATH ? tmfError(status, reason, correlationId) : { data: [] }),
      });
      const handle = renderQueryHook<UseQueryResult<CustomerProject>>(
        (capture) => <ProjectProbe projectId="proj-1" capture={capture} />,
        pm,
      );

      await waitFor(() => expect(handle.latest()?.isError).toBe(true));

      const error = asApiError(handle.latest()?.error);
      expect(error.status).toBe(status);
      expect(error.reason).toBe(reason);
      expect(error.parsed.correlationId).toBe(correlationId);
      expect(error.message).toBe(`${reason} from project-management`);
      expect(handle.latest()?.data).toBeUndefined();
    },
  );

  it('rethrows an ApiError returned as the client error result unchanged (not a generic Error)', async () => {
    const original = apiErrorOf(503, 'ServiceUnavailable', 'corr-9');
    const handle = renderHookTree<UseQueryResult<CustomerProject>>(
      resolvingErrorClient(original),
      (capture) => <ProjectProbe projectId="proj-1" capture={capture} />,
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));

    const error = asApiError(handle.latest()?.error);
    expect(error).toBe(original);
    expect(error.status).toBe(503);
    expect(error.reason).toBe('ServiceUnavailable');
    expect(error.parsed.correlationId).toBe('corr-9');
    expect(error.message).toBe('ServiceUnavailable from project-management');
  });

  it('is disabled without a projectId and issues no request', async () => {
    const pm = fakePmClient({ GET: async () => ({ data: PROJ1 }) });
    const handle = renderQueryHook<UseQueryResult<CustomerProject>>(
      (capture) => <ProjectProbe projectId="" capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.isPending).toBe(true);
  });
});

/* -------------------------------------------------------------------------- */
/* Fallback poll constant                                                     */
/* -------------------------------------------------------------------------- */

describe('portal__project_queries__fallback_poll', () => {
  it('uses the 30 s fallback poll constant and never polls faster', () => {
    expect(FALLBACK_POLL_MS).toBe(30_000);
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });
});

/* -------------------------------------------------------------------------- */
/* useProjectSites                                                            */
/* -------------------------------------------------------------------------- */

describe('portal__project_queries__use_project_sites', () => {
  it('lists projectSite with { customerProjectId, limit: 100 }, exact key, poll, order and X-Total-Count', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === SITES_PATH ? responseWithTotal([SITE_B, SITE_A], 150) : { data: [] }),
    });
    const handle = renderQueryHook<ProjectionListResult<ProjectSite>>(
      (capture) => <SitesProbe projectId="proj-1" enabled capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    const result = handle.latest();

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe(SITES_PATH);
    expect(handle.calls[0]?.query).toEqual({ customerProjectId: 'proj-1', limit: 100 });
    expect(handle.calls[0]?.body).toBeUndefined();

    // Projection order is preserved (never re-sorted client-side).
    expect(result?.data?.map((site) => site.id)).toEqual(['site-b', 'site-a']);
    expect(result?.totalCount).toBe(150);
    expect(result?.data?.length).toBe(2);
    expect(result?.totalCount).toBeGreaterThan(result?.data?.length ?? 0);

    const query = handle.queryClient.getQueryCache().find({ queryKey: ['projectSites', 'proj-1'], exact: true });
    expect(query?.queryKey).toEqual(['projectSites', 'proj-1']);
    expectFallbackPoll(handle.queryClient, ['projectSites', 'proj-1']);
  });

  it('reports totalCount null when the response omits X-Total-Count', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === SITES_PATH ? { data: [SITE_A, SITE_B] } : { data: [] }),
    });
    const handle = renderQueryHook<ProjectionListResult<ProjectSite>>(
      (capture) => <SitesProbe projectId="proj-1" enabled capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    expect(handle.latest()?.data).toEqual([SITE_A, SITE_B]);
    expect(handle.latest()?.totalCount).toBeNull();
  });

  it('keeps totalCount null for a malformed X-Total-Count header (nothing fabricated)', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === SITES_PATH ? responseWithHeader([SITE_A], 'not-a-number') : { data: [] }),
    });
    const handle = renderQueryHook<ProjectionListResult<ProjectSite>>(
      (capture) => <SitesProbe projectId="proj-1" enabled capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    expect(handle.latest()?.data).toEqual([SITE_A]);
    expect(handle.latest()?.totalCount).toBeNull();
  });

  it.each([
    ['an empty projectId', '', true],
    ['a project query that has not succeeded', 'proj-1', false],
  ] as Array<[string, string, boolean]>)('is disabled for %s and issues no request', async (_label, projectId, enabled) => {
    const pm = fakePmClient({ GET: async () => responseWithTotal([SITE_A], 1) });
    const handle = renderQueryHook<ProjectionListResult<ProjectSite>>(
      (capture) => <SitesProbe projectId={projectId} enabled={enabled} capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.isPending).toBe(true);
  });

  it.each(listErrorCases)(
    'rethrows a %i ApiError unchanged with its status, reason and correlation id',
    async (status, reason, correlationId) => {
      const pm = fakePmClient({
        GET: async (path) => (path === SITES_PATH ? tmfError(status, reason, correlationId) : { data: [] }),
      });
      const handle = renderQueryHook<ProjectionListResult<ProjectSite>>(
        (capture) => <SitesProbe projectId="proj-1" enabled capture={capture} />,
        pm,
      );

      await waitFor(() => expect(handle.latest()?.isError).toBe(true));
      const error = asApiError(handle.latest()?.error);
      expect(error.status).toBe(status);
      expect(error.reason).toBe(reason);
      expect(error.parsed.correlationId).toBe(correlationId);
      expect(error.isAccessRefused).toBe(status === 403);
      expect(handle.latest()?.data).toBeUndefined();
    },
  );
});

/* -------------------------------------------------------------------------- */
/* useProjectMilestones                                                       */
/* -------------------------------------------------------------------------- */

describe('portal__project_queries__use_project_milestones', () => {
  it('lists milestone with { customerProjectId, limit: 100 }, exact key, poll, order and X-Total-Count', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === MILESTONE_PATH ? responseWithTotal([MS2, MS1], 150) : { data: [] }),
    });
    const handle = renderQueryHook<ProjectionListResult<Milestone>>(
      (capture) => <MilestonesProbe projectId="proj-1" enabled capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    const result = handle.latest();

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe(MILESTONE_PATH);
    expect(handle.calls[0]?.query).toEqual({ customerProjectId: 'proj-1', limit: 100 });
    expect(handle.calls[0]?.body).toBeUndefined();

    expect(result?.data?.map((milestone) => milestone.id)).toEqual(['ms-2', 'ms-1']);
    expect(result?.totalCount).toBe(150);
    expect(result?.data?.length).toBe(2);
    expect(result?.totalCount).toBeGreaterThan(result?.data?.length ?? 0);

    const query = handle.queryClient.getQueryCache().find({ queryKey: ['projectMilestones', 'proj-1'], exact: true });
    expect(query?.queryKey).toEqual(['projectMilestones', 'proj-1']);
    expectFallbackPoll(handle.queryClient, ['projectMilestones', 'proj-1']);
  });

  it.each([
    ['an empty projectId', '', true],
    ['a project query that has not succeeded', 'proj-1', false],
  ] as Array<[string, string, boolean]>)('is disabled for %s and issues no request', async (_label, projectId, enabled) => {
    const pm = fakePmClient({ GET: async () => responseWithTotal([MS1], 1) });
    const handle = renderQueryHook<ProjectionListResult<Milestone>>(
      (capture) => <MilestonesProbe projectId={projectId} enabled={enabled} capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.isPending).toBe(true);
  });

  it.each(listErrorCases)(
    'rethrows a %i ApiError unchanged with its status, reason and correlation id',
    async (status, reason, correlationId) => {
      const pm = fakePmClient({
        GET: async (path) => (path === MILESTONE_PATH ? tmfError(status, reason, correlationId) : { data: [] }),
      });
      const handle = renderQueryHook<ProjectionListResult<Milestone>>(
        (capture) => <MilestonesProbe projectId="proj-1" enabled capture={capture} />,
        pm,
      );

      await waitFor(() => expect(handle.latest()?.isError).toBe(true));
      const error = asApiError(handle.latest()?.error);
      expect(error.status).toBe(status);
      expect(error.reason).toBe(reason);
      expect(error.parsed.correlationId).toBe(correlationId);
      expect(error.isAccessRefused).toBe(status === 403);
      expect(handle.latest()?.data).toBeUndefined();
    },
  );
});

/* -------------------------------------------------------------------------- */
/* Downstream reads gated on project success                                    */
/* -------------------------------------------------------------------------- */

describe('portal__project_queries__downstream_reads_gated_on_project', () => {
  it('issues zero site/milestone reads when the project query is refused (403 unassigned)', async () => {
    const pm = fakePmClient({
      GET: async (path) => {
        if (path === CUSTOMER_PROJECT_PATH) return tmfError(403, 'Forbidden', 'corr-3');
        if (path === SITES_PATH) return responseWithTotal([SITE_A], 1);
        if (path === MILESTONE_PATH) return responseWithTotal([MS1], 1);
        return { data: [] };
      },
    });
    const handle = renderQueryHook<StatusQueries>(
      (capture) => <StatusQueriesProbe projectId="proj-9" capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.project.isError).toBe(true));
    const error = asApiError(handle.latest()?.project.error);
    expect(error.status).toBe(403);
    expect(error.isAccessRefused).toBe(true);

    expect(handle.latest()?.sites.isSuccess).toBe(false);
    expect(handle.latest()?.milestones.isSuccess).toBe(false);
    expect(handle.calls.map((call) => call.path)).toEqual([CUSTOMER_PROJECT_PATH]);
  });

  it('enables the exact site and milestone reads only after the project query succeeds', async () => {
    const pm = fakePmClient({
      GET: async (path) => {
        if (path === CUSTOMER_PROJECT_PATH) return { data: PROJ1 };
        if (path === SITES_PATH) return responseWithTotal([SITE_A, SITE_B], 2);
        if (path === MILESTONE_PATH) return responseWithTotal([MS1, MS2], 2);
        return { data: [] };
      },
    });
    const handle = renderQueryHook<StatusQueries>(
      (capture) => <StatusQueriesProbe projectId="proj-1" capture={capture} />,
      pm,
    );

    await waitFor(() =>
      expect(handle.latest()?.sites.isSuccess && handle.latest()?.milestones.isSuccess).toBe(true),
    );

    expect(handle.latest()?.project.data).toEqual(PROJ1);
    expect(handle.latest()?.sites.data).toEqual([SITE_A, SITE_B]);
    expect(handle.latest()?.milestones.data).toEqual([MS1, MS2]);

    const paths = handle.calls.map((call) => call.path);
    expect(paths.filter((path) => path === CUSTOMER_PROJECT_PATH)).toHaveLength(1);
    expect(paths.filter((path) => path === SITES_PATH)).toHaveLength(1);
    expect(paths.filter((path) => path === MILESTONE_PATH)).toHaveLength(1);

    const siteCall = handle.calls.find((call) => call.path === SITES_PATH);
    expect(siteCall?.query).toEqual({ customerProjectId: 'proj-1', limit: 100 });
    const milestoneCall = handle.calls.find((call) => call.path === MILESTONE_PATH);
    expect(milestoneCall?.query).toEqual({ customerProjectId: 'proj-1', limit: 100 });

    expectFallbackPoll(handle.queryClient, ['projectSites', 'proj-1']);
    expectFallbackPoll(handle.queryClient, ['projectMilestones', 'proj-1']);
  });
});

/* -------------------------------------------------------------------------- */
/* Error-result handling for the list hooks                                   */
/* -------------------------------------------------------------------------- */

describe('portal__project_queries__list_error_results', () => {
  it('rethrows an ApiError returned as the client error result unchanged (same instance)', async () => {
    const original = apiErrorOf(403, 'Forbidden', 'corr-3');
    const handle = renderHookTree<{ sites: ProjectionListResult<ProjectSite>; milestones: ProjectionListResult<Milestone> }>(
      resolvingErrorClient(original),
      (capture) => <BothListsProbe projectId="proj-1" capture={capture} />,
    );

    await waitFor(() =>
      expect(handle.latest()?.sites.isError && handle.latest()?.milestones.isError).toBe(true),
    );

    expect(handle.latest()?.sites.error).toBe(original);
    expect(handle.latest()?.milestones.error).toBe(original);
    expect(handle.latest()?.sites.data).toBeUndefined();
    expect(handle.latest()?.milestones.data).toBeUndefined();
  });

  it('falls back to a generic Error when the client resolves a non-ApiError error result', async () => {
    const plainErrorClient: ProjectManagementClient = {
      GET: async () => ({ data: undefined, error: { status: 500 } }),
    } as unknown as ProjectManagementClient;
    const handle = renderHookTree<{ sites: ProjectionListResult<ProjectSite>; milestones: ProjectionListResult<Milestone> }>(
      plainErrorClient,
      (capture) => <BothListsProbe projectId="proj-1" capture={capture} />,
    );

    await waitFor(() =>
      expect(handle.latest()?.sites.isError && handle.latest()?.milestones.isError).toBe(true),
    );

    expect(handle.latest()?.sites.error).toBeInstanceOf(Error);
    expect(handle.latest()?.sites.error).not.toBeInstanceOf(ApiError);
    expect(handle.latest()?.sites.error?.message).toBe('listProjectSite failed');
    expect(handle.latest()?.milestones.error).toBeInstanceOf(Error);
    expect(handle.latest()?.milestones.error).not.toBeInstanceOf(ApiError);
    expect(handle.latest()?.milestones.error?.message).toBe('listMilestone failed');
  });
});
