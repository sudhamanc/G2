/**
 * Task 3.5 — Portal project status view (`/projects/$projectId/status`) and the
 * project-detail link (design › UI › Project Portal status view / Queries /
 * States / Error model / Test design hooks; threat-model I1, I4, D1).
 *
 * Verifies:
 * - `pm-1` on `proj-1` sees the header (name, customer, state badge, back
 *   link), `site-a` rolled-up status with "OTT Security" completed and "DIA"
 *   inProgress (label, `data-tone`, icon) and `site-b` "OTT Security" pending;
 * - `ms-2` due `2027-03-31`, pending state, in-jeopardy badge/icon and its
 *   reason naming `oi-9`; `ms-1` achieved with its achieved date and completed
 *   services;
 * - the reads allowlist is only `customerProject`/`projectSite`/`milestone`
 *   (no orchestration path, no orchestration resource) with `limit: 100`;
 * - `proj-2` with no sites shows `project-sites-empty` and fabricates nothing;
 * - a site 503 `corr-7` shows `error-correlation-id` `corr-7` inside its own
 *   `DataTable` and Retry re-reads the projection while the rest stays;
 * - an unassigned `proj-9` 403 renders `access-refused` with reason and
 *   correlation id, no data and zero site/milestone calls; any 403 wins;
 * - an unknown project 404 renders `project-not-found` naming the project with
 *   zero downstream reads and no generic error state;
 * - a project 503 renders `error-state` with its correlation id and Retry
 *   refetches the failed queries;
 * - unknown statuses render their raw label with the `pending` tone, a missing
 *   achieved date renders `—`, and due dates render as the UTC calendar date;
 * - footer notes appear only when `X-Total-Count` exceeds the returned rows;
 * - the view subscribes `/projects/{projectId}` while open;
 * - project detail shows `project-status-link` next to the documents link;
 * - all server text is a React text node (no `dangerouslySetInnerHTML`);
 * - axe (WCAG 2.2 AA tags) is clean on the view.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import axe from 'axe-core';
import { describe, expect, it } from 'vitest';
import type { components } from '@galaxy/api-clients/generated/project-management';
import {
  fakePmClient,
  fakeTransport,
  milestoneFixture,
  projectFixture,
  renderRoute,
  siteFixture,
  type FakeClient,
} from '@/test/helpers';
import { ROLES } from '@/lib/roles';

type CustomerProject = components['schemas']['CustomerProject'];
type Milestone = components['schemas']['Milestone'];
type ProjectSite = components['schemas']['ProjectSite'];

const PM = { sub: 'pm-1', groups: [ROLES.customerProjectManager] };
const PROJECT_PATH = '/tmf-api/projectManagement/v5/customerProject/{id}';
const SITES_PATH = '/tmf-api/projectManagement/v5/projectSite';
const MILESTONE_PATH = '/tmf-api/projectManagement/v5/milestone';

const PROJ1: CustomerProject = projectFixture({
  id: 'proj-1',
  name: 'Acme rollout',
  customerExternalId: 'ext-cust-9',
  state: 'active',
});
const SITE_A: ProjectSite = siteFixture({ id: 'site-a' });
const SITE_B: ProjectSite = siteFixture({ id: 'site-b' });
const MS1: Milestone = milestoneFixture({ id: 'ms-1' });
const MS2: Milestone = milestoneFixture({ id: 'ms-2' });

/** A generated-client GET response shape with a raw `X-Total-Count` header. */
function responseWithTotal<T>(data: T[], total: number | null) {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  if (total !== null) headers.set('X-Total-Count', String(total));
  return { data, response: new Response(null, { status: 200, headers }) };
}

