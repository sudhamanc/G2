/**
 * Task 3.1 — hardened Studio shell navigation and the three lazy admin routes
 * (design › Decision D1, UI › Navigation, route map and role matrix, › Test
 * design hooks; studio spec "Studio shell groups navigation by area and shows
 * admin entries only to permitted roles", "Admin screens are usable only by
 * platform admins"; threat-model S1, E1, V-1).
 *
 * Verifies through rendering of the real route tree:
 * - the primary navigation is grouped into an Operations area and an Admin area
 *   (`nav-operations`, `nav-admin`, `nav-area-operations`, `nav-area-admin`)
 *   with one `nav-link-*` entry per visible address;
 * - the role matrix for the four fixtures (admin, catalogManager,
 *   orderOperations, eventOperator) and a role-free caller — assertions are on
 *   entry presence/absence and Admin-area membership (`within(nav-admin)`),
 *   never the scenario sentence's enumeration order (HLD-1);
 * - `/admin/roles`, `/admin/model-registry` and `/admin/audit` open directly
 *   into their screens for an admin, registered with `lazyRouteComponent`
 *   (route-level code splitting) and the `RouteLoading` pending skeleton
 *   (`route-loading`, `role="status"`, `aria-label="Loading screen"`);
 * - a non-admin opening each admin address sees `AccessRefused` naming `admin`
 *   and issues zero requests to role, profile, binding, audit and
 *   registry-audit paths;
 * - the delivered routes and screens keep working.
 */
import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { AuditTrailScreen } from '@/features/audit-trail/AuditTrailScreen';
import { ModelRegistryScreen } from '@/features/model-registry/ModelRegistryScreen';
import { RoleDefinitionsScreen } from '@/features/role-definitions/RoleDefinitionsScreen';
import { RouteLoading } from '@/routes/RouteLoading';
import {
  agentModelBindingFixture,
  auditEntryFixture,
  modelProfileFixture,
  registryAuditEntryFixture,
  roleFixture,
  type FakeClientOptions,
} from './helpers';
import { renderStudioProviders, renderStudioRoute, type StudioUser } from './studioRender';

const ADMIN_USER: StudioUser = { sub: 'galaxy-admin', groups: ['admin'], email: 'admin@galaxy.test' };
const CATALOG_USER: StudioUser = { sub: 'cat-1', groups: ['catalogManager'], email: 'cat@galaxy.test' };
const OPS_USER: StudioUser = { sub: 'ops-1', groups: ['orderOperations'], email: 'ops@galaxy.test' };
const EVENT_OPERATOR_USER: StudioUser = {
  sub: 'ev-1',
  groups: ['eventOperator'],
  email: 'ev@galaxy.test',
};
const ROLE_FREE_USER: StudioUser = { sub: 'u-none', groups: [], email: 'none@galaxy.test' };

const BASE = '/tmf-api/identityAccessManagement/v1';
const ADMIN_PATHS = [
  '/role',
  '/modelProfile',
  '/agentModelBinding',
  '/auditEntry',
  '/registryAuditEntry',
];

const ADMIN_ROUTES = [
  ['/admin/roles', 'role-definitions-screen'],
  ['/admin/model-registry', 'model-registry-screen'],
  ['/admin/audit', 'audit-trail-screen'],
] as const;

const ENTRY_LABELS: Record<string, { label: string; href: string }> = {
  'nav-link-reference-data': { label: 'Reference data', href: '/operations/reference-data' },
  'nav-link-orders': { label: 'Orders', href: '/operations/orders' },
  'nav-link-umbrella-orders': { label: 'Umbrella orders', href: '/operations/umbrella-orders' },
  'nav-link-fallout': { label: 'Fallout', href: '/operations/fallout' },
  'nav-link-dead-letter': { label: 'Dead letter', href: '/operations/dead-letter' },
  'nav-link-users-and-groups': { label: 'Users and groups', href: '/admin/users-and-groups' },
  'nav-link-role-definitions': { label: 'Role definitions', href: '/admin/roles' },
  'nav-link-model-registry': { label: 'Model registry', href: '/admin/model-registry' },
  'nav-link-audit-trail': { label: 'Audit trail', href: '/admin/audit' },
};

