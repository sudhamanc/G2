/**
 * Task 3.6 — Portal project status live component tests (design LLD-D3 /
 * Portal invalidation map / UI › Test design hooks; threat-model T4, T5, T6,
 * I2, D1).
 *
 * Covers the seven Portal live scenarios in `specs/project-portal/spec.md`
 * against the real route tree, the delivered `ProjectStatusView`, the Portal
 * live-events wrapper and the shared ui-kit provider, with a fake transport
 * and a stateful fake project-management client:
 *
 * 1. `portal__project_status_live__service_in_progress_live` — an order
 *    `inProgress` event updates `site-b` and its "OTT Security" service
 *    without a reload.
 * 2. `portal__project_status_live__milestone_jeopardy_live` — a milestone
 *    jeopardy event adds the badge/icon/reason and a cleared event removes
 *    them.
 * 3. `portal__project_status_live__completion_live` — the completion pair
 *    (order completed + `ms-1` achieved) shows the service completed and the
 *    milestone achieved with its achieved date.
 * 4. `portal__project_status_live__redelivered_event_unchanged` — the same
 *    event id twice causes one invalidation/refetch and leaves the display
 *    unchanged.
 * 5. `portal__project_status_live__other_project_event_no_change` — another
 *    project's event refetches no open-view key and shows no other-customer
 *    data.
 * 6. `portal__project_status_live__no_endpoint_stale_banner_first_load` —
 *    `endpoint: null` shows the `not-configured` stale banner from first
 *    load and every status query polls at `FALLBACK_POLL_MS`.
 * 7. `portal__project_status_live__lost_connection_stale_banner_and_reconnect`
 *    — `disconnected` shows the stale banner, keeps the last status and the
 *    30 s poll, and a reconnect restores the live indicator and resumes
 *    updates.
 *
 * Event delivery note: `fakeTransport.emit` walks every active subscription
 * (the session also subscribes `/users/pm-1/followups`). The shared provider
 * dedupes by event `id` across deliveries, so a broadcast event with an `id`
 * would be consumed by the follow-ups subscription first and never mapped
 * with the project's invalidation context. AppSync delivers a `data` frame to
 * one subscription, so these tests hand the event to the recorded
 * `/projects/proj-1` subscription handler directly.
 *
 * No timers and no page reload: the fake transport emits the event, the
 * invalidation marks the active queries stale, TanStack Query refetches
 * immediately and the stateful fake client returns the updated projection; the
 * assertions run against the same rendered tree.
 */