/** A TMF-shaped error result; the fake client throws it as an `ApiError`. */
function tmfError(status: number, reason: string, correlationId: string) {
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

type HandlerResult = { data?: unknown; error?: unknown; response?: Response };
type Handler = (query?: Record<string, unknown>) => HandlerResult | Promise<HandlerResult>;

/** A project-management client fake with per-projection handlers (defaults: proj-1 seeds). */
function makeClient(
  opts: { project?: Handler; sites?: Handler; milestones?: Handler } = {},
): FakeClient {
  return fakePmClient({
    GET: async (path, query): Promise<{ data?: unknown; error?: unknown }> => {
      if (path === PROJECT_PATH) return opts.project ? await opts.project(query) : { data: PROJ1 };
      if (path === SITES_PATH) {
        return opts.sites ? await opts.sites(query) : responseWithTotal([SITE_A, SITE_B], 2);
      }
      if (path === MILESTONE_PATH) {
        return opts.milestones ? await opts.milestones(query) : responseWithTotal([MS2, MS1], 2);
      }
      return { data: [] };
    },
  });
}

async function renderStatus(
  projectId: string,
  opts: { pm: FakeClient; transport?: ReturnType<typeof fakeTransport>; settle?: boolean },
) {
  return renderRoute(`/projects/${projectId}/status`, {
    user: PM,
    pm: opts.pm,
    transport: opts.transport,
    settle: opts.settle,
  });
}

/* -------------------------------------------------------------------------- */
/* Sites and services                                                         */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_view__sites_and_services', () => {
  it('shows site-a rolled-up status with OTT Security completed and DIA inProgress, and site-b pending, with labels, tones and icons', async () => {
    const pm = makeClient();
    await renderStatus('proj-1', { pm });

    expect(await screen.findByTestId('project-status-view')).toBeInTheDocument();
    expect(await screen.findByTestId('project-site-row-site-a')).toBeInTheDocument();

    // Header: project name, customer, state badge (label + icon) and back link.
    expect(screen.getByTestId('project-status-name')).toHaveTextContent('Acme rollout');
    expect(screen.getByTestId('project-status-customer')).toHaveTextContent('ext-cust-9');
    const projectState = screen.getByTestId('project-status-state');
    expect(projectState).toHaveTextContent('active');
    expect(projectState).toHaveAttribute('data-tone', 'success');
    expect(projectState.querySelector('svg')).not.toBeNull();
    expect(screen.getByTestId('project-status-back')).toHaveAttribute('href', '/projects/proj-1');

    // Sites section with both seeded sites.
    expect(screen.getByTestId('project-sites-section')).toBeInTheDocument();
    expect(screen.getByTestId('project-site-row-site-b')).toBeInTheDocument();

    const siteAName = screen.getByTestId('project-site-name-site-a');
    expect(siteAName).toHaveTextContent('Site A');
    expect(siteAName).toHaveTextContent('SITE-A');

    const siteAStatus = screen.getByTestId('project-site-status-site-a');
    expect(siteAStatus).toHaveTextContent('inProgress');
    expect(siteAStatus).toHaveAttribute('data-tone', 'info');
    expect(siteAStatus.querySelector('svg')).not.toBeNull();

    // site-a services: OTT Security completed, DIA inProgress, each with order reference.
    const servicesA = screen.getByTestId('project-site-services-site-a');
    expect(within(servicesA).getByTestId('project-site-service-site-a-oi-1')).toBeInTheDocument();
    expect(within(servicesA).getByTestId('project-site-service-site-a-oi-2')).toBeInTheDocument();

    expect(screen.getByTestId('project-site-service-name-site-a-oi-1')).toHaveTextContent('OTT Security');
    const ottA = screen.getByTestId('project-site-service-status-site-a-oi-1');
    expect(ottA).toHaveTextContent('completed');
    expect(ottA).toHaveAttribute('data-tone', 'success');
    expect(ottA.querySelector('svg')).not.toBeNull();
    expect(screen.getByTestId('project-site-service-order-site-a-oi-1')).toHaveTextContent('po-1');

    expect(screen.getByTestId('project-site-service-name-site-a-oi-2')).toHaveTextContent('DIA');
    const diaA = screen.getByTestId('project-site-service-status-site-a-oi-2');
    expect(diaA).toHaveTextContent('inProgress');
    expect(diaA).toHaveAttribute('data-tone', 'info');
    expect(diaA.querySelector('svg')).not.toBeNull();
    expect(screen.getByTestId('project-site-service-order-site-a-oi-2')).toHaveTextContent('po-1');

    // site-b: rolled-up pending and OTT Security pending.
    const siteBStatus = screen.getByTestId('project-site-status-site-b');
    expect(siteBStatus).toHaveTextContent('pending');
    expect(siteBStatus).toHaveAttribute('data-tone', 'pending');
    expect(siteBStatus.querySelector('svg')).not.toBeNull();

    expect(screen.getByTestId('project-site-service-name-site-b-oi-9')).toHaveTextContent('OTT Security');
    const ottB = screen.getByTestId('project-site-service-status-site-b-oi-9');
    expect(ottB).toHaveTextContent('pending');
    expect(ottB).toHaveAttribute('data-tone', 'pending');
    expect(ottB.querySelector('svg')).not.toBeNull();
    expect(screen.getByTestId('project-site-service-order-site-b-oi-9')).toHaveTextContent('po-2');

    // Last updated is rendered from the projection (formatted timestamp, not `—`).
    const updated = screen.getByTestId('project-site-updated-site-a');
    expect(updated.textContent?.trim()).not.toBe('');
    expect(updated).not.toHaveTextContent('—');
  });

  it('subscribes /projects/proj-1 while open', async () => {
    const transport = fakeTransport();
    await renderStatus('proj-1', { pm: makeClient(), transport });
    await screen.findByTestId('project-site-row-site-a');
    await waitFor(() =>
      expect(transport.state.subscriptions.some((s) => s.paths.includes('/projects/proj-1'))).toBe(true),
    );
  });
});

