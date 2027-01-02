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
import {
  QueryClient,
  QueryClientProvider,
  type UseMutationResult,
  type UseQueryResult,
} from '@tanstack/react-query';
import { act, render, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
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
  ASSIGNMENT_TARGET_SEARCH_DEBOUNCE_MS,
  useAssignmentTargets,
  useAssignProject,
  useClaimProject,
  useGroupQueue,
  useProject,
  useProjectMilestones,
  useProjectSites,
  useTransferProject,
  useTransferTask,
  useUnassignedQueue,
  type AssignmentTargetScope,
  type ProjectAssignmentVariables,
  type ProjectionListResult,
} from '@/hooks/queries';

type CustomerProject = components['schemas']['CustomerProject'];
type ProjectSite = components['schemas']['ProjectSite'];
type Milestone = components['schemas']['Milestone'];
type ProjectTask = components['schemas']['ProjectTask'];
type GroupQueueEntry = components['schemas']['GroupQueueEntry'];
type AssignmentTargetEntry = components['schemas']['AssignmentTargetEntry'];
type UnassignedQueueEntry = components['schemas']['UnassignedQueueEntry'];

const PROJ1 = projectFixture({ id: 'proj-1', name: 'Acme rollout', customerExternalId: 'ext-cust-9', state: 'active' });
const SITE_A = siteFixture({ id: 'site-a' });
const SITE_B = siteFixture({ id: 'site-b' });
const MS1 = milestoneFixture({ id: 'ms-1' });
const MS2 = milestoneFixture({ id: 'ms-2' });
const CUSTOMER_PROJECT_PATH = '/tmf-api/projectManagement/v5/customerProject/{id}';
const SITES_PATH = '/tmf-api/projectManagement/v5/projectSite';
const MILESTONE_PATH = '/tmf-api/projectManagement/v5/milestone';
const GROUP_QUEUE_PATH = '/tmf-api/projectManagement/v5/groupQueue';
const ASSIGNMENT_TARGET_PATH = '/tmf-api/projectManagement/v5/assignmentTarget';
const CLAIM_PATH = '/tmf-api/projectManagement/v5/customerProject/{id}/claim';
const ASSIGN_PATH = '/tmf-api/projectManagement/v5/customerProject/{id}/assign';
const TRANSFER_PATH = '/tmf-api/projectManagement/v5/customerProject/{id}/transfer';
const TASK_TRANSFER_PATH = '/tmf-api/projectManagement/v5/projectTask/{id}/transfer';

const GROUP_QUEUE_ENTRY: GroupQueueEntry = {
  id: 'proj-1',
  href: '/tmf-api/projectManagement/v5/customerProject/proj-1',
  '@type': 'GroupQueueEntry',
  name: 'Acme rollout',
  description: 'Enterprise rollout for Acme',
  customerExternalId: 'ext-cust-9',
  state: 'active',
  executionReadiness: 'pending',
  ownerGroupId: 'g-1',
  ownerGroupName: 'Connectivity PMs',
  ownerDisplayName: 'Connectivity PMs',
  createdDate: '2026-12-01T10:00:00Z',
  lastUpdated: '2026-12-02T10:00:00Z',
};

const PERSON_TARGET: AssignmentTargetEntry = {
  id: 'pm-2',
  kind: 'person',
  displayName: 'pm-2@example.internal',
  userGroups: [{ id: 'g-1', name: 'Connectivity PMs' }],
};

const GROUP_TARGET: AssignmentTargetEntry = {
  id: 'g-1',
  kind: 'group',
  displayName: 'Connectivity PMs',
};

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

/** Like `renderHookTree`, but exposes `rerender` for prop transitions (debounce). */
function renderHookTreeWithRerender<T>(
  client: ProjectManagementClient,
  element: (capture: (value: T) => void) => ReactElement,
  options: { calls?: FakeCall[]; queryClient?: QueryClient } = {},
): CapturedHandle<T> & { rerender: (next: (capture: (value: T) => void) => ReactElement) => void } {
  let latest: T | undefined;
  const queryClient =
    options.queryClient ??
    new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const makeTree = (renderElement: (capture: (value: T) => void) => ReactElement) => (
    <QueryClientProvider client={queryClient}>
      <ClientsProvider clients={{ pm: client, identity: fakeIdentityClient() } satisfies GalaxyClients}>
        {renderElement((value) => {
          latest = value;
        })}
      </ClientsProvider>
    </QueryClientProvider>
  );
  const rendered = render(makeTree(element));
  return {
    latest: () => latest,
    calls: options.calls ?? [],
    queryClient,
    rerender: (next) => {
      rendered.rerender(makeTree(next));
    },
  };
}

