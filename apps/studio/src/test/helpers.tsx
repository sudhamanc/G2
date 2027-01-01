/**
 * Test helpers — render the reference-data screen (or a route) inside the
 * provider stack with fake API clients and a fixed auth user. Everything the
 * views consume is injectable; nothing hits the network.
 *
 * The orchestration fake dispatches GET/POST by path, records every call
 * (method, path, path params, query, body, headers) on the shared call log and
 * throws `ApiError` from an `{ error }` result, mirroring the real auth-fetch
 * wrapper. Fixtures carry the design's seed values for the order-operations
 * screens.
 */
import { render, type RenderResult } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { vi } from 'vitest';
import type { components as OrchestrationComponents } from '@galaxy/api-clients/generated/orchestration';
import type { components as EventHubComponents } from '@galaxy/api-clients/generated/event-hub';
import type { LiveEvent } from '@galaxy/ui-kit';
import { AuthContext, type AuthContextValue } from '@/lib/auth/AuthProvider';
import {
  ClientsProvider,
  ORCHESTRATION_TMF_BASE,
  type EventHubClient,
  type GalaxyStudioClients,
} from '@/lib/api/clients';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import { rolesOfGroups } from '@/lib/roles';
import type { ReferenceDataEntry } from '@/features/reference-data/useReferenceData';

type ProcessFlow = OrchestrationComponents['schemas']['ProcessFlow'];
type Job = OrchestrationComponents['schemas']['Job'];
type OrderStatus = OrchestrationComponents['schemas']['OrderStatus'];
type FalloutTask = OrchestrationComponents['schemas']['FalloutTask'];
type DeadLetterMessage = EventHubComponents['schemas']['DeadLetterMessage'];
type RedriveResult = EventHubComponents['schemas']['RedriveResult'];

export interface FakeCall {
  method: 'GET' | 'POST' | 'PATCH';
  path: string;
  body?: unknown;
  headers?: Record<string, string>;
  query?: Record<string, unknown>;
  /** Path parameters passed through the generated client's `params.path`. */
  pathParams?: Record<string, unknown>;
}

export interface FakeClientOptions {
  GET?: (
    path: string,
    query?: Record<string, unknown>,
    pathParams?: Record<string, unknown>,
  ) => Promise<{ data?: unknown; error?: unknown }>;
  POST?: (
    path: string,
    body?: unknown,
    headers?: Record<string, string>,
    pathParams?: Record<string, unknown>,
  ) => Promise<{ data?: unknown; error?: unknown }>;
  PATCH?: (
    path: string,
    body?: unknown,
    pathParams?: Record<string, unknown>,
    headers?: Record<string, string>,
  ) => Promise<{ data?: unknown; error?: unknown }>;
}

export interface FakeClients {
  clients: GalaxyStudioClients;
  calls: FakeCall[];
}

type FakeResult = { data?: unknown; error?: unknown };

/** Throw the TMF `ApiError` from an `{ error }` result (auth-fetch wrapper mirror). */
async function wrapFakeResult<T extends FakeResult>(result: T | Promise<T>): Promise<T> {
  const resolved = await result;
  if (resolved.error) {
    const err = resolved.error as Record<string, unknown>;
    throw new ApiError(
      parseTmfError(
        typeof err.status === 'number' ? err.status : 400,
        err,
        typeof err.correlationId === 'string' ? err.correlationId : null,
      ),
    );
  }
  return resolved;
}

function mergeHeaders(...sources: (Record<string, string> | undefined)[]): Record<string, string> | undefined {
  const merged: Record<string, string> = {};
  for (const source of sources) {
    if (source) Object.assign(merged, source);
  }
  return Object.keys(merged).length > 0 ? merged : undefined;
}

interface FakeRequest {
  body?: unknown;
  headers?: Record<string, string>;
  params?: {
    path?: Record<string, unknown>;
    query?: Record<string, unknown>;
    header?: Record<string, string>;
  };
}

/** A catalog-client fake that dispatches by path. A handler's `{ error }`
 *  result THROWS an ApiError, mirroring the real client's auth-fetch wrapper
 *  (the API's TMF error becomes the thrown error). Calls are pushed onto the
 *  SHARED log so both scopes' calls are visible to the test. */