/* -------------------------------------------------------------------------- */
/* Milestones                                                                 */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_view__milestone_due_state_jeopardy_reason', () => {
  it('shows ms-2 due 2027-03-31 with pending state, an in-jeopardy badge/icon and its reason naming oi-9', async () => {
    await renderStatus('proj-1', { pm: makeClient() });

    expect(await screen.findByTestId('project-milestone-row-ms-2')).toBeInTheDocument();
    expect(screen.getByTestId('project-milestones-section')).toBeInTheDocument();

    expect(screen.getByTestId('project-milestone-name-ms-2')).toHaveTextContent('Order po-2');
    expect(screen.getByTestId('project-milestone-due-ms-2')).toHaveTextContent('2027-03-31');

    const state = screen.getByTestId('project-milestone-state-ms-2');
    expect(state).toHaveTextContent('pending');
    expect(state).toHaveAttribute('data-tone', 'pending');
    expect(state.querySelector('svg')).not.toBeNull();

    const jeopardy = screen.getByTestId('project-milestone-jeopardy-ms-2');
    expect(jeopardy).toHaveTextContent('In jeopardy');
    expect(jeopardy).toHaveAttribute('data-tone', 'jeopardy');
    expect(jeopardy.querySelector('svg')).not.toBeNull();

    const reason = screen.getByTestId('project-milestone-jeopardy-reason-ms-2');
    expect(reason).toHaveTextContent('Order item oi-9 is in jeopardy');
    expect(reason).toHaveTextContent('oi-9');

    // ms-2 has no achieved date: renders an em dash (nothing fabricated).
    expect(screen.getByTestId('project-milestone-achieved-ms-2')).toHaveTextContent('—');
  });
});

describe('portal__project_status_view__achieved_milestone_completed_services', () => {
  it('shows every service completed and ms-1 achieved with its achieved date', async () => {
    const completedSites = [
      siteFixture({
        id: 'site-a',
        siteName: 'Site A',
        siteCode: 'SITE-A',
        rolledUpStatus: 'completed',
        services: [
          { orderItemId: 'oi-1', orderId: 'po-1', name: 'OTT Security', fulfillmentStatus: 'completed' },
          { orderItemId: 'oi-2', orderId: 'po-1', name: 'DIA', fulfillmentStatus: 'completed' },
        ],
      }),
      siteFixture({
        id: 'site-b',
        siteName: 'Site B',
        siteCode: 'SITE-B',
        rolledUpStatus: 'completed',
        services: [
          { orderItemId: 'oi-9', orderId: 'po-2', name: 'OTT Security', fulfillmentStatus: 'completed' },
        ],
      }),
    ];
    const pm = makeClient({ sites: () => responseWithTotal(completedSites, 2) });
    await renderStatus('proj-1', { pm });

    expect(await screen.findByTestId('project-site-row-site-a')).toBeInTheDocument();
    expect(await screen.findByTestId('project-milestone-row-ms-1')).toBeInTheDocument();

    const siteAStatus = screen.getByTestId('project-site-status-site-a');
    expect(siteAStatus).toHaveTextContent('completed');
    expect(siteAStatus).toHaveAttribute('data-tone', 'success');

    for (const serviceTestId of [
      'project-site-service-status-site-a-oi-1',
      'project-site-service-status-site-a-oi-2',
      'project-site-service-status-site-b-oi-9',
    ]) {
      const badge = screen.getByTestId(serviceTestId);
      expect(badge).toHaveTextContent('completed');
      expect(badge).toHaveAttribute('data-tone', 'success');
      expect(badge.querySelector('svg')).not.toBeNull();
    }

    const ms1State = screen.getByTestId('project-milestone-state-ms-1');
    expect(ms1State).toHaveTextContent('achieved');
    expect(ms1State).toHaveAttribute('data-tone', 'success');
    expect(ms1State.querySelector('svg')).not.toBeNull();

    // Achieved date is rendered as a formatted timestamp, not an em dash.
    const achieved = screen.getByTestId('project-milestone-achieved-ms-1');
    expect(achieved).not.toHaveTextContent('—');
    expect(achieved).toHaveTextContent('2027');

    // ms-1 is not in jeopardy: renders an em dash instead of a badge.
    expect(screen.getByTestId('project-milestone-jeopardy-ms-1')).toHaveTextContent('—');
  });
});