/** Flush pending microtasks while fake timers are installed. */
async function flushMicrotasks(): Promise<void> {
  await act(async () => {
    for (let i = 0; i < 6; i += 1) await Promise.resolve();
  });
}

/** Order-independent exact comparison of invalidated query keys. */
function expectKeySet(actual: string[][], expected: string[][]): void {
  const normalize = (keys: string[][]): string[] => keys.map((key) => JSON.stringify(key)).sort();
  expect(normalize(actual)).toEqual(normalize(expected));
}

interface RecordedCommand {
  path: string;
  body: unknown;
  idempotencyKey: string | undefined;
}

/** A client that records command bodies and the `Idempotency-Key` header. */
function recordingCommandClient(
  handler: (path: string, body?: unknown) => Promise<{ data?: unknown; error?: unknown }> = async () => ({ data: PROJ1 }),
): { client: ProjectManagementClient; commands: RecordedCommand[] } {
  const commands: RecordedCommand[] = [];
  const client = {
    GET: async () => ({ data: [] }),
    POST: async (
      path: string,
      request?: {
        body?: unknown;
        params?: { path?: Record<string, unknown>; header?: Record<string, unknown> };
      },
    ) => {
      const header = request?.params?.header;
      const key = header && typeof header['Idempotency-Key'] === 'string' ? header['Idempotency-Key'] : undefined;
      commands.push({ path, body: request?.body, idempotencyKey: key });
      return handler(path, request?.body);
    },
    PATCH: async () => ({ data: PROJ1 }),
    DELETE: async () => ({ data: undefined }),
  };
  return { client: client as unknown as ProjectManagementClient, commands };
}

/** A client whose POST resolves `{ error: ApiError }` (openapi-fetch error result shape). */
function resolvingPostErrorClient(error: ApiError): ProjectManagementClient {
  return {
    GET: async () => ({ data: [] }),
    POST: async () => ({ data: undefined, error }),
    PATCH: async () => ({ data: PROJ1 }),
    DELETE: async () => ({ data: undefined }),
  } as unknown as ProjectManagementClient;
}

/** Invalidated keys recorded on a `queryClient.invalidateQueries` spy. */
function invalidatedKeys(spy: { mock: { calls: unknown[][] } }): string[][] {
  return spy.mock.calls
    .map((call) => (call[0] as { queryKey?: unknown })?.queryKey)
    .filter((key): key is string[] => Array.isArray(key));
}

const OWNERSHIP_KEYS: string[][] = [
  ['groupQueue'],
  ['queue'],
  ['followUps'],
  ['oversight'],
  ['overdue'],
  ['project', 'proj-1'],
];

