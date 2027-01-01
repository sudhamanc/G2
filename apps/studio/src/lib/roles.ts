/**
 * Studio role vocabulary. Cognito group membership rides the access token's
 * `cognito:groups` claim. The UI uses these for control gating — a
 * convenience only; the API's Cedar decisions (403) are the enforcement
 * (design › UI: "the UI mirrors Cedar but is never the enforcement point").
 *
 * The reference-data mutations require the `orderOperations` role or `admin`
 * (Cedar `manageReferenceData`). The delivered Cognito group name is the
 * camelCase `orderOperations` (identity-stack.ts, renamed by the platform-
 * hygiene pass dbc59cc0); the hyphenated `order-operations` spelling used in
 * earlier design text is accepted as a legacy alias so a pre-rename group
 * still gates the UI correctly.
 */
export const ROLES = {
  /** Order operations — monitors orders, handles fallout, maintains reference data. */
  orderOperations: 'orderOperations',
  /** Event operator — inspects and redrives dead-lettered messages (event-hub). */
  eventOperator: 'eventOperator',
  /** Platform admin — unscoped. */
  admin: 'admin',
} as const;

export type Role = (typeof ROLES)[keyof typeof ROLES];

export const ALL_ROLES: Role[] = Object.values(ROLES);

/** Legacy group-name aliases (pre-hygiene-pass spellings) mapped to the canonical role. */
const LEGACY_GROUP_ALIASES: Record<string, Role> = {
  'order-operations': ROLES.orderOperations,
};

/** Roles that may perform reference-data mutations (mirrors the Cedar policy). */
export const REFERENCE_DATA_MANAGE_ROLES: Role[] = [ROLES.orderOperations, ROLES.admin];

/**
 * Roles that may view the Studio order-operations screens (design › UI ›
 * Authorization rules; the API's Cedar `viewOrchestrationData` remains the
 * enforcement). The legacy `order-operations` group is normalised to
 * `orderOperations` by `rolesOfGroups`.
 */
export const ORDER_OPERATIONS_VIEW_ROLES: Role[] = [ROLES.orderOperations, ROLES.admin];

/**
 * Roles that may use the Studio dead-letter view (design › D5: `eventOperator`
 * or `admin`; the event-hub's Cedar policy for `listDeadLetter`,
 * `retrieveDeadLetter` and `redriveDeadLetter` remains the enforcement).
 */
export const EVENT_OPERATOR_ROLES: Role[] = [ROLES.eventOperator, ROLES.admin];

export const ADMIN_ROLES: Role[] = [ROLES.admin];

export function groupsOf(claims: Record<string, unknown> | null | undefined): string[] {
  const groups = claims?.['cognito:groups'];
  if (Array.isArray(groups)) return groups.filter((g): g is string => typeof g === 'string');
  if (typeof groups === 'string' && groups.length > 0) return groups.split(',').map((g) => g.trim());
  return [];
}

/** Normalize raw group names to canonical roles (legacy aliases included). */
export function rolesOfGroups(groups: string[]): Role[] {
  const roles = new Set<Role>();
  for (const group of groups) {
    const canonical = (ALL_ROLES as readonly string[]).includes(group) ? (group as Role) : LEGACY_GROUP_ALIASES[group];
    if (canonical) roles.add(canonical);
  }
  return [...roles];
}

export function hasAnyRole(groups: string[], roles: Role[]): boolean {
  const normalized = rolesOfGroups(groups);
  return roles.some((r) => normalized.includes(r));
}