import type { QueryClient as QueryClientType } from '@tanstack/react-query';
import { act, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { components } from '@galaxy/api-clients/generated/project-management';
import {
  fakePmClient,
  fakeTransport,
  liveEventFixture,
  milestoneFixture,
  projectFixture,
  renderRoute,
  siteFixture,
  type FakeClient,
  type FakeTransport,
} from '@/test/helpers';
import { EVENT_TYPES, FALLBACK_POLL_MS } from '@/lib/events/invalidation';
import type { LiveEvent } from '@/lib/events/transport';
import { ROLES } from '@/lib/roles';

type CustomerProject = components['schemas']['CustomerProject'];
type Milestone = components['schemas']['Milestone'];
type ProjectSite = components['schemas']['ProjectSite'];

const PM = { sub: 'pm-1', groups: [ROLES.customerProjectManager] };
const PROJECT_CHANNEL = '/projects/proj-1';
const PROJECT_PATH = '/tmf-api/projectManagement/v5/customerProject/{id}';
const SITES_PATH = '/tmf-api/projectManagement/v5/projectSite';
const MILESTONE_PATH = '/tmf-api/projectManagement/v5/milestone';

const PROJ1: CustomerProject = projectFixture({
  id: 'proj-1',
  name: 'Acme rollout',
  customerExternalId: 'ext-cust-9',
  state: 'active',
});

// Seed sites from helpers: site-a carries OTT Security completed + DIA
// inProgress; site-b carries "OTT Security" pending (order item oi-9, po-2).
const SITE_A: ProjectSite = siteFixture({ id: 'site-a' });
const SITE_B_PENDING: ProjectSite = siteFixture({ id: 'site-b' });

function siteBWithStatus(status: string): ProjectSite {
  return siteFixture({
    id: 'site-b',
    rolledUpStatus: status,
    services: [
      {
        orderItemId: 'oi-9',
        orderId: 'po-2',
        name: 'OTT Security',
        fulfillmentStatus: status,
      },
    ],
  });
}

const SITE_B_IN_PROGRESS = siteBWithStatus('inProgress');
const SITE_B_COMPLETED = siteBWithStatus('completed');

const MS2_CLEAR: Milestone = milestoneFixture({
  id: 'ms-2',
  jeopardy: false,
  jeopardyReason: undefined,
});
const MS2_JEOPARDY: Milestone = milestoneFixture({
  id: 'ms-2',
  jeopardy: true,
  jeopardyReason: 'Order item oi-9 is in jeopardy',
});
const MS1_PENDING: Milestone = milestoneFixture({
  id: 'ms-1',
  state: 'pending',
  jeopardy: false,
  achievedDate: undefined,
});
const MS1_ACHIEVED: Milestone = milestoneFixture({ id: 'ms-1' });

/** A generated-client GET response shape with a raw `X-Total-Count` header. */
function responseWithTotal<T>(data: T[], total: number | null) {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  if (total !== null) headers.set('X-Total-Count', String(total));
  return { data, response: new Response(null, { status: 200, headers }) };
}

interface ServerProjections {
  project: CustomerProject;
  sites: ProjectSite[];
  milestones: Milestone[];
}

/**
 * A stateful fake project-management client: tests mutate `state` to represent
 * the projection after the server applied an event, then emit the event; the
 * invalidation triggers a refetch and the projection re-read shows the new
 * state (projection re-read is authoritative — LLD-D3).
 */
function makeLiveClient(
  initial: Partial<ServerProjections> = {},
): { pm: FakeClient; state: ServerProjections } {
  const state: ServerProjections = {
    project: PROJ1,
    sites: [SITE_A, SITE_B_PENDING],
    milestones: [MS2_CLEAR, MS1_ACHIEVED],
    ...initial,
  };
  const pm = fakePmClient({
    GET: async (path) => {
      if (path === PROJECT_PATH) return { data: state.project };
      if (path === SITES_PATH) return responseWithTotal(state.sites, state.sites.length);
      if (path === MILESTONE_PATH) return responseWithTotal(state.milestones, state.milestones.length);
      return { data: [] };
    },
  });
  return { pm, state };
}

async function renderStatusLive(opts: {
  pm: FakeClient;
  transport?: FakeTransport;
  endpoint?: string | null;
  settle?: boolean;
}) {
  return renderRoute('/projects/proj-1/status', {
    user: PM,
    pm: opts.pm,
    transport: opts.transport,
    endpoint: opts.endpoint,
    settle: opts.settle,
  });
}

/** Wait for the live session to open the project channel. */
async function waitForProjectSubscription(transport: FakeTransport): Promise<void> {
  await waitFor(() =>
    expect(transport.state.subscriptions.some((sub) => sub.paths.includes(PROJECT_CHANNEL))).toBe(
      true,
    ),
  );
}

/**
 * Deliver an event on the open `/projects/proj-1` channel. The fake transport
 * records one handler per subscription; AppSync delivers a data frame to its
 * own subscription, so the event goes to the project channel's handler only
 * (not broadcast to the follow-ups subscription).
 */
async function emitOnProjectChannel(transport: FakeTransport, event: LiveEvent): Promise<void> {
  const subscription = transport.state.subscriptions.find((sub) =>
    sub.paths.includes(PROJECT_CHANNEL),
  );
  if (!subscription) throw new Error(`no active ${PROJECT_CHANNEL} subscription`);
  await act(async () => {
    subscription.handler(event);
  });
}

function orderEvent(id: string, orderId: string, state: string): LiveEvent {
  return liveEventFixture({
    id,
    type: EVENT_TYPES.productOrderStateChange,
    subject: orderId,
    orderId,
    correlationId: `corr-${id}`,
    data: { event: { productOrder: { id: orderId, state } } },
  });
}

function milestoneEvent(
  id: string,
  milestoneId: string,
  fields: { state: string; jeopardy: boolean; jeopardyReason?: string; achievedDate?: string },
): LiveEvent {
  return liveEventFixture({
    id,
    type: EVENT_TYPES.milestoneStateChange,
    subject: milestoneId,
    orderId: milestoneId === 'ms-1' ? 'po-1' : 'po-2',
    correlationId: `corr-${id}`,
    data: { event: { milestone: { id: milestoneId, ...fields } } },
  });
}

function countCalls(pm: FakeClient, path: string): number {
  return pm.calls.filter((call) => call.path === path).length;
}

/* -------------------------------------------------------------------------- */
/* QueryClient capture (assert every status query polls at FALLBACK_POLL_MS)   */
/* -------------------------------------------------------------------------- */

const trackedQueryClients: unknown[] = vi.hoisted(() => []);

vi.mock('@tanstack/react-query', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@tanstack/react-query')>();
  class TrackedQueryClient extends actual.QueryClient {
    constructor(...args: ConstructorParameters<typeof actual.QueryClient>) {
      super(...args);
      trackedQueryClients.push(this);
    }
  }
  return { ...actual, QueryClient: TrackedQueryClient };
});