/** Seed every query family an ownership command invalidates, plus an unrelated project. */
function seedOwnershipCache(queryClient: QueryClient): void {
  queryClient.setQueryData(['groupQueue'], [GROUP_QUEUE_ENTRY]);
  queryClient.setQueryData(['queue'], []);
  queryClient.setQueryData(['followUps', 'pm-1'], { projects: [], tasks: [] });
  queryClient.setQueryData(['oversight'], []);
  queryClient.setQueryData(['overdue'], []);
  queryClient.setQueryData(['project', 'proj-1'], PROJ1);
  queryClient.setQueryData(['project', 'proj-2'], projectFixture({ id: 'proj-2' }));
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

function GroupQueueProbe({
  groupId,
  capture,
}: {
  groupId?: string;
  capture: (result: UseQueryResult<GroupQueueEntry[]>) => void;
}) {
  capture(useGroupQueue(groupId));
  return null;
}

function AssignmentTargetsProbe({
  scope,
  capture,
}: {
  scope: AssignmentTargetScope;
  capture: (result: UseQueryResult<AssignmentTargetEntry[]>) => void;
}) {
  capture(useAssignmentTargets(scope));
  return null;
}

function QueuePollsProbe({
  capture,
}: {
  capture: (result: {
    queue: UseQueryResult<UnassignedQueueEntry[]>;
    groupQueue: UseQueryResult<GroupQueueEntry[]>;
  }) => void;
}) {
  const queue = useUnassignedQueue();
  const groupQueue = useGroupQueue();
  capture({ queue, groupQueue });
  return null;
}

function ClaimProbe({
  capture,
}: {
  capture: (mutation: UseMutationResult<CustomerProject, Error, string>) => void;
}) {
  capture(useClaimProject());
  return null;
}

function AssignProbe({
  capture,
}: {
  capture: (mutation: UseMutationResult<CustomerProject, Error, ProjectAssignmentVariables>) => void;
}) {
  capture(useAssignProject());
  return null;
}

function TransferProbe({
  capture,
}: {
  capture: (mutation: UseMutationResult<CustomerProject, Error, ProjectAssignmentVariables>) => void;
}) {
  capture(useTransferProject());
  return null;
}

interface TaskTransferVariables {
  taskId: string;
  projectId: string;
  extra?: string;
}

function TransferTaskProbe({
  capture,
}: {
  capture: (mutation: UseMutationResult<ProjectTask, Error, TaskTransferVariables>) => void;
}) {
  capture(useTransferTask());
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

/* -------------------------------------------------------------------------- */
/* useGroupQueue (task 5.1)                                                   */
/* -------------------------------------------------------------------------- */

describe('portal__project_queries__use_group_queue', () => {
  it('lists groupQueue with { limit: 100 }, the [groupQueue] key and the 30 s fallback poll', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === GROUP_QUEUE_PATH ? { data: [GROUP_QUEUE_ENTRY] } : { data: [] }),
    });
    const handle = renderQueryHook<UseQueryResult<GroupQueueEntry[]>>(
      (capture) => <GroupQueueProbe capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe(GROUP_QUEUE_PATH);
    expect(handle.calls[0]?.query).toEqual({ limit: 100 });
    expect(handle.latest()?.data).toEqual([GROUP_QUEUE_ENTRY]);

    const query = handle.queryClient.getQueryCache().find({ queryKey: ['groupQueue'], exact: true });
    expect(query?.queryKey).toEqual(['groupQueue']);
    expectFallbackPoll(handle.queryClient, ['groupQueue']);
  });

  it('filters one group with groupId under the [groupQueue] family and keeps the fallback poll', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === GROUP_QUEUE_PATH ? { data: [GROUP_QUEUE_ENTRY] } : { data: [] }),
    });
    const handle = renderQueryHook<UseQueryResult<GroupQueueEntry[]>>(
      (capture) => <GroupQueueProbe groupId="g-1" capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.path).toBe(GROUP_QUEUE_PATH);
    expect(handle.calls[0]?.query).toEqual({ limit: 100, groupId: 'g-1' });
    expect(handle.latest()?.data).toEqual([GROUP_QUEUE_ENTRY]);

    const query = handle.queryClient.getQueryCache().find({ queryKey: ['groupQueue', 'g-1'], exact: true });
    expect(query?.queryKey).toEqual(['groupQueue', 'g-1']);
    expectFallbackPoll(handle.queryClient, ['groupQueue', 'g-1']);
  });

  it.each(listErrorCases)(
    'rethrows a %i ApiError unchanged with its status, reason and correlation id',
    async (status, reason, correlationId) => {
      const pm = fakePmClient({
        GET: async (path) => (path === GROUP_QUEUE_PATH ? tmfError(status, reason, correlationId) : { data: [] }),
      });
      const handle = renderQueryHook<UseQueryResult<GroupQueueEntry[]>>(
        (capture) => <GroupQueueProbe capture={capture} />,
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
/* useAssignmentTargets (task 5.1)                                            */
/* -------------------------------------------------------------------------- */

describe('portal__project_queries__use_assignment_targets', () => {
  it('searches eligible people for a project with customerProjectId, kind and limit=50, omitting a blank search', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === ASSIGNMENT_TARGET_PATH ? { data: [PERSON_TARGET] } : { data: [] }),
    });
    const handle = renderQueryHook<UseQueryResult<AssignmentTargetEntry[]>>(
      (capture) => <AssignmentTargetsProbe scope={{ customerProjectId: 'proj-1', kind: 'person' }} capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe(ASSIGNMENT_TARGET_PATH);
    expect(handle.calls[0]?.query).toEqual({ customerProjectId: 'proj-1', kind: 'person', limit: 50 });
    expect(handle.calls[0]?.query).not.toHaveProperty('search');
    expect(handle.latest()?.data).toEqual([PERSON_TARGET]);

    const query = handle.queryClient
      .getQueryCache()
      .find({ queryKey: ['assignmentTargets', 'proj-1', 'person', ''], exact: true });
    expect(query?.queryKey).toEqual(['assignmentTargets', 'proj-1', 'person', '']);
  });

  it('lists eligible user groups with kind=group for a project', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === ASSIGNMENT_TARGET_PATH ? { data: [GROUP_TARGET] } : { data: [] }),
    });
    const handle = renderQueryHook<UseQueryResult<AssignmentTargetEntry[]>>(
      (capture) => <AssignmentTargetsProbe scope={{ customerProjectId: 'proj-1', kind: 'group' }} capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.path).toBe(ASSIGNMENT_TARGET_PATH);
    expect(handle.calls[0]?.query).toEqual({ customerProjectId: 'proj-1', kind: 'group', limit: 50 });
    expect(handle.latest()?.data).toEqual([GROUP_TARGET]);

    const query = handle.queryClient
      .getQueryCache()
      .find({ queryKey: ['assignmentTargets', 'proj-1', 'group', ''], exact: true });
    expect(query?.queryKey).toEqual(['assignmentTargets', 'proj-1', 'group', '']);
  });

  it('targets a task with projectTaskId and kind=person', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === ASSIGNMENT_TARGET_PATH ? { data: [PERSON_TARGET] } : { data: [] }),
    });
    const handle = renderQueryHook<UseQueryResult<AssignmentTargetEntry[]>>(
      (capture) => <AssignmentTargetsProbe scope={{ projectTaskId: 't-1', kind: 'person' }} capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.path).toBe(ASSIGNMENT_TARGET_PATH);
    expect(handle.calls[0]?.query).toEqual({ projectTaskId: 't-1', kind: 'person', limit: 50 });
    expect(handle.calls[0]?.query).not.toHaveProperty('customerProjectId');
    expect(handle.latest()?.data).toEqual([PERSON_TARGET]);

    const query = handle.queryClient
      .getQueryCache()
      .find({ queryKey: ['assignmentTargets', 't-1', 'person', ''], exact: true });
    expect(query?.queryKey).toEqual(['assignmentTargets', 't-1', 'person', '']);
  });

  it('is disabled without a scope and issues no request', async () => {
    const pm = fakePmClient({ GET: async () => ({ data: [PERSON_TARGET] }) });
    const handle = renderQueryHook<UseQueryResult<AssignmentTargetEntry[]>>(
      (capture) => <AssignmentTargetsProbe scope={{ kind: 'person' }} capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.isPending).toBe(true);
  });

  it.each([
    ['both scopes', { customerProjectId: 'proj-1', projectTaskId: 't-1' }],
    ['kind=group for a task', { projectTaskId: 't-1', kind: 'group' }],
  ] as Array<[string, AssignmentTargetScope]>)('is disabled for %s and issues no request', async (_label, scope) => {
    const pm = fakePmClient({ GET: async () => ({ data: [PERSON_TARGET] }) });
    const handle = renderQueryHook<UseQueryResult<AssignmentTargetEntry[]>>(
      (capture) => <AssignmentTargetsProbe scope={scope} capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.isPending).toBe(true);
  });

  it('omits a whitespace-only search instead of sending an empty search parameter', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === ASSIGNMENT_TARGET_PATH ? { data: [PERSON_TARGET] } : { data: [] }),
    });
    const handle = renderQueryHook<UseQueryResult<AssignmentTargetEntry[]>>(
      (capture) =>
        <AssignmentTargetsProbe scope={{ customerProjectId: 'proj-1', kind: 'person', search: '   ' }} capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.query).toEqual({ customerProjectId: 'proj-1', kind: 'person', limit: 50 });
    expect(handle.calls[0]?.query).not.toHaveProperty('search');
  });

  it('debounces the server search: types coalesce to one request with the final text, kind and limit=50', async () => {
    vi.useFakeTimers();
    try {
      const pm = fakePmClient({
        GET: async (path) => (path === ASSIGNMENT_TARGET_PATH ? { data: [PERSON_TARGET] } : { data: [] }),
      });
      const handle = renderHookTreeWithRerender<UseQueryResult<AssignmentTargetEntry[]>>(
        pm.client,
        (capture) => <AssignmentTargetsProbe scope={{ customerProjectId: 'proj-1', kind: 'person', search: '' }} capture={capture} />,
        { calls: pm.calls },
      );

      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(handle.calls).toHaveLength(1);
      expect(handle.calls[0]?.query).toEqual({ customerProjectId: 'proj-1', kind: 'person', limit: 50 });

      // First keystroke: the debounce timer starts; nothing is sent yet.
      handle.rerender((capture) =>
        <AssignmentTargetsProbe scope={{ customerProjectId: 'proj-1', kind: 'person', search: 'p' }} capture={capture} />,
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(ASSIGNMENT_TARGET_SEARCH_DEBOUNCE_MS - 10);
      });
      expect(handle.calls).toHaveLength(1);

      // Second keystroke before the timer fires: only the settled text is queried.
      handle.rerender((capture) =>
        <AssignmentTargetsProbe scope={{ customerProjectId: 'proj-1', kind: 'person', search: 'pm' }} capture={capture} />,
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(ASSIGNMENT_TARGET_SEARCH_DEBOUNCE_MS);
      });
      await flushMicrotasks();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      await flushMicrotasks();

      expect(handle.calls).toHaveLength(2);
      expect(handle.calls[1]?.path).toBe(ASSIGNMENT_TARGET_PATH);
      expect(handle.calls[1]?.query).toEqual({
        customerProjectId: 'proj-1',
        kind: 'person',
        limit: 50,
        search: 'pm',
      });
      expect(handle.latest()?.data).toEqual([PERSON_TARGET]);

      // The search read carries no fallback poll: waiting adds no further request.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FALLBACK_POLL_MS);
      });
      expect(handle.calls).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('rethrows a 403 ApiError unchanged with its status, reason and correlation id', async () => {
    const pm = fakePmClient({
      GET: async (path) => (path === ASSIGNMENT_TARGET_PATH ? tmfError(403, 'Forbidden', 'corr-7') : { data: [] }),
    });
    const handle = renderQueryHook<UseQueryResult<AssignmentTargetEntry[]>>(
      (capture) => <AssignmentTargetsProbe scope={{ customerProjectId: 'proj-1' }} capture={capture} />,
      pm,
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = asApiError(handle.latest()?.error);
    expect(error.status).toBe(403);
    expect(error.reason).toBe('Forbidden');
    expect(error.parsed.correlationId).toBe('corr-7');
    expect(error.isAccessRefused).toBe(true);
    expect(handle.latest()?.data).toBeUndefined();
  });
});

