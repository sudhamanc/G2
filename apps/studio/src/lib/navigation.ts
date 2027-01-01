import {
  ADMIN_ROLES,
  EVENT_OPERATOR_ROLES,
  ORDER_OPERATIONS_VIEW_ROLES,
  type Role,
} from './roles';

export type NavAreaId = 'operations' | 'admin';

/** Literal union of the nine addresses so `<Link to={entry.to}>` type-checks with no cast. */
export type NavAddress =
  | '/operations/reference-data'
  | '/operations/orders'
  | '/operations/umbrella-orders'
  | '/operations/fallout'
  | '/operations/dead-letter'
  | '/admin/users-and-groups'
  | '/admin/roles'
  | '/admin/model-registry'
  | '/admin/audit';

export interface NavEntry {
  readonly to: NavAddress;
  readonly label: string;
  readonly area: NavAreaId;
  /** Roles that may see the entry; `null` = every signed-in caller. */
  readonly roles: readonly Role[] | null;
  readonly testId: string;
}

export interface NavArea {
  readonly id: NavAreaId;
  readonly label: string;
  readonly entries: readonly NavEntry[];
}

export const NAV_AREAS: readonly NavArea[] = [
  {
    id: 'operations',
    label: 'Operations',
    entries: [
      { to: '/operations/reference-data', label: 'Reference data', area: 'operations', roles: null, testId: 'nav-link-reference-data' },
      { to: '/operations/orders', label: 'Orders', area: 'operations', roles: ORDER_OPERATIONS_VIEW_ROLES, testId: 'nav-link-orders' },
      { to: '/operations/umbrella-orders', label: 'Umbrella orders', area: 'operations', roles: ORDER_OPERATIONS_VIEW_ROLES, testId: 'nav-link-umbrella-orders' },
      { to: '/operations/fallout', label: 'Fallout', area: 'operations', roles: ORDER_OPERATIONS_VIEW_ROLES, testId: 'nav-link-fallout' },
      { to: '/operations/dead-letter', label: 'Dead letter', area: 'operations', roles: EVENT_OPERATOR_ROLES, testId: 'nav-link-dead-letter' },
    ],
  },
  {
    id: 'admin',
    label: 'Admin',
    entries: [
      { to: '/admin/users-and-groups', label: 'Users and groups', area: 'admin', roles: null, testId: 'nav-link-users-and-groups' },
      { to: '/admin/roles', label: 'Role definitions', area: 'admin', roles: ADMIN_ROLES, testId: 'nav-link-role-definitions' },
      { to: '/admin/model-registry', label: 'Model registry', area: 'admin', roles: ADMIN_ROLES, testId: 'nav-link-model-registry' },
      { to: '/admin/audit', label: 'Audit trail', area: 'admin', roles: ADMIN_ROLES, testId: 'nav-link-audit-trail' },
    ],
  },
];

export function canSeeEntry(granted: readonly Role[], entry: NavEntry): boolean {
  return entry.roles === null || entry.roles.some((role) => granted.includes(role));
}