const STATUS_QUERY_KEYS = [
  ['project', 'proj-1'],
  ['projectSites', 'proj-1'],
  ['projectMilestones', 'proj-1'],
] as const;

function trackedQueryClient(): QueryClientType {
  const client = trackedQueryClients.at(-1);
  if (client === undefined) throw new Error('expected the rendered QueryClient to be tracked');
  return client as QueryClientType;
}

/** Every status query exists with `refetchInterval === FALLBACK_POLL_MS` (never faster). */
function expectStatusQueriesPollAtFallback(queryClient: QueryClientType): void {
  const keys = queryClient
    .getQueryCache()
    .getAll()
    .map((query) => JSON.stringify(query.queryKey))
    .sort();
  expect(keys).toEqual(STATUS_QUERY_KEYS.map((key) => JSON.stringify(key)).sort());
  for (const key of STATUS_QUERY_KEYS) {
    const query = queryClient.getQueryCache().find({ queryKey: key, exact: true });
    expect(query, JSON.stringify(key)).toBeDefined();
    const poll = query?.observers[0]?.options.refetchInterval;
    expect(poll).toBe(FALLBACK_POLL_MS);
    expect(poll).toBeGreaterThanOrEqual(30_000);
  }
}

/* -------------------------------------------------------------------------- */
/* 1. A service moving to in progress updates live                            */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_live__service_in_progress_live', () => {
  it('updates site-b and its OTT Security service to inProgress from the projection re-read without a reload', async () => {
    const transport = fakeTransport();
    const { pm, state } = makeLiveClient({ milestones: [MS2_CLEAR, MS1_ACHIEVED] });
    await renderStatusLive({ pm, transport });
    await screen.findByTestId('project-site-row-site-b');
    await waitForProjectSubscription(transport);
    const root = screen.getByTestId('project-status-view');

    // GIVEN site-b's OTT Security service is shown pending.
    expect(screen.getByTestId('project-site-status-site-b')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-site-status-site-b')).toHaveAttribute('data-tone', 'pending');
    expect(screen.getByTestId('project-site-service-name-site-b-oi-9')).toHaveTextContent(
      'OTT Security',
    );
    expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent(
      'pending',
    );
    expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveAttribute(
      'data-tone',
      'pending',
    );

    // The projection now reports the order in progress; the event is the trigger.
    state.sites = [SITE_A, SITE_B_IN_PROGRESS];
    await emitOnProjectChannel(transport, orderEvent('evt-po-2-in-progress', 'po-2', 'inProgress'));

    // THEN site-b and its OTT Security service show in progress, in the same tree.
    await waitFor(() =>
      expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent(
        'inProgress',
      ),
    );
    const serviceStatus = screen.getByTestId('project-site-service-status-site-b-oi-9');
    expect(serviceStatus).toHaveTextContent('inProgress');
    expect(serviceStatus).toHaveAttribute('data-tone', 'info');
    expect(serviceStatus.querySelector('svg')).not.toBeNull();
    expect(screen.getByTestId('project-site-service-name-site-b-oi-9')).toHaveTextContent(
      'OTT Security',
    );
    expect(screen.getByTestId('project-site-service-order-site-b-oi-9')).toHaveTextContent('po-2');

    const siteBStatus = screen.getByTestId('project-site-status-site-b');
    expect(siteBStatus).toHaveTextContent('inProgress');
    expect(siteBStatus).toHaveAttribute('data-tone', 'info');
    expect(siteBStatus.querySelector('svg')).not.toBeNull();

    // Other sites and statuses stay as before; no remount/reload occurred.
    expect(screen.getByTestId('project-status-view')).toBe(root);
    expect(screen.getByTestId('project-site-status-site-a')).toHaveTextContent('inProgress');
    expect(screen.getByTestId('project-site-service-status-site-a-oi-1')).toHaveTextContent(
      'completed',
    );
    expect(screen.getByTestId('project-site-service-status-site-a-oi-2')).toHaveTextContent(
      'inProgress',
    );
  });
});

