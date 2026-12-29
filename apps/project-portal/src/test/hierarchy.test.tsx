/**
 * Task 6.2 — Project Portal hierarchy views on `/projects/$projectId`.
 *
 * Covers: rollout groups (name, own PM or "Governed by project PM", member
 * sites) with `hierarchy-group-{id}`; releases (state, sites); the site table
 * with `site-release-state-{id}` and `site-change-path-{id}` badges, per-site
 * services + roll-up from released execution orders only; the umbrella roll-up
 * display (umbrella state + child orders); loading (skeleton), empty ("No
 * rollout groups yet") and error (TMF Error banner) states; live updates via
 * the cache-invalidation map (five new PM events + the umbrella roll-up
 * event); CPQ-supplied strings render escaped; keyboard navigation and the
 * axe accessibility check; no token in `localStorage`.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient } from '@tanstack/react-query';
import axe from 'axe-core';
import { renderRoute, fakePmClient, projectFixture } from '@/test/helpers';
import { ROLES } from '@/lib/roles';
import { EVENT_TYPES, applyEventToCache, queryKeysForEvent } from '@/lib/events/invalidation';
import type { components } from '@galaxy/api-clients/generated/project-management';
import type { components as ProductOrderingComponents } from '@galaxy/api-clients/generated/product-ordering';

type RolloutGroup = components['schemas']['RolloutGroup'];
type Release = components['schemas']['Release'];
type ProjectSite = components['schemas']['ProjectSite'];
type Milestone = components['schemas']['Milestone'];
type ProductOrder = ProductOrderingComponents['schemas']['ProductOrder'];

const SRC = path.resolve(import.meta.dirname, '..');

beforeEach(() => {
  // jsdom's localStorage can be shadowed by the Node runtime's experimental
  // global in some environments; clear whatever is available.
  (window.localStorage as Storage | undefined)?.clear?.();
  window.sessionStorage.clear();
});

/** No token/session material persisted to browser storage. */
function expectNoPersistedStorage() {
  const local = window.localStorage as Storage | undefined;
  if (local) expect(local.length).toBe(0);
  expect(window.sessionStorage.length).toBe(0);
}

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

const PM = { sub: 'pm-1', groups: [ROLES.customerProjectManager] };

// ------------------------------------------------------------- fixtures

function rolloutGroupFixture(overrides: Partial<RolloutGroup> & { id: string }): RolloutGroup {
  return {
    href: `/tmf-api/projectManagement/v5/rolloutGroup/${overrides.id}`,
    '@type': 'RolloutGroup',
    customerProjectId: 'proj-1',
    name: `Group ${overrides.id}`,
    ownProjectManagerUserId: null,
    memberSites: [],
    ...overrides,
  };
}

function releaseFixture(overrides: Partial<Release> & { id: string }): Release {
  return {
    href: `/tmf-api/projectManagement/v5/release/${overrides.id}`,
    '@type': 'Release',
    rolloutGroupId: 'rg-1',
    customerProjectId: 'proj-1',
    state: 'pending',
    sites: [],
    ...overrides,
  };
}

function siteFixture(overrides: Partial<ProjectSite> & { id: string }): ProjectSite {
  return {
    href: `/tmf-api/projectManagement/v5/projectSite/${overrides.id}`,
    '@type': 'ProjectSite',
    customerProjectId: 'proj-1',
    siteCode: overrides.id,
    siteName: `Site ${overrides.id}`,
    rolledUpStatus: 'inProgress',
    releaseState: 'unreleased',
    changePath: 'inPlace',
    services: [],
    ...overrides,
  };
}

function milestoneFixture(overrides: Partial<Milestone> & { id: string; orderId: string }): Milestone {
  return {
    href: `/tmf-api/projectManagement/v5/milestone/${overrides.id}`,
    '@type': 'Milestone',
    customerProjectId: 'proj-1',
    dueDate: '2027-01-31T00:00:00Z',
    state: 'pending',
    jeopardy: false,
    ...overrides,
  };
}

function productOrderFixture(overrides: Partial<ProductOrder> & { id: string; state: ProductOrder['state'] }): ProductOrder {
  return {
    href: `/tmf-api/productOrderingManagement/v5/productOrder/${overrides.id}`,
    '@type': 'ProductOrder',
    ...overrides,
  } as ProductOrder;
}