const OPERATIONS_ENTRIES = [
  'nav-link-reference-data',
  'nav-link-orders',
  'nav-link-umbrella-orders',
  'nav-link-fallout',
  'nav-link-dead-letter',
];
const ADMIN_ENTRIES = [
  'nav-link-users-and-groups',
  'nav-link-role-definitions',
  'nav-link-model-registry',
  'nav-link-audit-trail',
];

/** Fake clients serving the admin screens' reads; the authority probe returns
 *  the two-boolean singleton the delivered Users and groups screen expects. */
function adminClients(): FakeClientOptions {
  const role = roleFixture({ id: 'r-admin', name: 'admin' });
  const profile = modelProfileFixture({ name: 'reasoning' });
  const binding = agentModelBindingFixture({ agent: 'order-intake' });
  const auditEntry = auditEntryFixture({ id: 'e-2' });
  const registryEntry = registryAuditEntryFixture({ id: 'r-1' });
  return {
    GET: async (path) => {
      if (path === '/role') return { data: [role] };
      if (path === '/modelProfile') return { data: [profile] };
      if (path === '/agentModelBinding') return { data: [binding] };
      if (path === '/auditEntry') return { data: [auditEntry] };
      if (path === '/registryAuditEntry') return { data: [registryEntry] };
      if (path === '/userGroupAuthority') {
        return {
          data: {
            id: 'authority',
            href: `${BASE}/userGroupAuthority`,
            '@type': 'UserGroupAuthority',
            platformAdmin: false,
            groupAdmin: false,
          },
        };
      }
      return { data: [] };
    },
  };
}

function expectEntryInArea(areaTestId: string, linkTestId: string) {
  const area = screen.getByTestId(areaTestId);
  const link = within(area).getByTestId(linkTestId);
  expect(link).toBeInTheDocument();
  const { label, href } = ENTRY_LABELS[linkTestId];
  expect(link).toHaveTextContent(label);
  expect(link).toHaveAttribute('href', href);
}

function expectEntryAbsent(linkTestId: string) {
  expect(screen.queryByTestId(linkTestId)).not.toBeInTheDocument();
}

/* -------------------------------------------------------------------------- */
/* Role matrix through the grouped navigation                                 */
/* -------------------------------------------------------------------------- */