/* -------------------------------------------------------------------------- */
/* 2. A milestone entering jeopardy appears live                              */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_live__milestone_jeopardy_live', () => {
  it('shows ms-2 in jeopardy with the badge, icon and reason, and removes them when cleared', async () => {
    const transport = fakeTransport();
    const { pm, state } = makeLiveClient({ milestones: [MS2_CLEAR, MS1_ACHIEVED] });
    await renderStatusLive({ pm, transport });
    await screen.findByTestId('project-milestone-row-ms-2');
    await waitForProjectSubscription(transport);
    const root = screen.getByTestId('project-status-view');

    // GIVEN ms-2 is not in jeopardy: em dash, no badge/icon, no reason.
    expect(screen.getByTestId('project-milestone-jeopardy-ms-2')).toHaveTextContent('—');
    expect(screen.getByTestId('project-milestone-jeopardy-ms-2').querySelector('svg')).toBeNull();
    expect(screen.queryByTestId('project-milestone-jeopardy-reason-ms-2')).not.toBeInTheDocument();
    expect(
      within(screen.getByTestId('project-milestone-row-ms-2')).queryByText('In jeopardy'),
    ).not.toBeInTheDocument();

    // WHEN the milestone state change reports ms-2 in jeopardy with its reason.
    state.milestones = [MS2_JEOPARDY, MS1_ACHIEVED];
    await emitOnProjectChannel(
      transport,
      milestoneEvent('evt-ms-2-jeopardy', 'ms-2', {
        state: 'pending',
        jeopardy: true,
        jeopardyReason: 'Order item oi-9 is in jeopardy',
      }),
    );

    await waitFor(() =>
      expect(screen.getByTestId('project-milestone-jeopardy-ms-2')).toHaveTextContent('In jeopardy'),
    );
    const jeopardy = screen.getByTestId('project-milestone-jeopardy-ms-2');
    expect(jeopardy).toHaveTextContent('In jeopardy');
    expect(jeopardy).toHaveAttribute('data-tone', 'jeopardy');
    expect(jeopardy.querySelector('svg')).not.toBeNull();
    const reason = screen.getByTestId('project-milestone-jeopardy-reason-ms-2');
    expect(reason).toHaveTextContent('Order item oi-9 is in jeopardy');
    expect(reason).toHaveTextContent('oi-9');
    expect(screen.getByTestId('project-milestone-state-ms-2')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-status-view')).toBe(root);

    // AND WHEN a cleared event is delivered, the badge/icon/reason are removed.
    state.milestones = [MS2_CLEAR, MS1_ACHIEVED];
    await emitOnProjectChannel(
      transport,
      milestoneEvent('evt-ms-2-jeopardy-cleared', 'ms-2', {
        state: 'pending',
        jeopardy: false,
      }),
    );

    await waitFor(() =>
      expect(screen.getByTestId('project-milestone-jeopardy-ms-2')).toHaveTextContent('—'),
    );
    expect(screen.getByTestId('project-milestone-jeopardy-ms-2').querySelector('svg')).toBeNull();
    expect(screen.queryByTestId('project-milestone-jeopardy-reason-ms-2')).not.toBeInTheDocument();
    expect(
      within(screen.getByTestId('project-milestone-row-ms-2')).queryByText('In jeopardy'),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId('project-milestone-state-ms-2')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-status-view')).toBe(root);
  });
});