function childOrderFixture(id: string, overrides: Partial<ProductOrder> = {}): ProductOrder {
  return productOrderFixture({
    id,
    state: 'inProgress',
    orderClassification: 'child',
    parentOrderReference: { id: 'u-1', '@type': 'ProductOrderRef' },
    projectReference: { id: 'proj-1', '@type': 'CustomerProjectRef' },
    ...overrides,
  });
}

/** A global fetch stub serving product-ordering `GET /productOrder/{id}` reads. */
function stubOrderingFetch(ordersById: Record<string, ProductOrder>) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    void init;
    const url = new URL(input instanceof Request ? input.url : String(input));
    const match = url.pathname.match(/\/productOrder\/([^/]+)$/);
    if (match) {
      const order = ordersById[decodeURIComponent(match[1])];
      if (order) {
        return new Response(JSON.stringify(order), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ code: '404', reason: 'NotFound', message: 'order not found' }), {
        status: 404,
        headers: { 'Content-Type': 'application/json', 'X-Correlation-Id': 'corr-404' },
      });
    }
    return new Response(JSON.stringify({ code: '404', reason: 'NotFound', message: 'not found' }), {
      status: 404,
      headers: { 'Content-Type': 'application/json' },
    });
  });
}

interface HierarchyData {
  groups?: RolloutGroup[];
  releases?: Release[];
  sites?: ProjectSite[];
  milestones?: Milestone[];
}

function hierarchyClient(data: HierarchyData = {}) {
  return fakePmClient({
    GET: async (path, query) => {
      if (path.includes('/customerProject/')) {
        return { data: projectFixture({ id: 'proj-1', name: 'Acme rollout', ownerUserId: 'pm-1' }) };
      }
      if (path.includes('/rolloutGroup')) return { data: data.groups ?? [] };
      if (path.includes('/release')) return { data: data.releases ?? [] };
      if (path.includes('/projectSite')) return { data: data.sites ?? [] };
      if (path.includes('/milestone')) return { data: data.milestones ?? [] };
      if (path.includes('projectChecklist')) return { data: [] };
      if (path.includes('projectTask')) return { data: [] };
      void query;
      return { data: [] };
    },
  });
}

// --------------------------------------------------------------- tests

describe('project hierarchy — rollout groups and releases (task 6.2)', () => {
  it('renders rollout groups with name, own PM or "Governed by project PM", and member sites', async () => {
    const pm = hierarchyClient({
      groups: [
        rolloutGroupFixture({
          id: 'rg-1',
          name: 'North sites',
          ownProjectManagerUserId: 'pm-2',
          memberSites: [{ id: 'site-a', siteCode: 'site-a', siteName: 'Site A', releaseState: 'unreleased' }],
        }),
        rolloutGroupFixture({ id: 'rg-2', name: 'South sites', ownProjectManagerUserId: null }),
      ],
    });
    await renderRoute('/projects/proj-1', { user: PM, pm });

    expect(await screen.findByTestId('hierarchy-group-rg-1')).toBeInTheDocument();
    expect(screen.getByTestId('hierarchy-group-rg-1')).toHaveTextContent('North sites');
    expect(screen.getByTestId('hierarchy-group-manager-rg-1')).toHaveTextContent('Own PM: pm-2');
    expect(screen.getByTestId('hierarchy-group-site-site-a')).toHaveTextContent('Site A');
    expect(screen.getByTestId('hierarchy-group-rg-2')).toHaveTextContent('South sites');
    expect(screen.getByTestId('hierarchy-group-manager-rg-2')).toHaveTextContent('Governed by project PM');
  });

  it('renders releases with state and member sites', async () => {
    const pm = hierarchyClient({
      releases: [
        releaseFixture({
          id: 'rel-1',
          rolloutGroupId: 'rg-1',
          state: 'released',
          sites: [{ id: 'site-a', siteCode: 'site-a', siteName: 'Site A', releaseState: 'released' }],
        }),
        releaseFixture({ id: 'rel-2', rolloutGroupId: 'rg-1', state: 'pending', sites: [] }),
      ],
    });
    await renderRoute('/projects/proj-1', { user: PM, pm });

    expect(await screen.findByTestId('hierarchy-release-rel-1')).toBeInTheDocument();
    expect(screen.getByTestId('hierarchy-release-state-rel-1')).toHaveTextContent('released');
    expect(screen.getByTestId('hierarchy-release-rel-1')).toHaveTextContent('Site A');
    expect(screen.getByTestId('hierarchy-release-rel-2')).toBeInTheDocument();
    expect(screen.getByTestId('hierarchy-release-state-rel-2')).toHaveTextContent('pending');
  });
});