/* -------------------------------------------------------------------------- */
/* Reads allowlist                                                            */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_view__reads_projections_only', () => {
  it('requests only customerProject, projectSite and milestone with limit 100 and shows projection states verbatim', async () => {
    const pm = makeClient();
    await renderStatus('proj-1', { pm });
    await screen.findByTestId('project-site-row-site-a');
    await screen.findByTestId('project-milestone-row-ms-2');

    expect(pm.calls.every((call) => call.method === 'GET')).toBe(true);
    expect(pm.calls.filter((call) => call.path === PROJECT_PATH)).toHaveLength(1);
    expect(pm.calls.filter((call) => call.path === SITES_PATH)).toHaveLength(1);
    expect(pm.calls.filter((call) => call.path === MILESTONE_PATH)).toHaveLength(1);
    expect(pm.calls).toHaveLength(3);

    // No orchestration, execution-history or other resource is requested.
    expect(
      pm.calls.some((call) =>
        /orchestration|processFlow|orderStatus|falloutTask|\/job|execution/i.test(call.path),
      ),
    ).toBe(false);

    expect(pm.calls.find((call) => call.path === PROJECT_PATH)?.query).toBeUndefined();
    expect(pm.calls.find((call) => call.path === SITES_PATH)?.query).toEqual({
      customerProjectId: 'proj-1',
      limit: 100,
    });
    expect(pm.calls.find((call) => call.path === MILESTONE_PATH)?.query).toEqual({
      customerProjectId: 'proj-1',
      limit: 100,
    });

    // Displayed states equal the projection responses verbatim.
    expect(screen.getByTestId('project-site-status-site-a')).toHaveTextContent('inProgress');
    expect(screen.getByTestId('project-site-status-site-b')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-site-service-status-site-a-oi-1')).toHaveTextContent('completed');
    expect(screen.getByTestId('project-site-service-status-site-a-oi-2')).toHaveTextContent('inProgress');
    expect(screen.getByTestId('project-site-service-status-site-b-oi-9')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-milestone-state-ms-2')).toHaveTextContent('pending');
    expect(screen.getByTestId('project-milestone-state-ms-1')).toHaveTextContent('achieved');
  });
});

/* -------------------------------------------------------------------------- */
/* Empty, error, refused and not-found states                                  */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_states__no_sites_empty', () => {
  it('shows project-sites-empty for proj-2 and fabricates no services or statuses', async () => {
    const pm = makeClient({
      project: () => ({ data: projectFixture({ id: 'proj-2', name: 'Empty rollout' }) }),
      sites: () => responseWithTotal([], 0),
      milestones: () => responseWithTotal([], 0),
    });
    await renderStatus('proj-2', { pm });

    const empty = await screen.findByTestId('project-sites-empty');
    expect(empty).toHaveTextContent('No sites are registered for this project');
    expect(empty).toHaveTextContent('Sites appear once orders for this project are accepted.');

    expect(screen.queryAllByTestId(/^project-site-row-/)).toHaveLength(0);
    expect(screen.queryAllByTestId(/^project-site-service-/)).toHaveLength(0);
    expect(screen.queryAllByTestId(/^project-site-status-/)).toHaveLength(0);
    expect(screen.queryAllByTestId(/^project-site-service-status-/)).toHaveLength(0);

    expect(screen.getByTestId('project-milestones-empty')).toHaveTextContent(
      'No milestones for this project',
    );
    expect(screen.queryAllByTestId(/^project-milestone-row-/)).toHaveLength(0);
    expect(screen.queryAllByTestId(/^project-milestone-state-/)).toHaveLength(0);

    // The header still comes from the project projection.
    expect(screen.getByTestId('project-status-name')).toHaveTextContent('Empty rollout');
  });
});