function fakeCatalogClient(opts: FakeClientOptions, calls: FakeCall[]) {
  const client = {
    GET: vi.fn(async (path: string, request?: FakeRequest) => {
      calls.push({
        method: 'GET',
        path,
        query: request?.params?.query,
        pathParams: request?.params?.path,
        headers: mergeHeaders(request?.params?.header, request?.headers),
      });
      return wrapFakeResult(opts.GET?.(path, request?.params?.query, request?.params?.path) ?? { data: [] });
    }),
    POST: vi.fn(async (path: string, request?: FakeRequest) => {
      const headers = mergeHeaders(request?.params?.header, request?.headers);
      calls.push({ method: 'POST', path, body: request?.body, headers, pathParams: request?.params?.path });
      return wrapFakeResult(opts.POST?.(path, request?.body, headers, request?.params?.path) ?? { data: {} });
    }),
    PATCH: vi.fn(async (path: string, request?: FakeRequest) => {
      const headers = mergeHeaders(request?.params?.header, request?.headers);
      calls.push({
        method: 'PATCH',
        path,
        body: request?.body,
        headers,
        query: request?.params?.path,
        pathParams: request?.params?.path,
      });
      return wrapFakeResult(opts.PATCH?.(path, request?.body, request?.params?.path, headers) ?? { data: {} });
    }),
  };
  return { client, calls };
}

export interface FakeOrchestrationClient {
  client: GalaxyStudioClients['orchestration'];
  calls: FakeCall[];
}

/** An orchestration-client fake (GET/POST dispatch by path) sharing the given
 *  call log. A handler's `{ error }` result throws an `ApiError`. */
export function fakeOrchestrationClient(
  opts: FakeClientOptions = {},
  calls: FakeCall[] = [],
): FakeOrchestrationClient {
  const client = {
    GET: vi.fn(async (path: string, request?: FakeRequest) => {
      const query = request?.params?.query;
      const pathParams = request?.params?.path;
      calls.push({
        method: 'GET',
        path,
        query,
        pathParams,
        headers: mergeHeaders(request?.params?.header, request?.headers),
      });
      return wrapFakeResult(opts.GET?.(path, query, pathParams) ?? { data: [] });
    }),
    POST: vi.fn(async (path: string, request?: FakeRequest) => {
      const headers = mergeHeaders(request?.params?.header, request?.headers);
      const pathParams = request?.params?.path;
      calls.push({ method: 'POST', path, body: request?.body, headers, pathParams });
      return wrapFakeResult(opts.POST?.(path, request?.body, headers, pathParams) ?? { data: {} });
    }),
  };
  return { client: client as unknown as GalaxyStudioClients['orchestration'], calls };
}

export interface FakeEventHubClient {
  client: EventHubClient;
  calls: FakeCall[];
}

/** An event-hub-client fake (GET/POST dispatch by path) sharing the given call
 *  log. A handler's `{ error }` result throws an `ApiError`, mirroring the real
 *  auth-fetch wrapper. */
export function fakeEventHubClient(
  opts: FakeClientOptions = {},
  calls: FakeCall[] = [],
): FakeEventHubClient {
  const client = {
    GET: vi.fn(async (path: string, request?: FakeRequest) => {
      const query = request?.params?.query;
      const pathParams = request?.params?.path;
      calls.push({
        method: 'GET',
        path,
        query,
        pathParams,
        headers: mergeHeaders(request?.params?.header, request?.headers),
      });
      return wrapFakeResult(opts.GET?.(path, query, pathParams) ?? { data: [] });
    }),
    POST: vi.fn(async (path: string, request?: FakeRequest) => {
      const headers = mergeHeaders(request?.params?.header, request?.headers);
      const pathParams = request?.params?.path;
      calls.push({ method: 'POST', path, body: request?.body, headers, pathParams });
      return wrapFakeResult(opts.POST?.(path, request?.body, headers, pathParams) ?? { data: {} });
    }),
  };
  return { client: client as unknown as EventHubClient, calls };
}

/** Both catalog scopes, the orchestration client, the identity-access client
 *  and the event-hub client share the fake options and the call log (tests pin
 *  which scope a call went to via the calls log). */
export function fakeStudioClients(opts: FakeClientOptions = {}): FakeClients {
  const calls: FakeCall[] = [];
  const product = fakeCatalogClient(opts, calls);
  const service = fakeCatalogClient(opts, calls);
  const orchestration = fakeOrchestrationClient(opts, calls);
  const identity = fakeCatalogClient(opts, calls);
  const eventHub = fakeEventHubClient(opts, calls);
  return {
    clients: {
      productCatalog: product.client as unknown as GalaxyStudioClients['productCatalog'],
      serviceCatalog: service.client as unknown as GalaxyStudioClients['serviceCatalog'],
      orchestration: orchestration.client,
      identityAccess: identity.client as unknown as GalaxyStudioClients['identityAccess'],
      eventHub: eventHub.client,
    },
    calls,
  };
}