describe('project hierarchy — site release state and change path (task 6.2)', () => {
  it('renders the site table with releaseState, changePath, per-site services and roll-up', async () => {
    const pm = hierarchyClient({
      sites: [
        siteFixture({
          id: 'site-a',
          siteCode: 'site-a',
          siteName: 'Site A',
          releaseState: 'unreleased',
          changePath: 'inPlace',
          rolledUpStatus: 'pending',
          services: [],
        }),
        siteFixture({
          id: 'site-b',
          siteCode: 'site-b',
          siteName: 'Site B',
          releaseState: 'released',
          changePath: 'inFlightChange',
          rolledUpStatus: 'inProgress',
          services: [{ orderItemId: 'oi-1', orderId: 'po-c1', name: 'Managed firewall', fulfillmentStatus: 'inProgress' }],
        }),
        siteFixture({
          id: 'site-c',
          siteCode: 'site-c',
          siteName: 'Site C',
          releaseState: 'released',
          changePath: 'changeOrder',
          rolledUpStatus: 'completed',
          services: [{ orderItemId: 'oi-2', orderId: 'po-c2', name: 'DIA 1 Gbps', fulfillmentStatus: 'completed' }],
        }),
      ],
    });
    await renderRoute('/projects/proj-1', { user: PM, pm });

    // releaseState Badge: unreleased / released (label + tone + icon).
    expect(await screen.findByTestId('site-release-state-site-a')).toHaveTextContent('unreleased');
    expect(screen.getByTestId('site-release-state-site-a')).toHaveAttribute('data-tone', 'pending');
    expect(screen.getByTestId('site-release-state-site-b')).toHaveTextContent('released');
    expect(screen.getByTestId('site-release-state-site-b')).toHaveAttribute('data-tone', 'success');
    expect(screen.getByTestId('site-release-state-site-b').querySelector('svg')).toBeInTheDocument();

    // changePath Badge: inPlace / inFlightChange / changeOrder.
    expect(screen.getByTestId('site-change-path-site-a')).toHaveTextContent('inPlace');
    expect(screen.getByTestId('site-change-path-site-b')).toHaveTextContent('inFlightChange');
    expect(screen.getByTestId('site-change-path-site-c')).toHaveTextContent('changeOrder');

    // Per-site services and rolled-up status (released execution orders only).
    expect(screen.getByTestId('site-row-site-b')).toHaveTextContent('Managed firewall');
    expect(screen.getByTestId('site-service-status-oi-1')).toHaveTextContent('inProgress');
    expect(screen.getByTestId('site-rollup-site-b')).toHaveTextContent('inProgress');
    expect(screen.getByTestId('site-row-site-c')).toHaveTextContent('DIA 1 Gbps');
    expect(screen.getByTestId('site-rollup-site-c')).toHaveTextContent('completed');
    expect(screen.getByTestId('site-rollup-site-c')).toHaveAttribute('data-tone', 'success');

    // The panel states the released-execution-orders-only rule and the table
    // renders exactly the services the API returned (umbrella items excluded).
    expect(screen.getByTestId('sites-panel')).toHaveTextContent(/released execution orders only/i);
    expect(screen.getByTestId('sites-panel')).not.toHaveTextContent('po-u');

    // The scoped query carried the project filter.
    expect(pm.calls.some((call) => call.path.includes('/projectSite') && call.query?.customerProjectId === 'proj-1')).toBe(true);
  });
});

