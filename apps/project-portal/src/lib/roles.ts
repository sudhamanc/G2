/**
 * Role vocabulary. Cognito group membership rides the access token's
 * `cognito:groups` claim and maps 1:1 with the TMF672-shaped role records
 * (identity-access). The UI uses these for route guards and control hiding —
 * a convenience only; the API's Cedar decisions (403) are the enforcement
 * (design › UI).
 */
export const ROLES = {
  /** Customer project manager — claims, owns projects, works follow-ups. */
  customerProjectManager: 'customerProjectManager',
  /** Program manager — oversight of supervised PMs' projects. */
  programManager: 'programManager',
  /** Platform admin — unscoped. */
  admin: 'admin',
  /** Internal read-only — sees data across all customers, mutates nowhere. */
  internalReadOnly: 'internalReadOnly',
} as const;

export type Role = (typeof ROLES)[keyof typeof ROLES];

export const ALL_ROLES: Role[] = Object.values(ROLES);

/** Roles that may perform mutating commands (internalReadOnly never does). */
export const MUTATING_ROLES: Role[] = [ROLES.customerProjectManager, ROLES.programManager, ROLES.admin];

export function groupsOf(claims: Record<string, unknown> | null | undefined): string[] {
  const groups = claims?.['cognito:groups'];
  if (Array.isArray(groups)) return groups.filter((g): g is string => typeof g === 'string');
  if (typeof groups === 'string' && groups.length > 0) return groups.split(',').map((g) => g.trim());
  return [];
}

export function hasRole(groups: string[], role: Role): boolean {
  return groups.includes(role);
}

export function hasAnyRole(groups: string[], roles: Role[]): boolean {
  return roles.some((r) => groups.includes(r));
}