/* -------------------------------------------------------------------------- */
/* 3. Completion appears live                                                 */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_live__completion_live', () => {
  it('shows the service completed and ms-1 achieved with its achieved date from the event pair', async () => {
    const transport = fakeTransport();
    const { pm, state } = makeLiveClient({
      sites: [SITE_A, SITE_B_IN_PROGRESS],
      milestones: [MS2_CLEAR, MS1_PENDING],
    });
    await renderStatusLive({ pm, transport });
    await screen.findByTestId('project-milestone-row-ms-1');
    await waitForProjectSubscription(transport);
    const root = screen.getByTestId('project-status-view');

    // GIVEN site-b's OTT Security service is inProgress and ms-1 is pending.
    expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent(
      'inProgress',
    );
    expect(screen.getByTestId('project-milestone-state-ms-1')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-milestone-state-ms-1')).toHaveAttribute('data-tone', 'pending');
    expect(screen.getByTestId('project-milestone-achieved-ms-1')).toHaveTextContent('—');

    // WHEN the completion pair is delivered: order completed + ms-1 achieved.
    state.sites = [SITE_A, SITE_B_COMPLETED];
    state.milestones = [MS2_CLEAR, MS1_ACHIEVED];
    await emitOnProjectChannel(transport, orderEvent('evt-po-2-completed', 'po-2', 'completed'));
    await emitOnProjectChannel(
      transport,
      milestoneEvent('evt-ms-1-achieved', 'ms-1', {
        state: 'achieved',
        jeopardy: false,
        achievedDate: '2027-02-20T10:00:00Z',
      }),
    );

    // THEN site-b's service shows completed and ms-1 shows achieved with its date.
    await waitFor(() =>
      expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent(
        'completed',
      ),
    );
    const serviceStatus = screen.getByTestId('project-site-service-status-site-b-oi-9');
    expect(serviceStatus).toHaveTextContent('completed');
    expect(serviceStatus).toHaveAttribute('data-tone', 'success');
    expect(serviceStatus.querySelector('svg')).not.toBeNull();
    expect(screen.getByTestId('project-site-status-site-b')).toHaveTextContent('completed');
    expect(screen.getByTestId('project-site-status-site-b')).toHaveAttribute('data-tone', 'success');

    await waitFor(() =>
      expect(screen.getByTestId('project-milestone-state-ms-1')).toHaveTextContent('achieved'),
    );
    const milestoneState = screen.getByTestId('project-milestone-state-ms-1');
    expect(milestoneState).toHaveTextContent('achieved');
    expect(milestoneState).toHaveAttribute('data-tone', 'success');
    expect(milestoneState.querySelector('svg')).not.toBeNull();

    const achieved = screen.getByTestId('project-milestone-achieved-ms-1');
    expect(achieved).not.toHaveTextContent('—');
    expect(achieved).toHaveTextContent('2027');
    expect(screen.getByTestId('project-status-view')).toBe(root);
  });
});