describe('project hierarchy — loading, empty and error states (task 6.2)', () => {
  it('shows "No rollout groups yet" (and the releases/sites empty states) when the project has none', async () => {
    const pm = hierarchyClient({ groups: [], releases: [], sites: [] });
    await renderRoute('/projects/proj-1', { user: PM, pm });

    expect(await screen.findByTestId('hierarchy-groups-empty')).toHaveTextContent('No rollout groups yet');
    expect(await screen.findByTestId('hierarchy-releases-empty')).toBeInTheDocument();
    expect(await screen.findByTestId('sites-empty')).toBeInTheDocument();
  });

  it('shows skeletons while the hierarchy queries are pending', async () => {
    const pm = fakePmClient({
      GET: async (path) => {
        if (path.includes('/customerProject/')) {
          return { data: projectFixture({ id: 'proj-1', name: 'Acme rollout', ownerUserId: 'pm-1' }) };
        }
        if (path.includes('/rolloutGroup') || path.includes('/release') || path.includes('/projectSite')) {
          return new Promise(() => undefined);
        }
        return { data: [] };
      },
    });
    await renderRoute('/projects/proj-1', { user: PM, pm, settle: false });

    const groupsLoading = await screen.findByTestId('hierarchy-groups-loading');
    expect(groupsLoading).toHaveAttribute('role', 'status');
    expect(groupsLoading).toHaveAttribute('aria-label', 'Loading rollout groups');
    // The releases and sites tables render their own loading skeletons.
    expect(screen.getAllByTestId('table-loading').length).toBeGreaterThanOrEqual(2);
  });

  it('renders a TMF Error banner with a correlation id and retries each hierarchy read', async () => {
    let groupAttempts = 0;
    let siteAttempts = 0;
    const pm = fakePmClient({
      GET: async (path) => {
        if (path.includes('/customerProject/')) {
          return { data: projectFixture({ id: 'proj-1', name: 'Acme rollout', ownerUserId: 'pm-1' }) };
        }
        if (path.includes('/rolloutGroup')) {
          groupAttempts += 1;
          if (groupAttempts === 1) {
            return {
              error: {
                status: 503,
                code: '503',
                reason: 'ServiceUnavailable',
                message: 'Rollout groups unavailable',
                correlationId: 'corr-hier-1',
              },
            };
          }
          return { data: [rolloutGroupFixture({ id: 'rg-1', name: 'North sites' })] };
        }
        if (path.includes('/projectSite')) {
          siteAttempts += 1;
          if (siteAttempts === 1) {
            return {
              error: {
                status: 503,
                code: '503',
                reason: 'ServiceUnavailable',
                message: 'Sites unavailable',
                correlationId: 'corr-sites-1',
              },
            };
          }
          return { data: [siteFixture({ id: 'site-a', siteName: 'Site A' })] };
        }
        if (path.includes('/release')) return { data: [] };
        return { data: [] };
      },
    });
    await renderRoute('/projects/proj-1', { user: PM, pm });

    // Rollout groups: TMF Error banner (message verbatim + correlation id).
    const groupError = await screen.findByTestId('hierarchy-groups-error');
    expect(groupError).toHaveAttribute('role', 'alert');
    expect(groupError).toHaveTextContent('Rollout groups unavailable');
    expect(within(groupError).getByTestId('error-correlation-id')).toHaveTextContent('corr-hier-1');

    // Sites: the table's error banner carries the TMF message + correlation id.
    const sitesPanel = screen.getByTestId('sites-panel');
    const siteError = await within(sitesPanel).findByTestId('error-state');
    expect(siteError).toHaveTextContent('Sites unavailable');
    expect(within(siteError).getByTestId('error-correlation-id')).toHaveTextContent('corr-sites-1');

    // Retry is keyboard-reachable (no focus trap — Tab moves on and Shift+Tab
    // returns) and Enter refetches the failed read.
    const retryGroups = within(groupError).getByTestId('error-retry');
    retryGroups.focus();
    expect(retryGroups).toHaveFocus();
    await userEvent.tab();
    expect(retryGroups).not.toHaveFocus();
    await userEvent.tab({ shift: true });
    expect(retryGroups).toHaveFocus();
    await userEvent.keyboard('{Enter}');

    expect(await screen.findByTestId('hierarchy-group-rg-1')).toBeInTheDocument();
    expect(groupAttempts).toBe(2);

    await userEvent.click(within(siteError).getByTestId('error-retry'));
    expect(await screen.findByTestId('site-release-state-site-a')).toBeInTheDocument();
    expect(siteAttempts).toBe(2);
  });
});

describe('project hierarchy — umbrella roll-up display (task 6.2)', () => {
  it('shows the project umbrella order and its rolled-up state', async () => {
    vi.stubEnv('VITE_PRODUCT_ORDERING_API_BASE_URL', 'https://po.test');
    const poFetch = stubOrderingFetch({
      'u-1': productOrderFixture({ id: 'u-1', state: 'inProgress', orderClassification: 'umbrella' }),
    });
    vi.stubGlobal('fetch', poFetch);
    const pm = hierarchyClient({ milestones: [milestoneFixture({ id: 'm-u', orderId: 'u-1' })] });

    await renderRoute('/projects/proj-1', { user: PM, pm });

    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    const state = screen.getByTestId('umbrella-rollup-state-u-1');
    expect(state).toHaveTextContent('inProgress');
    expect(state).toHaveAttribute('data-tone', 'info');
    expect(state.querySelector('svg')).toBeInTheDocument();
  });
});