describe('studio__admin_navigation__grouped_areas_and_role_matrix', () => {
  it('shows Operations then Admin areas with visible labels for an admin holding all nine entries', async () => {
    const rendered = await renderStudioRoute('/operations/reference-data', {
      user: ADMIN_USER,
      clients: adminClients(),
      endpoint: null,
    });

    const nav = screen.getByRole('navigation', { name: 'Primary' });
    const areaGroups = within(nav).getAllByTestId(/^nav-(operations|admin)$/);
    expect(areaGroups.map((group) => group.dataset.testid)).toEqual(['nav-operations', 'nav-admin']);

    const operations = screen.getByTestId('nav-operations');
    const admin = screen.getByTestId('nav-admin');
    expect(operations).toHaveAttribute('role', 'group');
    expect(operations).toHaveAttribute('aria-labelledby', 'nav-area-operations');
    expect(admin).toHaveAttribute('role', 'group');
    expect(admin).toHaveAttribute('aria-labelledby', 'nav-area-admin');

    expect(screen.getByTestId('nav-area-operations')).toHaveTextContent('Operations');
    expect(screen.getByTestId('nav-area-admin')).toHaveTextContent('Admin');
    expect(screen.getByTestId('nav-area-operations')).toHaveAttribute('id', 'nav-area-operations');
    expect(screen.getByTestId('nav-area-admin')).toHaveAttribute('id', 'nav-area-admin');

    for (const linkTestId of OPERATIONS_ENTRIES) expectEntryInArea('nav-operations', linkTestId);
    for (const linkTestId of ADMIN_ENTRIES) expectEntryInArea('nav-admin', linkTestId);
    expect(screen.getByTestId('studio-shell')).toBeInTheDocument();

    rendered.unmount();
  });

  it('shows a catalogManager only Reference data and Users and groups', async () => {
    const rendered = await renderStudioRoute('/operations/reference-data', {
      user: CATALOG_USER,
      clients: adminClients(),
      endpoint: null,
    });

    expectEntryInArea('nav-operations', 'nav-link-reference-data');
    expectEntryInArea('nav-admin', 'nav-link-users-and-groups');
    expectEntryAbsent('nav-link-orders');
    expectEntryAbsent('nav-link-umbrella-orders');
    expectEntryAbsent('nav-link-fallout');
    expectEntryAbsent('nav-link-dead-letter');
    expectEntryAbsent('nav-link-role-definitions');
    expectEntryAbsent('nav-link-model-registry');
    expectEntryAbsent('nav-link-audit-trail');

    rendered.unmount();
  });

  it('shows an orderOperations user Reference data, Users and groups, Orders, Umbrella orders and Fallout', async () => {
    const rendered = await renderStudioRoute('/operations/reference-data', {
      user: OPS_USER,
      clients: adminClients(),
      endpoint: null,
    });

    expectEntryInArea('nav-operations', 'nav-link-reference-data');
    expectEntryInArea('nav-operations', 'nav-link-orders');
    expectEntryInArea('nav-operations', 'nav-link-umbrella-orders');
    expectEntryInArea('nav-operations', 'nav-link-fallout');
    expectEntryInArea('nav-admin', 'nav-link-users-and-groups');
    expectEntryAbsent('nav-link-dead-letter');
    expectEntryAbsent('nav-link-role-definitions');
    expectEntryAbsent('nav-link-model-registry');
    expectEntryAbsent('nav-link-audit-trail');

    rendered.unmount();
  });

  it('shows an eventOperator Reference data, Users and groups and Dead letter', async () => {
    const rendered = await renderStudioRoute('/operations/reference-data', {
      user: EVENT_OPERATOR_USER,
      clients: adminClients(),
      endpoint: null,
    });

    expectEntryInArea('nav-operations', 'nav-link-reference-data');
    expectEntryInArea('nav-operations', 'nav-link-dead-letter');
    expectEntryInArea('nav-admin', 'nav-link-users-and-groups');
    expectEntryAbsent('nav-link-orders');
    expectEntryAbsent('nav-link-umbrella-orders');
    expectEntryAbsent('nav-link-fallout');
    expectEntryAbsent('nav-link-role-definitions');
    expectEntryAbsent('nav-link-model-registry');
    expectEntryAbsent('nav-link-audit-trail');

    rendered.unmount();
  });

  it('shows a signed-in caller with no recognized role only Reference data and Users and groups', async () => {
    const rendered = await renderStudioRoute('/operations/reference-data', {
      user: ROLE_FREE_USER,
      clients: adminClients(),
      endpoint: null,
    });

    expectEntryInArea('nav-operations', 'nav-link-reference-data');
    expectEntryInArea('nav-admin', 'nav-link-users-and-groups');
    expectEntryAbsent('nav-link-orders');
    expectEntryAbsent('nav-link-umbrella-orders');
    expectEntryAbsent('nav-link-fallout');
    expectEntryAbsent('nav-link-dead-letter');
    expectEntryAbsent('nav-link-role-definitions');
    expectEntryAbsent('nav-link-model-registry');
    expectEntryAbsent('nav-link-audit-trail');

    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Direct admin addresses: lazy routes, screens and the pending skeleton      */
/* -------------------------------------------------------------------------- */

describe('studio__admin_navigation__lazy_admin_routes', () => {
  it.each(ADMIN_ROUTES)(
    'opens %s directly into its screen for an admin',
    async (path, screenTestId) => {
      const rendered = await renderStudioRoute(path, {
        user: ADMIN_USER,
        clients: adminClients(),
        endpoint: null,
      });

      expect(await screen.findByTestId(screenTestId)).toBeInTheDocument();
      expect(screen.queryByTestId('access-refused')).not.toBeInTheDocument();
      expect(screen.queryByTestId('not-found')).not.toBeInTheDocument();
      rendered.unmount();
    },
  );

  it.each([
    ['/admin/roles', RoleDefinitionsScreen],
    ['/admin/model-registry', ModelRegistryScreen],
    ['/admin/audit', AuditTrailScreen],
  ] as const)(
    'registers %s as a lazy route with the RouteLoading pending component',
    async (path, screenComponent) => {
      const rendered = await renderStudioRoute('/operations/reference-data', {
        user: ADMIN_USER,
        clients: adminClients(),
        endpoint: null,
      });

      const route = rendered.router.routesById[path];
      expect(route).toBeDefined();
      expect(route?.options.pendingComponent).toBe(RouteLoading);
      // `lazyRouteComponent` wraps the screen in a distinct lazy component:
      // the route never points at the eagerly imported screen function, so the
      // screen code is a route-level code-split chunk.
      expect(route?.options.component).toBeDefined();
      expect(route?.options.component).not.toBe(screenComponent);
      rendered.unmount();
    },
  );

  it('renders the RouteLoading pending skeleton with role=status and three Skeleton bars', async () => {
    const rendered = await renderStudioRoute('/operations/reference-data', {
      user: ADMIN_USER,
      clients: adminClients(),
      endpoint: null,
    });
    for (const [path] of ADMIN_ROUTES) {
      expect(rendered.router.routesById[path]?.options.pendingComponent).toBe(RouteLoading);
    }
    rendered.unmount();

    const pendingRender = renderStudioProviders(<RouteLoading />, {
      user: ADMIN_USER,
      clients: adminClients(),
      endpoint: null,
    });
    const loading = screen.getByTestId('route-loading');
    expect(loading).toHaveAttribute('role', 'status');
    expect(loading).toHaveAttribute('aria-label', 'Loading screen');
    const bars = loading.querySelectorAll('[aria-hidden="true"]');
    expect(bars).toHaveLength(3);
    for (const bar of bars) expect(bar.className).toContain('animate-pulse');
    pendingRender.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Non-admin at an admin address: AccessRefused and zero admin requests       */
/* -------------------------------------------------------------------------- */

describe('studio__admin_navigation__non_admin_refused', () => {
  it.each(ADMIN_ROUTES)(
    'renders AccessRefused naming admin at %s with zero admin requests',
    async (path, screenTestId) => {
      const rendered = await renderStudioRoute(path, {
        user: CATALOG_USER,
        clients: adminClients(),
        endpoint: null,
      });

      const refused = await screen.findByTestId('access-refused');
      expect(refused).toHaveAttribute('role', 'alert');
      expect(screen.getByTestId('access-refused-message')).toHaveTextContent(
        'This screen requires one of these roles: admin.',
      );
      expect(screen.getByTestId('access-refused-message')).toHaveTextContent(/admin/);
      expect(screen.queryByTestId(screenTestId)).not.toBeInTheDocument();
      expect(screen.queryByTestId('not-found')).not.toBeInTheDocument();

      const adminRequests = rendered.calls.filter((call) => ADMIN_PATHS.includes(call.path));
      expect(adminRequests).toHaveLength(0);
      expect(rendered.calls).toHaveLength(0);
      rendered.unmount();
    },
  );
});

/* -------------------------------------------------------------------------- */
/* Delivered routes and screens keep working inside the hardened shell        */
/* -------------------------------------------------------------------------- */

describe('studio__admin_navigation__delivered_routes', () => {
  it('keeps the index redirect and the Reference data screen', async () => {
    const rendered = await renderStudioRoute('/', {
      user: OPS_USER,
      clients: adminClients(),
      endpoint: null,
    });

    expect(await screen.findByTestId('reference-data-screen')).toBeInTheDocument();
    expect(rendered.router.state.location.pathname).toBe('/operations/reference-data');
    rendered.unmount();
  });

  it('keeps the delivered Users and groups route and screen', async () => {
    const rendered = await renderStudioRoute('/admin/users-and-groups', {
      user: CATALOG_USER,
      clients: adminClients(),
      endpoint: null,
    });

    expect(await screen.findByTestId('users-and-groups-screen')).toBeInTheDocument();
    expect(screen.queryByTestId('not-found')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('keeps the delivered catch-all not-found route', async () => {
    const rendered = await renderStudioRoute('/no-such-screen', {
      user: ADMIN_USER,
      clients: adminClients(),
      endpoint: null,
    });

    expect(await screen.findByTestId('not-found')).toBeInTheDocument();
    rendered.unmount();
  });
});