/* -------------------------------------------------------------------------- */
/* 4. A redelivered event leaves the display unchanged                        */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_live__redelivered_event_unchanged', () => {
  it('causes one invalidation/refetch for the same id twice and leaves the display unchanged', async () => {
    const transport = fakeTransport();
    const { pm, state } = makeLiveClient({ milestones: [MS2_CLEAR, MS1_ACHIEVED] });
    await renderStatusLive({ pm, transport });
    await screen.findByTestId('project-site-row-site-b');
    await waitForProjectSubscription(transport);
    const queryClient = trackedQueryClient();
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    const root = screen.getByTestId('project-status-view');

    // GIVEN site-b's OTT Security service is shown completed after its event was applied.
    state.sites = [SITE_A, SITE_B_COMPLETED];
    const completionEvent = orderEvent('evt-po-2-completed-redelivery', 'po-2', 'completed');
    await emitOnProjectChannel(transport, completionEvent);
    await waitFor(() =>
      expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent(
        'completed',
      ),
    );
    expect(screen.getByTestId('project-site-status-site-b')).toHaveTextContent('completed');

    // One invalidation per mapped key for the product-order event.
    const invalidatedKeys = invalidateSpy.mock.calls.map(
      (call) => (call[0] as { queryKey?: string[] }).queryKey,
    );
    expect(invalidatedKeys).toEqual([
      ['projectSites', 'proj-1'],
      ['projectMilestones', 'proj-1'],
      ['project', 'proj-1'],
      ['umbrellaRollup', 'proj-1'],
      ['productOrder', 'po-2'],
    ]);
    // One refetch per status query (initial read + one invalidation refetch).
    expect(countCalls(pm, PROJECT_PATH)).toBe(2);
    expect(countCalls(pm, SITES_PATH)).toBe(2);
    expect(countCalls(pm, MILESTONE_PATH)).toBe(2);
    expect(pm.calls).toHaveLength(6);

    // The service is shown once as completed; no other displayed status changes.
    expect(screen.getAllByTestId('project-site-service-status-site-b-oi-9')).toHaveLength(1);
    expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent(
      'completed',
    );
    expect(screen.getByTestId('project-site-service-status-site-a-oi-1')).toHaveTextContent(
      'completed',
    );
    expect(screen.getByTestId('project-site-service-status-site-a-oi-2')).toHaveTextContent(
      'inProgress',
    );
    expect(screen.getByTestId('project-milestone-state-ms-1')).toHaveTextContent('achieved');
    expect(screen.getByTestId('project-milestone-jeopardy-ms-2')).toHaveTextContent('—');

    // WHEN the same event (same id) is delivered again: no new invalidation, no new read.
    await emitOnProjectChannel(transport, completionEvent);
    expect(invalidateSpy.mock.calls).toHaveLength(5);
    expect(countCalls(pm, PROJECT_PATH)).toBe(2);
    expect(countCalls(pm, SITES_PATH)).toBe(2);
    expect(countCalls(pm, MILESTONE_PATH)).toBe(2);
    expect(pm.calls).toHaveLength(6);

    // Let any queued refetch/render flush; the display stays unchanged.
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getAllByTestId('project-site-service-status-site-b-oi-9')).toHaveLength(1);
    expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent(
      'completed',
    );
    expect(screen.getByTestId('project-site-status-site-b')).toHaveTextContent('completed');
    expect(screen.getByTestId('project-site-service-status-site-a-oi-2')).toHaveTextContent(
      'inProgress',
    );
    expect(screen.getByTestId('project-milestone-state-ms-1')).toHaveTextContent('achieved');
    expect(screen.getByTestId('project-status-view')).toBe(root);
  });
});