describe('project hierarchy — live invalidation map (task 6.2)', () => {
  const ctx = { userId: 'pm-1' };

  it('registers the five new project-management events and the umbrella roll-up event', () => {
    expect(EVENT_TYPES.rolloutGroupCreate).toBe('galaxy.project-management.RolloutGroupCreateEvent');
    expect(EVENT_TYPES.rolloutGroupStateChange).toBe('galaxy.project-management.RolloutGroupStateChangeEvent');
    expect(EVENT_TYPES.releaseCreate).toBe('galaxy.project-management.ReleaseCreateEvent');
    expect(EVENT_TYPES.releaseStateChange).toBe('galaxy.project-management.ReleaseStateChangeEvent');
    expect(EVENT_TYPES.projectSiteStateChange).toBe('galaxy.project-management.ProjectSiteStateChangeEvent');
    // The umbrella roll-up rides the existing product-ordering state-change type (no new type).
    expect(EVENT_TYPES.productOrderStateChange).toBe('galaxy.product-ordering.ProductOrderStateChangeEvent');
  });

  it('invalidates the project rollout groups for the two rollout-group events', () => {
    // RolloutGroupCreateEvent carries the full group (with customerProjectId) → scoped key.
    const created = queryKeysForEvent(
      {
        type: EVENT_TYPES.rolloutGroupCreate,
        subject: 'rg-1',
        data: { rolloutGroup: { id: 'rg-1', customerProjectId: 'proj-1', name: 'North sites' } },
      },
      ctx,
    );
    expect(created).toContainEqual(['hierarchyGroups', 'proj-1']);

    // RolloutGroupStateChangeEvent carries only the group id + changed fields → family key.
    const changed = queryKeysForEvent(
      {
        type: EVENT_TYPES.rolloutGroupStateChange,
        subject: 'rg-1',
        data: { rolloutGroup: { id: 'rg-1', name: 'Northern sites' } },
      },
      ctx,
    );
    expect(changed).toContainEqual(['hierarchyGroups']);
  });

  it('invalidates releases (and sites on release) for the two release events', () => {
    const created = queryKeysForEvent(
      {
        type: EVENT_TYPES.releaseCreate,
        subject: 'rel-1',
        data: { release: { id: 'rel-1', customerProjectId: 'proj-1', state: 'pending' } },
      },
      ctx,
    );
    expect(created).toContainEqual(['hierarchyReleases', 'proj-1']);

    const changed = queryKeysForEvent(
      {
        type: EVENT_TYPES.releaseStateChange,
        subject: 'rel-1',
        data: { release: { id: 'rel-1', state: 'released', sites: [] } },
      },
      ctx,
    );
    expect(changed).toContainEqual(['hierarchyReleases']);
    expect(changed).toContainEqual(['projectSites']);
  });

  it('invalidates sites, releases and groups for a site release-state change', () => {
    const keys = queryKeysForEvent(
      {
        type: EVENT_TYPES.projectSiteStateChange,
        subject: 'site-a',
        data: { projectSite: { id: 'site-a', releaseState: 'released', previousReleaseState: 'unreleased' } },
      },
      ctx,
    );
    expect(keys).toContainEqual(['projectSites']);
    expect(keys).toContainEqual(['hierarchyReleases']);
    expect(keys).toContainEqual(['hierarchyGroups']);
  });

  it('invalidates the umbrella roll-up, sites and project projections for the umbrella roll-up event', () => {
    const keys = queryKeysForEvent(
      {
        type: EVENT_TYPES.productOrderStateChange,
        subject: 'u-1',
        data: { productOrder: { id: 'u-1', state: 'completed' } },
      },
      { ...ctx, projectId: 'proj-1' },
    );
    expect(keys).toContainEqual(['umbrellaRollup', 'proj-1']);
    expect(keys).toContainEqual(['projectSites', 'proj-1']);
    expect(keys).toContainEqual(['project', 'proj-1']);
    expect(keys).toContainEqual(['productOrder', 'u-1']);
  });

  it('applyEventToCache invalidates the mapped hierarchy queries', () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    applyEventToCache(
      {
        type: EVENT_TYPES.projectSiteStateChange,
        subject: 'site-a',
        data: { projectSite: { id: 'site-a', releaseState: 'released' } },
      },
      queryClient,
      ctx,
    );
    const keys = invalidateSpy.mock.calls.map((call) => (call[0] as { queryKey?: string[] }).queryKey);
    expect(keys).toContainEqual(['projectSites']);
    expect(keys).toContainEqual(['hierarchyReleases']);
    expect(keys).toContainEqual(['hierarchyGroups']);
  });
});

