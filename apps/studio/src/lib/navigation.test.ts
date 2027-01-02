/**
 * Task 1.1 — Studio admin role constant and the single-source navigation
 * module (design › Decision D1, UI › Navigation, route map and role matrix).
 */
import { describe, expect, it } from 'vitest';
import {
  ADMIN_ROLES,
  EVENT_OPERATOR_ROLES,
  ORDER_OPERATIONS_VIEW_ROLES,
  ROLES,
  rolesOfGroups,
  type Role,
} from './roles';
import { NAV_AREAS, canSeeEntry, type NavAreaId, type NavEntry } from './navigation';

const entries = NAV_AREAS.flatMap((area) => area.entries);
const visibleAddresses = (granted: readonly Role[]): string[] =>
  entries.filter((entry) => canSeeEntry(granted, entry)).map((entry) => entry.to);

describe('studio__roles__admin_role_set', () => {
  it('defines ADMIN_ROLES as the platform admin role only', () => {
    expect(ADMIN_ROLES).toEqual([ROLES.admin]);
    expect(ADMIN_ROLES).toHaveLength(1);
  });
});

describe('studio__navigation__areas_and_entries', () => {
  it('groups the nine entries into the Operations and Admin areas', () => {
    expect(NAV_AREAS.map((area) => ({ id: area.id, label: area.label }))).toEqual([
      { id: 'operations', label: 'Operations' },
      { id: 'admin', label: 'Admin' },
    ]);
    expect(entries).toHaveLength(9);
    expect(new Set(entries.map((entry) => entry.to)).size).toBe(9);
  });

  it('lists the Operations entries with their addresses, role sets and test ids', () => {
    const operations = NAV_AREAS.find((area) => area.id === 'operations')?.entries ?? [];
    expect(operations.map((entry) => ({ ...entry }))).toEqual([
      { to: '/operations/reference-data', label: 'Reference data', area: 'operations', roles: null, testId: 'nav-link-reference-data' },
      { to: '/operations/orders', label: 'Orders', area: 'operations', roles: ORDER_OPERATIONS_VIEW_ROLES, testId: 'nav-link-orders' },
      { to: '/operations/umbrella-orders', label: 'Umbrella orders', area: 'operations', roles: ORDER_OPERATIONS_VIEW_ROLES, testId: 'nav-link-umbrella-orders' },
      { to: '/operations/fallout', label: 'Fallout', area: 'operations', roles: ORDER_OPERATIONS_VIEW_ROLES, testId: 'nav-link-fallout' },
      { to: '/operations/dead-letter', label: 'Dead letter', area: 'operations', roles: EVENT_OPERATOR_ROLES, testId: 'nav-link-dead-letter' },
    ]);
  });

  it('lists the Admin entries with their addresses, role sets and test ids', () => {
    const admin = NAV_AREAS.find((area) => area.id === 'admin')?.entries ?? [];
    expect(admin.map((entry) => ({ ...entry }))).toEqual([
      { to: '/admin/users-and-groups', label: 'Users and groups', area: 'admin', roles: null, testId: 'nav-link-users-and-groups' },
      { to: '/admin/roles', label: 'Role definitions', area: 'admin', roles: ADMIN_ROLES, testId: 'nav-link-role-definitions' },
      { to: '/admin/model-registry', label: 'Model registry', area: 'admin', roles: ADMIN_ROLES, testId: 'nav-link-model-registry' },
      { to: '/admin/audit', label: 'Audit trail', area: 'admin', roles: ADMIN_ROLES, testId: 'nav-link-audit-trail' },
    ]);
  });

  it('tags every entry with the area that holds it', () => {
    for (const area of NAV_AREAS) {
      for (const entry of area.entries) expect(entry.area).toBe<NavAreaId>(area.id);
    }
  });
});

describe('studio__navigation__can_see_entry', () => {
  it('shows an admin all nine entries', () => {
    expect(visibleAddresses([ROLES.admin])).toEqual([
      '/operations/reference-data',
      '/operations/orders',
      '/operations/umbrella-orders',
      '/operations/fallout',
      '/operations/dead-letter',
      '/admin/users-and-groups',
      '/admin/roles',
      '/admin/model-registry',
      '/admin/audit',
    ]);
  });

  it('shows a catalog manager only Reference data and Users and groups', () => {
    expect(visibleAddresses(rolesOfGroups(['catalogManager']))).toEqual([
      '/operations/reference-data',
      '/admin/users-and-groups',
    ]);
  });

  it('shows an order-operations user the operations entries and no admin-only entry', () => {
    expect(visibleAddresses([ROLES.orderOperations])).toEqual([
      '/operations/reference-data',
      '/operations/orders',
      '/operations/umbrella-orders',
      '/operations/fallout',
      '/admin/users-and-groups',
    ]);
  });

  it('shows an event operator Dead letter and no admin-only entry', () => {
    expect(visibleAddresses([ROLES.eventOperator])).toEqual([
      '/operations/reference-data',
      '/operations/dead-letter',
      '/admin/users-and-groups',
    ]);
  });

  it('shows only the role-free entries to a caller with no roles', () => {
    expect(visibleAddresses([])).toEqual(['/operations/reference-data', '/admin/users-and-groups']);
  });

  it('treats a null role set as visible to every granted set', () => {
    const entry: NavEntry = { to: '/admin/users-and-groups', label: 'Users and groups', area: 'admin', roles: null, testId: 'nav-link-users-and-groups' };
    expect(canSeeEntry([], entry)).toBe(true);
    expect(canSeeEntry([ROLES.admin], entry)).toBe(true);
  });
});