/* -------------------------------------------------------------------------- */
/* 5. An event of another project changes nothing                             */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_live__other_project_event_no_change', () => {
  it('does not refetch any open proj-1 key and displays no other-customer data', async () => {
    const transport = fakeTransport();
    const { pm } = makeLiveClient({ milestones: [MS2_CLEAR, MS1_ACHIEVED] });
    await renderStatusLive({ pm, transport });
    await screen.findByTestId('project-site-row-site-a');
    await screen.findByTestId('project-milestone-row-ms-2');
    await waitForProjectSubscription(transport);
    const queryClient = trackedQueryClient();
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    const root = screen.getByTestId('project-status-view');
    const callsBefore = pm.calls.length;

    // WHEN an event for another customer's project arrives on the channel.
    const otherProjectEvent = liveEventFixture({
      type: EVENT_TYPES.projectStateChange,
      subject: 'proj-9',
      orderId: 'po-9',
      correlationId: 'corr-other-project',
      data: {
        customerProjectId: 'proj-9',
        name: 'Other customer rollout',
        siteName: 'Other customer site',
      },
    });
    await emitOnProjectChannel(transport, otherProjectEvent);

    // The mapping used only the event's own proj-9 identifiers: no open proj-1 key.
    const invalidatedKeys = invalidateSpy.mock.calls.map(
      (call) => (call[0] as { queryKey?: string[] }).queryKey,
    );
    expect(invalidatedKeys).toHaveLength(5);
    expect(invalidatedKeys.every((key) => !key?.includes('proj-1'))).toBe(true);
    expect(invalidatedKeys).toContainEqual(['queue']);
    expect(invalidatedKeys).toContainEqual(['oversight']);
    expect(invalidatedKeys).toContainEqual(['project', 'proj-9']);
    expect(invalidatedKeys).toContainEqual(['projectSites', 'proj-9']);
    expect(invalidatedKeys).toContainEqual(['projectMilestones', 'proj-9']);

    // No proj-1 projection read was issued.
    expect(pm.calls).toHaveLength(callsBefore);
    expect(pm.calls.some((call) => JSON.stringify(call).includes('proj-9'))).toBe(false);

    // THEN proj-1's sites, services and milestones are unchanged and no other-customer data appears.
    expect(screen.getByTestId('project-status-view')).toBe(root);
    expect(screen.getByTestId('project-status-name')).toHaveTextContent('Acme rollout');
    expect(screen.getByTestId('project-status-customer')).toHaveTextContent('ext-cust-9');
    expect(screen.getByTestId('project-site-status-site-a')).toHaveTextContent('inProgress');
    expect(screen.getByTestId('project-site-service-status-site-a-oi-1')).toHaveTextContent(
      'completed',
    );
    expect(screen.getByTestId('project-site-service-status-site-a-oi-2')).toHaveTextContent(
      'inProgress',
    );
    expect(screen.getByTestId('project-site-status-site-b')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent(
      'pending',
    );
    expect(screen.getByTestId('project-milestone-state-ms-2')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-milestone-state-ms-1')).toHaveTextContent('achieved');
    expect(screen.queryByText(/Other customer/i)).not.toBeInTheDocument();
    expect(screen.queryAllByTestId(/proj-9/)).toHaveLength(0);
  });
});

/* -------------------------------------------------------------------------- */
/* 6. A view with no live connection shows the stale banner from first load   */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_live__no_endpoint_stale_banner_first_load', () => {
  it('shows the not-configured stale banner from first load and polls every status query at FALLBACK_POLL_MS', async () => {
    let releaseProject!: () => void;
    const projectGate = new Promise<void>((resolve) => {
      releaseProject = resolve;
    });
    const pm = fakePmClient({
      GET: async (path) => {
        if (path === PROJECT_PATH) {
          await projectGate;
          return { data: PROJ1 };
        }
        if (path === SITES_PATH) return responseWithTotal([SITE_A, SITE_B_PENDING], 2);
        if (path === MILESTONE_PATH) return responseWithTotal([MS2_CLEAR, MS1_ACHIEVED], 2);
        return { data: [] };
      },
    });
    const transport = fakeTransport();
    await renderStatusLive({ pm, transport, endpoint: null, settle: false });

    // From the first load (before the project projection resolves): banner,
    // indicator and loading state are already on screen.
    const banner = screen.getByTestId('live-stale-banner');
    expect(banner).toHaveAttribute('data-reason', 'not-configured');
    expect(banner).toHaveAttribute('role', 'status');
    expect(banner).toHaveTextContent(
      'Live updates are not configured — data refreshes at most every 30 seconds.',
    );
    expect(screen.getByTestId('live-indicator')).toHaveAttribute('data-state', 'disconnected');
    expect(screen.getByTestId('live-indicator')).toHaveTextContent('Offline — polling every 30 s');
    expect(screen.getByTestId('project-status-loading')).toBeInTheDocument();

    // No live endpoint: no transport is created, no socket opened, no subscription.
    expect(transport.state.connects).toBe(0);
    expect(transport.state.subscriptions).toHaveLength(0);

    // The projection still loads and renders, with the banner still shown.
    releaseProject();
    expect(await screen.findByTestId('project-site-row-site-a')).toBeInTheDocument();
    expect(screen.getByTestId('project-site-status-site-b')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-status-name')).toHaveTextContent('Acme rollout');
    expect(screen.getByTestId('live-stale-banner')).toHaveAttribute('data-reason', 'not-configured');

    // Every new status query polls at FALLBACK_POLL_MS (30 000 ms, never faster).
    const queryClient = trackedQueryClient();
    expectStatusQueriesPollAtFallback(queryClient);
  });
});