describe('portal__project_status_states__sites_503_error_retry', () => {
  it('shows error-correlation-id corr-7 inside the sites table and Retry re-reads the site projection while the rest stays', async () => {
    let siteCalls = 0;
    const pm = makeClient({
      sites: () => {
        siteCalls += 1;
        return siteCalls === 1
          ? tmfError(503, 'ServiceUnavailable', 'corr-7')
          : responseWithTotal([SITE_A, SITE_B], 2);
      },
    });
    await renderStatus('proj-1', { pm });

    expect(await screen.findByTestId('project-sites-section')).toBeInTheDocument();
    // The rest of the view stays: header and milestones render.
    expect(await screen.findByTestId('project-milestone-row-ms-2')).toBeInTheDocument();
    expect(screen.getByTestId('project-status-name')).toHaveTextContent('Acme rollout');
    expect(screen.getByTestId('project-milestones-section')).toBeInTheDocument();

    expect(await screen.findByTestId('error-correlation-id')).toHaveTextContent('corr-7');
    expect(screen.getByTestId('error-state')).toBeInTheDocument();
    expect(screen.queryByTestId('project-site-row-site-a')).not.toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByTestId('error-retry'));

    expect(await screen.findByTestId('project-site-row-site-a')).toBeInTheDocument();
    expect(screen.getByTestId('project-site-status-site-a')).toHaveTextContent('inProgress');
    await waitFor(() => expect(siteCalls).toBe(2));

    const siteGets = pm.calls.filter((call) => call.path === SITES_PATH);
    expect(siteGets).toHaveLength(2);
    expect(siteGets[1]?.query).toEqual({ customerProjectId: 'proj-1', limit: 100 });
  });
});