describe('project hierarchy — umbrella roll-up child orders and states (task 6.2)', () => {
  it('lists only the non-revision child orders of the umbrella with their states and sites', async () => {
    vi.stubEnv('VITE_PRODUCT_ORDERING_API_BASE_URL', 'https://po.test');
    const poFetch = stubOrderingFetch({
      'u-1': productOrderFixture({ id: 'u-1', state: 'inProgress', orderClassification: 'umbrella' }),
      'c-1': childOrderFixture('c-1', {
        state: 'completed',
        place: [{ '@type': 'GeographicSite', name: 'Site A', code: 'site-a' }],
      }),
      'c-2': childOrderFixture('c-2', {
        state: 'inProgress',
        place: [{ '@type': 'GeographicSite', name: 'Site B', code: 'site-b' }],
      }),
      // Revisions never count in the roll-up and never appear as children.
      'c-rev': productOrderFixture({
        id: 'c-rev',
        state: 'inProgress',
        orderClassification: 'childRevision',
        parentOrderReference: { id: 'u-1', '@type': 'ProductOrderRef' },
      }),
      'u-rev': productOrderFixture({ id: 'u-rev', state: 'inProgress', orderClassification: 'umbrellaRevision' }),
    });
    vi.stubGlobal('fetch', poFetch);
    const pm = hierarchyClient({
      milestones: [
        milestoneFixture({ id: 'm-u', orderId: 'u-1' }),
        milestoneFixture({ id: 'm-c1', orderId: 'c-1' }),
        milestoneFixture({ id: 'm-c2', orderId: 'c-2' }),
        milestoneFixture({ id: 'm-crev', orderId: 'c-rev' }),
        milestoneFixture({ id: 'm-urev', orderId: 'u-rev' }),
      ],
    });

    await renderRoute('/projects/proj-1', { user: PM, pm });

    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    expect(screen.getByTestId('umbrella-child-c-1')).toBeInTheDocument();
    expect(screen.getByTestId('umbrella-child-c-2')).toBeInTheDocument();
    expect(screen.queryByTestId('umbrella-child-c-rev')).not.toBeInTheDocument();
    expect(screen.queryByTestId('umbrella-order-u-rev')).not.toBeInTheDocument();

    expect(screen.getByTestId('umbrella-child-state-c-1')).toHaveTextContent('completed');
    expect(screen.getByTestId('umbrella-child-state-c-1')).toHaveAttribute('data-tone', 'success');
    expect(screen.getByTestId('umbrella-child-state-c-2')).toHaveTextContent('inProgress');
    expect(screen.getByTestId('umbrella-child-c-1')).toHaveTextContent('site-a');
    expect(screen.getByTestId('umbrella-child-c-2')).toHaveTextContent('site-b');

    // The project's linked order ids come from the scoped milestone projection;
    // each order is read by id (no global order list).
    expect(pm.calls.some((call) => call.path.includes('/milestone') && call.query?.customerProjectId === 'proj-1')).toBe(true);
    expect(poFetch).toHaveBeenCalled();
    for (const [input] of poFetch.mock.calls) {
      const url = input instanceof Request ? input.url : String(input);
      expect(url).toContain('/tmf-api/productOrderingManagement/v5/productOrder/');
    }
  });

  it('shows "No child orders yet" when the umbrella has no child order', async () => {
    vi.stubEnv('VITE_PRODUCT_ORDERING_API_BASE_URL', 'https://po.test');
    vi.stubGlobal(
      'fetch',
      stubOrderingFetch({
        'u-1': productOrderFixture({ id: 'u-1', state: 'acknowledged', orderClassification: 'umbrella' }),
      }),
    );
    const pm = hierarchyClient({ milestones: [milestoneFixture({ id: 'm-u', orderId: 'u-1' })] });
    await renderRoute('/projects/proj-1', { user: PM, pm });

    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    expect(screen.getByTestId('umbrella-children-empty-u-1')).toHaveTextContent('No child orders yet');
  });

  it('shows "No umbrella order" when the project has no umbrella order', async () => {
    vi.stubEnv('VITE_PRODUCT_ORDERING_API_BASE_URL', 'https://po.test');
    vi.stubGlobal(
      'fetch',
      stubOrderingFetch({
        't-1': productOrderFixture({ id: 't-1', state: 'inProgress', orderClassification: 'transactional' }),
      }),
    );
    const pm = hierarchyClient({ milestones: [milestoneFixture({ id: 'm-t', orderId: 't-1' })] });
    await renderRoute('/projects/proj-1', { user: PM, pm });

    expect(await screen.findByTestId('umbrella-empty')).toHaveTextContent('No umbrella order');
  });

  it('shows the loading skeleton while the order reads are pending', async () => {
    vi.stubEnv('VITE_PRODUCT_ORDERING_API_BASE_URL', 'https://po.test');
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(() => undefined)));
    const pm = hierarchyClient({ milestones: [milestoneFixture({ id: 'm-u', orderId: 'u-1' })] });
    await renderRoute('/projects/proj-1', { user: PM, pm, settle: false });

    const loading = await screen.findByTestId('umbrella-loading');
    expect(loading).toHaveAttribute('role', 'status');
    expect(loading).toHaveAttribute('aria-label', 'Loading umbrella roll-up');
  });

  it('shows a TMF error banner with the correlation id and retries the umbrella read', async () => {
    vi.stubEnv('VITE_PRODUCT_ORDERING_API_BASE_URL', 'https://po.test');
    let attempts = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        void init;
        const url = new URL(input instanceof Request ? input.url : String(input));
        const match = url.pathname.match(/\/productOrder\/([^/]+)$/);
        if (match?.[1] === 'u-1') {
          attempts += 1;
          if (attempts === 1) {
            return new Response(
              JSON.stringify({ code: '503', reason: 'ServiceUnavailable', message: 'Order lookup unavailable' }),
              { status: 503, headers: { 'Content-Type': 'application/json', 'X-Correlation-Id': 'corr-po-1' } },
            );
          }
          return new Response(
            JSON.stringify(productOrderFixture({ id: 'u-1', state: 'inProgress', orderClassification: 'umbrella' })),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        return new Response(JSON.stringify({ code: '404', reason: 'NotFound', message: 'not found' }), {
          status: 404,
          headers: { 'Content-Type': 'application/json' },
        });
      }),
    );
    const pm = hierarchyClient({ milestones: [milestoneFixture({ id: 'm-u', orderId: 'u-1' })] });
    await renderRoute('/projects/proj-1', { user: PM, pm });

    const banner = await screen.findByTestId('umbrella-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(banner).toHaveTextContent('Order lookup unavailable');
    expect(within(banner).getByTestId('error-correlation-id')).toHaveTextContent('corr-po-1');

    await userEvent.click(within(banner).getByTestId('error-retry'));
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    expect(attempts).toBe(2);
  });

  it('sends the in-memory JWT and a correlation id on the order read and persists nothing to browser storage', async () => {
    vi.stubEnv('VITE_PRODUCT_ORDERING_API_BASE_URL', 'https://po.test');
    const poFetch = stubOrderingFetch({
      'u-1': productOrderFixture({ id: 'u-1', state: 'inProgress', orderClassification: 'umbrella' }),
    });
    vi.stubGlobal('fetch', poFetch);
    const pm = hierarchyClient({ milestones: [milestoneFixture({ id: 'm-u', orderId: 'u-1' })] });
    await renderRoute('/projects/proj-1', { user: PM, pm });
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();

    const [input, init] = poFetch.mock.calls[0] as [RequestInfo | URL, RequestInit];
    const url = input instanceof Request ? input.url : String(input);
    expect(url).toContain('/tmf-api/productOrderingManagement/v5/productOrder/');
    const headers = new Headers(init?.headers);
    expect(headers.get('Authorization')).toBe('Bearer fake-cognito-jwt');
    expect(headers.get('X-Correlation-Id')).toBeTruthy();
    // Nothing persisted to browser storage.
    expectNoPersistedStorage();
  });
});