/* -------------------------------------------------------------------------- */
/* 7. A lost live connection shows a stale banner and slow refresh            */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_live__lost_connection_stale_banner_and_reconnect', () => {
  it('shows the disconnected banner, keeps the last status and 30 s poll, then reconnects and resumes updates', async () => {
    const transport = fakeTransport();
    const { pm, state } = makeLiveClient({ milestones: [MS2_CLEAR, MS1_ACHIEVED] });
    await renderStatusLive({ pm, transport });
    await screen.findByTestId('project-site-row-site-b');
    await waitForProjectSubscription(transport);
    await waitFor(() =>
      expect(screen.getByTestId('live-indicator')).toHaveAttribute('data-state', 'connected'),
    );
    expect(screen.queryByTestId('live-stale-banner')).not.toBeInTheDocument();
    const queryClient = trackedQueryClient();
    expectStatusQueriesPollAtFallback(queryClient);
    const root = screen.getByTestId('project-status-view');

    // GIVEN the view is open while connected; the last status is site-b pending.
    expect(screen.getByTestId('project-site-status-site-b')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent(
      'pending',
    );
    expect(pm.calls).toHaveLength(3);

    // WHEN the live connection is lost.
    await act(async () => {
      transport.emitState('disconnected');
    });

    const banner = screen.getByTestId('live-stale-banner');
    expect(banner).toHaveAttribute('data-reason', 'disconnected');
    expect(banner).toHaveAttribute('role', 'status');
    expect(banner).toHaveTextContent(
      'Live updates are interrupted — data may be up to 30 seconds stale. Reconnecting…',
    );
    expect(screen.getByTestId('live-indicator')).toHaveAttribute('data-state', 'disconnected');
    expect(screen.getByTestId('live-indicator')).toHaveTextContent('Offline — polling every 30 s');

    // THEN the last status stays visible (same tree, no reload) and the poll stays 30 s.
    expect(screen.getByTestId('project-status-view')).toBe(root);
    expect(screen.getByTestId('project-site-status-site-b')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent(
      'pending',
    );
    expect(screen.getByTestId('project-milestone-state-ms-1')).toHaveTextContent('achieved');
    expectStatusQueriesPollAtFallback(queryClient);
    expect(pm.calls).toHaveLength(3);

    // AND WHEN the live connection is restored.
    await act(async () => {
      transport.emitState('connected');
    });
    await waitFor(() =>
      expect(screen.getByTestId('live-indicator')).toHaveAttribute('data-state', 'connected'),
    );
    expect(screen.queryByTestId('live-stale-banner')).not.toBeInTheDocument();
    await waitForProjectSubscription(transport);

    // THEN updates resume: the next order event updates site-b in place.
    state.sites = [SITE_A, SITE_B_IN_PROGRESS];
    await emitOnProjectChannel(transport, orderEvent('evt-po-2-resume', 'po-2', 'inProgress'));
    await waitFor(() =>
      expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent(
        'inProgress',
      ),
    );
    expect(screen.getByTestId('project-site-status-site-b')).toHaveTextContent('inProgress');
    expect(screen.getByTestId('project-status-view')).toBe(root);
  });
});