export interface RenderScreenOptions {
  /** Cognito groups of the fixed user (canonical names). */
  groups?: string[];
  clients?: FakeClientOptions;
}

export interface RenderScreenResult extends RenderResult {
  calls: FakeCall[];
  queryClient: QueryClient;
}

export function renderScreen(options: RenderScreenOptions = {}): RenderScreenResult {
  const { groups = ['orderOperations'], clients = {} } = options;
  const fake = fakeStudioClients(clients);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const authValue: AuthContextValue = {
    status: 'signedIn',
    user: { sub: 'test-sub', groups, roles: rolesOfGroups(groups), email: 'ops@galaxy.test' },
    getAccessToken: () => 'fake-token',
    signIn: vi.fn(async () => undefined),
    signOut: vi.fn(),
  };
  const result = render(
    <AuthContext.Provider value={authValue}>
      <QueryClientProvider client={queryClient}>
        <ClientsProvider clients={fake.clients}>
          <ScreenUnderTest />
        </ClientsProvider>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
  return { ...result, calls: fake.calls, queryClient };
}

// Imported lazily to keep the helper's import graph small.
import { ReferenceDataScreen } from '@/features/reference-data/ReferenceDataScreen';

function ScreenUnderTest() {
  return <ReferenceDataScreen />;
}

/** A reference-data entry fixture (id/href/@type per the TMF630 shape). */
export function entryFixture(overrides: Partial<ReferenceDataEntry> & { id: string; code: string }): ReferenceDataEntry {
  return {
    href: `/tmf-api/productCatalogManagement/v5/referenceData/${overrides.id}`,
    '@type': 'ReferenceData',
    type: 'reasonCode',
    name: `Entry ${overrides.code}`,
    status: 'active',
    ...overrides,
  } as ReferenceDataEntry;
}

/* -------------------------------------------------------------------------- */
/* Order-operations fixtures (design › Test design hooks › Seed data)          */
/* -------------------------------------------------------------------------- */

/** Seed plan items keyed by id: pi-1 completed; pi-2 waiting (PONR, jeopardy);
 *  pi-3 pending depending on pi-2; pi-4/pi-5 on po-2; pi-6 past PONR; pi-7
 *  pending without a fallout task. */
const JOB_SEEDS: Record<string, Partial<Job>> = {
  'pi-1': {
    processFlowId: 'plan-po-1',
    state: 'completed',
    stepId: 'validate-order',
    stepName: 'Validate order',
    attempt: 1,
  },
  'pi-2': {
    processFlowId: 'plan-po-1',
    state: 'waiting',
    stepId: 'activate-security',
    stepName: 'Activate security',
    dependsOn: ['pi-1'],
    ponr: true,
    pastPONR: false,
    jeopardy: true,
    attempt: 1,
  },
  'pi-3': {
    processFlowId: 'plan-po-1',
    state: 'pending',
    stepId: 'commission-service',
    stepName: 'Commission service',
    dependsOn: ['pi-2'],
    attempt: 1,
  },
  'pi-4': {
    processFlowId: 'plan-po-2',
    state: 'fallout',
    stepId: 'design-connectivity',
    stepName: 'Design connectivity',
    attempt: 1,
  },
  'pi-5': {
    processFlowId: 'plan-po-2',
    state: 'pending',
    stepId: 'activate-connectivity',
    stepName: 'Activate connectivity',
    dependsOn: ['pi-4'],
    attempt: 1,
  },
  'pi-6': {
    processFlowId: 'plan-po-2',
    state: 'fallout',
    stepId: 'cut-over-service',
    stepName: 'Cut over service',
    ponr: true,
    pastPONR: true,
    attempt: 1,
  },
  'pi-7': {
    processFlowId: 'plan-po-1',
    state: 'pending',
    stepId: 'provision-cpe',
    stepName: 'Provision CPE',
    attempt: 1,
  },
};

/** Build a plan-item (`Job`) fixture; known ids carry the seeded values. */
export function jobFixture(overrides: Partial<Job> & { id: string }): Job {
  const { id, ...rest } = overrides;
  const seed = JOB_SEEDS[id] ?? {};
  return {
    id,
    href: `${ORCHESTRATION_TMF_BASE}/job/${id}`,
    '@type': 'Job',
    processFlowId: 'plan-po-1',
    state: 'pending',
    dependsOn: [],
    ponr: false,
    pastPONR: false,
    jeopardy: false,
    attempt: 1,
    ...seed,
    ...rest,
  };
}

/** Build an orchestration-plan (`ProcessFlow`) fixture: default `plan-po-1`
 *  for order `po-1`, generation 2, with the seeded jobs pi-1/pi-2/pi-3
 *  (`po-2` defaults to pi-4/pi-5/pi-6). */
export function processFlowFixture(overrides: Partial<ProcessFlow> = {}): ProcessFlow {
  const id = overrides.id ?? 'plan-po-1';
  const productOrderId = overrides.productOrderId ?? 'po-1';
  const defaultJobIds = productOrderId === 'po-2' ? ['pi-4', 'pi-5', 'pi-6'] : ['pi-1', 'pi-2', 'pi-3'];
  return {
    id,
    href: `${ORCHESTRATION_TMF_BASE}/processFlow/${id}`,
    '@type': 'ProcessFlow',
    state: 'active',
    productOrderId,
    generation: 2,
    jeopardy: productOrderId === 'po-2',
    processFlowSpecification: 'OTT Security',
    job: defaultJobIds.map((jobId) => jobFixture({ id: jobId, processFlowId: id })),
    ...overrides,
  };
}

/** Build an order-status roll-up fixture: default `po-1` active, jeopardy
 *  raised, 3 items total, 1 completed, 0 failed. */
export function orderStatusFixture(overrides: Partial<OrderStatus> = {}): OrderStatus {
  return {
    productOrderId: 'po-1',
    planId: 'plan-po-1',
    state: 'active',
    jeopardy: true,
    itemsTotal: 3,
    itemsCompleted: 1,
    itemsRunning: 0,
    itemsPending: 2,
    itemsFailed: 0,
    ...overrides,
  };
}

/** Seed fallout tasks keyed by id: ft-2/po-1/pi-2, ft-4/po-2/pi-4,
 *  ft-6/po-2/pi-6 open; ft-1 resolved. */
const FALLOUT_TASK_SEEDS: Record<string, Partial<FalloutTask>> = {
  'ft-2': {
    state: 'open',
    planId: 'plan-po-1',
    itemId: 'pi-2',
    productOrderId: 'po-1',
    failureReason: 'adapter-timeout',
    attempts: 3,
    lastAction: null,
  },
  'ft-4': {
    state: 'open',
    planId: 'plan-po-2',
    itemId: 'pi-4',
    productOrderId: 'po-2',
    failureReason: 'callback-timeout',
    attempts: 1,
    lastAction: null,
  },
  'ft-6': {
    state: 'open',
    planId: 'plan-po-2',
    itemId: 'pi-6',
    productOrderId: 'po-2',
    failureReason: 'target-4xx',
    attempts: 1,
    lastAction: null,
  },
  'ft-1': {
    state: 'resolved',
    planId: 'plan-po-1',
    itemId: 'pi-1',
    productOrderId: 'po-1',
    failureReason: 'adapter-timeout',
    attempts: 1,
    lastAction: 'retry',
    resolvedAt: '2026-12-18T10:00:00Z',
  },
};

/** Build a fallout-task (`FalloutTask`) fixture; known ids carry the seeds. */
export function falloutTaskFixture(overrides: Partial<FalloutTask> & { id: string }): FalloutTask {
  const { id, ...rest } = overrides;
  const seed = FALLOUT_TASK_SEEDS[id] ?? {};
  return {
    id,
    href: `${ORCHESTRATION_TMF_BASE}/falloutTask/${id}`,
    '@type': 'FalloutTask',
    state: 'open',
    planId: 'plan-po-1',
    itemId: 'pi-2',
    productOrderId: 'po-1',
    failureReason: 'adapter-timeout',
    attempts: 1,
    lastAction: null,
    ...seed,
    ...rest,
  };
}

export interface LiveEventFixtureInput {
  id?: string;
  type: string;
  subject?: string;
  orderId?: string;
  correlationId?: string;
  data?: Record<string, unknown>;
}

/** Build a LiveEvent from the pinned CloudEvents envelope fields (the channel
 *  payload mapped to `LiveEvent` by the transport). */
export function liveEventFixture(input: LiveEventFixtureInput): LiveEvent {
  const event: LiveEvent = { type: input.type };
  if (input.id !== undefined) event.id = input.id;
  if (input.subject !== undefined) event.subject = input.subject;
  if (input.orderId !== undefined) event.orderId = input.orderId;
  if (input.correlationId !== undefined) event.correlationId = input.correlationId;
  if (input.data !== undefined) event.data = input.data;
  return event;
}

/* -------------------------------------------------------------------------- */
/* Dead-letter fixtures (design › Test design hooks › Studio test doubles)    */
/* -------------------------------------------------------------------------- */

/** Seed dead-lettered messages keyed by id: dl-1 (walking-skeleton-demo,
 *  receive count 5, product-ordering envelope), dl-2 (project-management,
 *  orchestration fallout envelope), dl-3 (unparseable body `{"raw":"not-json"}`). */
const DEAD_LETTER_SEEDS: Record<string, Partial<DeadLetterMessage>> = {
  'dl-1': {
    consumerId: 'walking-skeleton-demo',
    approximateReceiveCount: 5,
    approximateFirstReceiveTimestamp: '2026-12-18T09:50:00Z',
    body: {
      version: '0',
      id: 'evt-dl-1',
      'detail-type': 'galaxy.product-ordering.ProductOrderStateChangeEvent',
      source: 'urn:galaxy:product-ordering',
      detail: {
        specversion: '1.0',
        id: 'evt-dl-1',
        source: 'urn:galaxy:product-ordering',
        type: 'galaxy.product-ordering.ProductOrderStateChangeEvent',
        subject: 'po-1',
        correlationid: 'corr-1',
        orderid: 'po-1',
        data: {
          eventId: 'evt-dl-1',
          eventTime: '2026-12-18T09:50:00Z',
          eventType: 'ProductOrderStateChangeEvent',
          correlationId: 'corr-1',
          event: { productOrder: { id: 'po-1', state: 'inProgress' } },
        },
      },
    },
  },
  'dl-2': {
    consumerId: 'project-management',
    approximateReceiveCount: 2,
    approximateFirstReceiveTimestamp: '2026-12-18T09:55:00Z',
    body: {
      version: '0',
      id: 'evt-dl-2',
      'detail-type': 'galaxy.orchestration.PlanItemFalloutEvent',
      source: 'urn:galaxy:orchestration',
      detail: {
        specversion: '1.0',
        id: 'evt-dl-2',
        source: 'urn:galaxy:orchestration',
        type: 'galaxy.orchestration.PlanItemFalloutEvent',
        subject: 'pi-2',
        correlationid: 'corr-2',
        data: {
          eventId: 'evt-dl-2',
          eventTime: '2026-12-18T09:55:00Z',
          eventType: 'PlanItemFalloutEvent',
          correlationId: 'corr-2',
          event: { job: { id: 'pi-2', state: 'fallout' } },
        },
      },
    },
  },
  'dl-3': {
    consumerId: 'walking-skeleton-demo',
    approximateReceiveCount: 1,
    approximateFirstReceiveTimestamp: '2026-12-18T09:58:00Z',
    body: { raw: 'not-json' },
  },
};

/** Build a dead-lettered message (`DeadLetterMessage`) fixture; known ids carry the seeds. */
export function deadLetterFixture(
  overrides: Partial<DeadLetterMessage> & { id: string },
): DeadLetterMessage {
  const { id, ...rest } = overrides;
  const seed = DEAD_LETTER_SEEDS[id] ?? {};
  return {
    id,
    '@type': 'DeadLetterMessage',
    messageId: id,
    consumerId: 'walking-skeleton-demo',
    approximateReceiveCount: 1,
    body: {},
    ...seed,
    ...rest,
  };
}

/** Build a redrive result (`RedriveResult`) fixture for message `dl-1`. */
export function redriveResultFixture(overrides: Partial<RedriveResult> = {}): RedriveResult {
  return {
    messageId: 'dl-1',
    consumerId: 'walking-skeleton-demo',
    eventId: 'evt-1',
    redrivenAt: '2026-12-18T10:05:00Z',
    ...overrides,
  };
}

/** The `{ error }` result a fake client returns for a TMF refusal (throws `ApiError`). */
export function tmfError(
  status: number,
  reason: string,
  message?: string,
  correlationId: string | null = null,
): { error: Record<string, unknown> } {
  const error: Record<string, unknown> = { status, code: String(status), reason };
  if (message !== undefined) error.message = message;
  if (correlationId !== null) error.correlationId = correlationId;
  return { error };
}