describe('portal__project_status_states__unassigned_customer_refused', () => {
  it('renders access-refused with reason and correlation id, no data and zero site/milestone calls when proj-9 is 403', async () => {
    const pm = makeClient({
      project: () => tmfError(403, 'Forbidden', 'corr-3'),
      // These handlers must not be reached on an unassigned project.
      sites: () => responseWithTotal([SITE_A], 1),
      milestones: () => responseWithTotal([MS2], 1),
    });
    await renderStatus('proj-9', { pm });

    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-3');

    // No project, site, service or milestone data is displayed.
    expect(screen.queryByTestId('project-status-name')).not.toBeInTheDocument();
    expect(screen.queryByTestId('project-status-customer')).not.toBeInTheDocument();
    expect(screen.queryByTestId('project-status-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('project-sites-section')).not.toBeInTheDocument();
    expect(screen.queryByTestId('project-milestones-section')).not.toBeInTheDocument();
    expect(screen.queryAllByTestId(/^project-site-/)).toHaveLength(0);
    expect(screen.queryAllByTestId(/^project-milestone-/)).toHaveLength(0);

    // Zero site/milestone calls: the project read is the only request.
    expect(pm.calls.map((call) => call.path)).toEqual([PROJECT_PATH]);
  });

  it('renders access-refused for the view when a site read is 403 (any query 403 wins) with no header or tables', async () => {
    const pm = makeClient({
      sites: () => tmfError(403, 'Forbidden', 'corr-11'),
    });
    await renderStatus('proj-1', { pm });

    expect(await screen.findByTestId('access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-11');

    expect(screen.queryByTestId('project-status-name')).not.toBeInTheDocument();
    expect(screen.queryByTestId('project-sites-section')).not.toBeInTheDocument();
    expect(screen.queryByTestId('project-milestones-section')).not.toBeInTheDocument();
    expect(screen.queryAllByTestId(/^project-site-/)).toHaveLength(0);
    expect(screen.queryAllByTestId(/^project-milestone-/)).toHaveLength(0);
  });
});

describe('portal__project_status_states__project_not_found', () => {
  it('renders project-not-found naming the project from the rethrown 404 ApiError with zero downstream reads', async () => {
    const pm = makeClient({
      project: () => tmfError(404, 'NotFound', 'corr-404'),
      sites: () => responseWithTotal([SITE_A], 1),
      milestones: () => responseWithTotal([MS2], 1),
    });
    await renderStatus('proj-unknown', { pm });

    expect(await screen.findByTestId('project-not-found')).toHaveTextContent(
      'Project proj-unknown was not found',
    );
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('access-refused')).not.toBeInTheDocument();
    expect(screen.queryByTestId('project-status-name')).not.toBeInTheDocument();
    expect(screen.queryByTestId('project-sites-section')).not.toBeInTheDocument();
    expect(screen.queryByTestId('project-milestones-section')).not.toBeInTheDocument();

    // project.isSuccess stays false on the 404 → no site/milestone reads.
    expect(pm.calls.map((call) => call.path)).toEqual([PROJECT_PATH]);
  });
});

describe('portal__project_status_states__project_error_retry', () => {
  it('renders error-state with the project failure correlation id and Retry refetches failed queries', async () => {
    let projectCalls = 0;
    const pm = makeClient({
      project: () => {
        projectCalls += 1;
        return projectCalls === 1 ? tmfError(503, 'ServiceUnavailable', 'corr-9') : { data: PROJ1 };
      },
    });
    await renderStatus('proj-1', { pm });

    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-9');
    expect(screen.queryByTestId('project-status-name')).not.toBeInTheDocument();
    expect(screen.queryByTestId('project-sites-section')).not.toBeInTheDocument();
    // No downstream reads while the project read has not succeeded.
    expect(pm.calls.filter((call) => call.path !== PROJECT_PATH)).toHaveLength(0);

    const user = userEvent.setup();
    await user.click(screen.getByTestId('error-retry'));

    expect(await screen.findByTestId('project-status-name')).toHaveTextContent('Acme rollout');
    expect(await screen.findByTestId('project-site-row-site-a')).toBeInTheDocument();
    expect(projectCalls).toBe(2);
    expect(pm.calls.filter((call) => call.path === SITES_PATH)).toHaveLength(1);
  });
});

describe('portal__project_status_states__milestones_error_retry', () => {
  it('renders the milestone error inside its own table with correlation id and Retry re-reads while sites stay', async () => {
    let milestoneCalls = 0;
    const pm = makeClient({
      milestones: () => {
        milestoneCalls += 1;
        return milestoneCalls === 1
          ? tmfError(503, 'ServiceUnavailable', 'corr-12')
          : responseWithTotal([MS2, MS1], 2);
      },
    });
    await renderStatus('proj-1', { pm });

    expect(await screen.findByTestId('project-site-row-site-a')).toBeInTheDocument();
    expect(screen.getByTestId('project-status-name')).toHaveTextContent('Acme rollout');
    expect(screen.getByTestId('project-milestones-section')).toBeInTheDocument();
    expect(await screen.findByTestId('error-correlation-id')).toHaveTextContent('corr-12');
    expect(screen.queryByTestId('project-milestone-row-ms-2')).not.toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByTestId('error-retry'));

    expect(await screen.findByTestId('project-milestone-row-ms-2')).toBeInTheDocument();
    await waitFor(() => expect(milestoneCalls).toBe(2));
  });
});

describe('portal__project_status_states__loading', () => {
  it('renders project-status-loading with role="status" and Skeletons while the project read is pending', async () => {
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const pm = makeClient({
      project: async () => {
        await gate;
        return { data: PROJ1 };
      },
    });
    await renderStatus('proj-1', { pm, settle: false });

    const loading = await screen.findByTestId('project-status-loading');
    expect(loading).toHaveAttribute('role', 'status');
    expect(loading.querySelectorAll('.animate-pulse').length).toBeGreaterThan(0);

    release();
    expect(await screen.findByTestId('project-status-name')).toHaveTextContent('Acme rollout');
  });
});

/* -------------------------------------------------------------------------- */
/* Unknown statuses, missing achieved date and UTC calendar due dates          */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_view__unknown_status_and_dates', () => {
  it('renders unknown statuses with their raw label and the pending tone, a missing achieved date as —, and UTC calendar due dates', async () => {
    const siteX = siteFixture({
      id: 'site-x',
      siteName: 'Site X',
      siteCode: 'SITE-X',
      rolledUpStatus: 'mysteryState',
      services: [
        {
          orderItemId: 'oi-x',
          orderId: 'po-x',
          name: 'Custom',
          fulfillmentStatus: 'unknownServiceState',
        },
      ],
    });
    const msX = milestoneFixture({
      id: 'ms-x',
      name: 'Custom milestone',
      dueDate: '2027-04-01T23:30:00Z',
      state: 'sometime' as unknown as Milestone['state'],
      jeopardy: false,
    });
    const pm = makeClient({
      sites: () => responseWithTotal([siteX], 1),
      milestones: () => responseWithTotal([msX], 1),
    });
    await renderStatus('proj-1', { pm });
    await screen.findByTestId('project-site-row-site-x');

    const siteStatus = screen.getByTestId('project-site-status-site-x');
    expect(siteStatus).toHaveTextContent('mysteryState');
    expect(siteStatus).toHaveAttribute('data-tone', 'pending');

    const serviceStatus = screen.getByTestId('project-site-service-status-site-x-oi-x');
    expect(serviceStatus).toHaveTextContent('unknownServiceState');
    expect(serviceStatus).toHaveAttribute('data-tone', 'pending');

    const milestoneState = screen.getByTestId('project-milestone-state-ms-x');
    expect(milestoneState).toHaveTextContent('sometime');
    expect(milestoneState).toHaveAttribute('data-tone', 'pending');

    // Due date is the UTC calendar date (23:30Z on 2027-04-01 is still 2027-04-01 UTC).
    expect(screen.getByTestId('project-milestone-due-ms-x')).toHaveTextContent('2027-04-01');
    // Missing achieved date renders an em dash.
    expect(screen.getByTestId('project-milestone-achieved-ms-x')).toHaveTextContent('—');
    // Not in jeopardy renders an em dash, not a badge.
    expect(screen.getByTestId('project-milestone-jeopardy-ms-x')).toHaveTextContent('—');
  });
});