describe('project hierarchy — escaping, security hygiene and accessibility (task 6.2)', () => {
  it('renders CPQ-supplied site, group and order strings as escaped text', async () => {
    const hostile = '<img src=x onerror="window.__xss=1">North & <script>window.__xss=2</script>';
    vi.stubEnv('VITE_PRODUCT_ORDERING_API_BASE_URL', 'https://po.test');
    vi.stubGlobal(
      'fetch',
      stubOrderingFetch({
        'u-1': productOrderFixture({ id: 'u-1', state: 'inProgress', orderClassification: 'umbrella' }),
        'c-1': childOrderFixture('c-1', {
          place: [{ '@type': 'GeographicSite', name: hostile, code: 'site-a' }],
        }),
      }),
    );
    const pm = hierarchyClient({
      groups: [
        rolloutGroupFixture({
          id: 'rg-1',
          name: hostile,
          memberSites: [{ id: 'site-a', siteCode: 'site-a', siteName: hostile, releaseState: 'released' }],
        }),
      ],
      releases: [
        releaseFixture({
          id: 'rel-1',
          state: 'released',
          sites: [{ id: 'site-a', siteCode: 'site-a', siteName: hostile, releaseState: 'released' }],
        }),
      ],
      sites: [
        siteFixture({
          id: 'site-a',
          siteName: hostile,
          releaseState: 'released',
          changePath: 'inFlightChange',
          services: [{ orderItemId: 'oi-1', orderId: 'po-c1', name: hostile, fulfillmentStatus: 'inProgress' }],
        }),
      ],
      milestones: [
        milestoneFixture({ id: 'm-u', orderId: 'u-1' }),
        milestoneFixture({ id: 'm-c', orderId: 'c-1' }),
      ],
    });

    const { container } = await renderRoute('/projects/proj-1', { user: PM, pm });
    expect(await screen.findByTestId('hierarchy-group-rg-1')).toHaveTextContent(hostile);
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();
    expect(screen.getByTestId('site-row-site-a')).toHaveTextContent(hostile);

    // Rendered verbatim as text — never as markup, never executed.
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
    expect((window as unknown as { __xss?: number }).__xss).toBeUndefined();
    expectNoPersistedStorage();
  });

  it('never uses raw HTML injection or browser storage in the hierarchy views', () => {
    for (const file of [
      path.join(SRC, 'components/hierarchy/HierarchyPanel.tsx'),
      path.join(SRC, 'components/hierarchy/SiteReleaseColumns.tsx'),
      path.join(SRC, 'routes/ProjectDetailView.tsx'),
      path.join(SRC, 'lib/events/invalidation.ts'),
    ]) {
      const content = readFileSync(file, 'utf8');
      expect(content, `raw HTML injection in ${file}`).not.toMatch(/dangerouslySetInnerHTML/);
      expect(content, `browser storage use in ${file}`).not.toMatch(/localStorage|sessionStorage/);
    }
  });

  it('passes the axe WCAG 2.2 AA accessibility check with hierarchy data', async () => {
    vi.stubEnv('VITE_PRODUCT_ORDERING_API_BASE_URL', 'https://po.test');
    vi.stubGlobal(
      'fetch',
      stubOrderingFetch({
        'u-1': productOrderFixture({ id: 'u-1', state: 'inProgress', orderClassification: 'umbrella' }),
        'c-1': childOrderFixture('c-1', { state: 'completed', place: [{ '@type': 'GeographicSite', name: 'Site A', code: 'site-a' }] }),
      }),
    );
    const pm = hierarchyClient({
      groups: [
        rolloutGroupFixture({
          id: 'rg-1',
          name: 'North sites',
          ownProjectManagerUserId: 'pm-2',
          memberSites: [{ id: 'site-a', siteCode: 'site-a', siteName: 'Site A', releaseState: 'released' }],
        }),
      ],
      releases: [
        releaseFixture({
          id: 'rel-1',
          state: 'released',
          sites: [{ id: 'site-a', siteCode: 'site-a', siteName: 'Site A', releaseState: 'released' }],
        }),
      ],
      sites: [
        siteFixture({
          id: 'site-a',
          siteName: 'Site A',
          releaseState: 'released',
          changePath: 'inFlightChange',
          rolledUpStatus: 'inProgress',
          services: [{ orderItemId: 'oi-1', orderId: 'po-c1', name: 'Managed firewall', fulfillmentStatus: 'inProgress' }],
        }),
      ],
      milestones: [
        milestoneFixture({ id: 'm-u', orderId: 'u-1' }),
        milestoneFixture({ id: 'm-c', orderId: 'c-1' }),
      ],
    });

    const { container } = await renderRoute('/projects/proj-1', { user: PM, pm });
    expect(await screen.findByTestId('hierarchy-group-rg-1')).toBeInTheDocument();
    expect(await screen.findByTestId('umbrella-order-u-1')).toBeInTheDocument();

    const results = await axe.run(container, {
      runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
    });
    expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
  });
});