/* -------------------------------------------------------------------------- */
/* Ownership commands (task 5.1)                                              */
/* -------------------------------------------------------------------------- */

describe('portal__project_queries__ownership_commands', () => {
  it('claim sends a fresh Idempotency-Key per invocation and invalidates the ownership keys', async () => {
    const recorder = recordingCommandClient(async () => ({ data: PROJ1 }));
    const handle = renderHookTree<UseMutationResult<CustomerProject, Error, string>>(
      recorder.client,
      (capture) => <ClaimProbe capture={capture} />,
    );
    seedOwnershipCache(handle.queryClient);
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');
    const claim = handle.latest();
    expect(claim).toBeDefined();

    await act(async () => {
      await claim!.mutateAsync('proj-1');
    });
    await act(async () => {
      await claim!.mutateAsync('proj-1');
    });

    expect(recorder.commands).toHaveLength(2);
    expect(recorder.commands.every((command) => command.path === CLAIM_PATH)).toBe(true);
    expect(recorder.commands.every((command) => command.body === undefined)).toBe(true);

    const keys = recorder.commands.map((command) => command.idempotencyKey);
    expect(keys.every((key) => typeof key === 'string' && key.length > 0)).toBe(true);
    expect(keys[0]).not.toBe(keys[1]);

    const invalidated = invalidatedKeys(invalidateSpy);
    expect(invalidated).toHaveLength(12);
    expectKeySet(invalidated.slice(0, 6), OWNERSHIP_KEYS);
    expectKeySet(invalidated.slice(6), OWNERSHIP_KEYS);
    expect(invalidated).toContainEqual(['project', 'proj-1']);
    expect(invalidated).not.toContainEqual(['project', 'proj-2']);
  });

  it('assign sends targetOwner for a person and targetGroupId for a group with a distinct Idempotency-Key per call', async () => {
    const recorder = recordingCommandClient(async () => ({ data: PROJ1 }));
    const handle = renderHookTree<UseMutationResult<CustomerProject, Error, ProjectAssignmentVariables>>(
      recorder.client,
      (capture) => <AssignProbe capture={capture} />,
    );
    seedOwnershipCache(handle.queryClient);
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');
    const assign = handle.latest();
    expect(assign).toBeDefined();

    await act(async () => {
      await assign!.mutateAsync({ projectId: 'proj-1', targetOwner: 'pm-2' });
    });
    await act(async () => {
      await assign!.mutateAsync({ projectId: 'proj-1', targetGroupId: 'g-1' });
    });

    expect(recorder.commands).toHaveLength(2);
    expect(recorder.commands[0]?.path).toBe(ASSIGN_PATH);
    expect(recorder.commands[1]?.path).toBe(ASSIGN_PATH);
    expect(recorder.commands[0]?.body).toStrictEqual({ targetOwner: 'pm-2' });
    expect(recorder.commands[1]?.body).toStrictEqual({ targetGroupId: 'g-1' });

    const keys = recorder.commands.map((command) => command.idempotencyKey);
    expect(keys.every((key) => typeof key === 'string' && key.length > 0)).toBe(true);
    expect(keys[0]).not.toBe(keys[1]);

    const invalidated = invalidatedKeys(invalidateSpy);
    expect(invalidated).toHaveLength(12);
    expectKeySet(invalidated.slice(0, 6), OWNERSHIP_KEYS);
    expectKeySet(invalidated.slice(6), OWNERSHIP_KEYS);
    expect(invalidated).not.toContainEqual(['project', 'proj-2']);
  });

  it('transfer sends targetOwner for a person and targetGroupId for a group with distinct Idempotency-Keys', async () => {
    const recorder = recordingCommandClient(async () => ({ data: PROJ1 }));
    const handle = renderHookTree<UseMutationResult<CustomerProject, Error, ProjectAssignmentVariables>>(
      recorder.client,
      (capture) => <TransferProbe capture={capture} />,
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');
    const transfer = handle.latest();
    expect(transfer).toBeDefined();

    await act(async () => {
      await transfer!.mutateAsync({ projectId: 'proj-1', targetOwner: 'pm-2' });
    });
    await act(async () => {
      await transfer!.mutateAsync({ projectId: 'proj-1', targetGroupId: 'g-1' });
    });

    expect(recorder.commands).toHaveLength(2);
    expect(recorder.commands.every((command) => command.path === TRANSFER_PATH)).toBe(true);
    expect(recorder.commands[0]?.body).toStrictEqual({ targetOwner: 'pm-2' });
    expect(recorder.commands[1]?.body).toStrictEqual({ targetGroupId: 'g-1' });

    const keys = recorder.commands.map((command) => command.idempotencyKey);
    expect(keys.every((key) => typeof key === 'string' && key.length > 0)).toBe(true);
    expect(keys[0]).not.toBe(keys[1]);

    const invalidated = invalidatedKeys(invalidateSpy);
    expect(invalidated).toHaveLength(12);
    expectKeySet(invalidated.slice(0, 6), OWNERSHIP_KEYS);
    expectKeySet(invalidated.slice(6), OWNERSHIP_KEYS);
  });

  it('rejects a target carrying both or neither field without sending a request', async () => {
    const cases = [
      { projectId: 'proj-1', targetOwner: 'pm-2', targetGroupId: 'g-1' },
      { projectId: 'proj-1' },
    ] as unknown as ProjectAssignmentVariables[];

    for (const variables of cases) {
      const recorder = recordingCommandClient(async () => ({ data: PROJ1 }));
      const handle = renderHookTree<UseMutationResult<CustomerProject, Error, ProjectAssignmentVariables>>(
        recorder.client,
        (capture) => <AssignProbe capture={capture} />,
      );
      const assign = handle.latest();
      expect(assign).toBeDefined();
      let caught: unknown;
      await act(async () => {
        try {
          await assign!.mutateAsync(variables);
        } catch (err) {
          caught = err;
        }
      });
      expect(caught).toBeInstanceOf(Error);
      expect((caught as Error).message).toBe('Exactly one of targetOwner or targetGroupId is required');
      expect(recorder.commands).toHaveLength(0);
    }
  });

  it('rethrows an assignment ApiError refusal unchanged (message, reason and correlation id)', async () => {
    const original = apiErrorOf(403, 'Forbidden', 'corr-5');
    const handle = renderHookTree<UseMutationResult<CustomerProject, Error, ProjectAssignmentVariables>>(
      resolvingPostErrorClient(original),
      (capture) => <AssignProbe capture={capture} />,
    );
    const assign = handle.latest();
    expect(assign).toBeDefined();

    let caught: unknown;
    await act(async () => {
      try {
        await assign!.mutateAsync({ projectId: 'proj-1', targetOwner: 'pm-2' });
      } catch (err) {
        caught = err;
      }
    });
    expect(caught).toBe(original);
    const error = asApiError(caught);
    expect(error.status).toBe(403);
    expect(error.reason).toBe('Forbidden');
    expect(error.parsed.correlationId).toBe('corr-5');
    expect(error.isAccessRefused).toBe(true);
    expect(error.message).toBe('Forbidden from project-management');
  });

  it('task transfer sends targetOwner with a fresh Idempotency-Key per invocation', async () => {
    const recorder = recordingCommandClient(async () => ({ data: {} }));
    const handle = renderHookTree<UseMutationResult<ProjectTask, Error, TaskTransferVariables>>(
      recorder.client,
      (capture) => <TransferTaskProbe capture={capture} />,
    );
    const transfer = handle.latest();
    expect(transfer).toBeDefined();

    await act(async () => {
      await transfer!.mutateAsync({ taskId: 't-1', projectId: 'proj-1', extra: 'pm-2' });
    });
    await act(async () => {
      await transfer!.mutateAsync({ taskId: 't-2', projectId: 'proj-1', extra: 'pm-3' });
    });

    expect(recorder.commands).toHaveLength(2);
    expect(recorder.commands.every((command) => command.path === TASK_TRANSFER_PATH)).toBe(true);
    expect(recorder.commands[0]?.body).toStrictEqual({ targetOwner: 'pm-2' });
    expect(recorder.commands[1]?.body).toStrictEqual({ targetOwner: 'pm-3' });
    const keys = recorder.commands.map((command) => command.idempotencyKey);
    expect(keys.every((key) => typeof key === 'string' && key.length > 0)).toBe(true);
    expect(keys[0]).not.toBe(keys[1]);
  });

  it('task transfer rethrows an ApiError refusal unchanged (message, reason and correlation id)', async () => {
    const original = apiErrorOf(400, 'InvalidTarget', 'corr-8');
    const handle = renderHookTree<UseMutationResult<ProjectTask, Error, TaskTransferVariables>>(
      resolvingPostErrorClient(original),
      (capture) => <TransferTaskProbe capture={capture} />,
    );
    const transfer = handle.latest();
    expect(transfer).toBeDefined();

    let caught: unknown;
    await act(async () => {
      try {
        await transfer!.mutateAsync({ taskId: 't-1', projectId: 'proj-1', extra: 'g-1' });
      } catch (err) {
        caught = err;
      }
    });
    expect(caught).toBe(original);
    const error = asApiError(caught);
    expect(error.status).toBe(400);
    expect(error.reason).toBe('InvalidTarget');
    expect(error.parsed.correlationId).toBe('corr-8');
    expect(error.message).toBe('InvalidTarget from project-management');
  });
});

/* -------------------------------------------------------------------------- */
/* Fallback poll parity (task 5.1)                                            */
/* -------------------------------------------------------------------------- */

describe('portal__project_queries__fallback_poll_parity', () => {
  it('keeps the unassigned queue and the group queue on the ≥ 30 s fallback poll', async () => {
    const pm = fakePmClient({ GET: async () => ({ data: [] }) });
    const handle = renderQueryHook<{
      queue: UseQueryResult<UnassignedQueueEntry[]>;
      groupQueue: UseQueryResult<GroupQueueEntry[]>;
    }>((capture) => <QueuePollsProbe capture={capture} />, pm);

    await waitFor(() => expect(handle.latest()?.queue.isSuccess && handle.latest()?.groupQueue.isSuccess).toBe(true));

    expectFallbackPoll(handle.queryClient, ['queue']);
    expectFallbackPoll(handle.queryClient, ['groupQueue']);
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });
});