/* -------------------------------------------------------------------------- */
/* Footer note when X-Total-Count exceeds the returned rows                   */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_view__paging_footer', () => {
  it('shows the total-count footer notes only when X-Total-Count exceeds the returned rows', async () => {
    const pm = makeClient({
      sites: () => responseWithTotal([SITE_A, SITE_B], 150),
      milestones: () => responseWithTotal([MS2, MS1], 120),
    });
    await renderStatus('proj-1', { pm });
    await screen.findByTestId('project-site-row-site-a');

    expect(screen.getByText('Showing the first 100 of 150 sites.')).toBeInTheDocument();
    expect(screen.getByText('Showing the first 100 of 120 milestones.')).toBeInTheDocument();
  });

  it('shows no footer note when the returned rows cover the total', async () => {
    await renderStatus('proj-1', { pm: makeClient() });
    await screen.findByTestId('project-site-row-site-a');
    expect(screen.queryByText(/Showing the first 100/)).not.toBeInTheDocument();
  });
});

/* -------------------------------------------------------------------------- */
/* Project detail link                                                        */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_view__project_detail_link', () => {
  it('project detail renders project-status-link next to the documents link', async () => {
    const pm = fakePmClient({
      GET: async (path) => {
        if (path === PROJECT_PATH) return { data: PROJ1 };
        return { data: [] };
      },
    });
    await renderRoute('/projects/proj-1', { user: PM, pm });

    const statusLink = await screen.findByTestId('project-status-link');
    expect(statusLink).toHaveTextContent('Project status →');
    expect(statusLink).toHaveAttribute('href', '/projects/proj-1/status');

    const documentsLink = screen.getByTestId('project-documents-link');
    expect(documentsLink).toHaveAttribute('href', '/projects/proj-1/documents');
    // "Next to the documents link": both links share the same header row.
    expect(documentsLink.parentElement).toBe(statusLink.parentElement);
  });
});

/* -------------------------------------------------------------------------- */
/* No dangerouslySetInnerHTML                                                 */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_view__no_dangerous_html', () => {
  it('renders all server text as React text nodes (no dangerouslySetInnerHTML in ProjectStatusView)', () => {
    const source = readFileSync(path.resolve(import.meta.dirname, '../routes/ProjectStatusView.tsx'), 'utf8');
    expect(source).not.toContain('dangerouslySetInnerHTML');
  });
});

/* -------------------------------------------------------------------------- */
/* Accessibility (axe, WCAG 2.2 AA)                                           */
/* -------------------------------------------------------------------------- */

describe('portal__project_status_view__accessibility', () => {
  it('is axe-clean with the sites and milestones rendered', async () => {
    await renderStatus('proj-1', { pm: makeClient() });
    await screen.findByTestId('project-site-row-site-a');
    await screen.findByTestId('project-milestone-row-ms-2');

    const results = await axe.run(document.body, {
      runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
    });
    expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
  });
});
