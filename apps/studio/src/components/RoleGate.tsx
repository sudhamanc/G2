/**
 * RoleGate — Studio route/control guard from the caller's canonical roles
 * (cognito:groups normalised by rolesOfGroups; the legacy `order-operations`
 * alias is accepted). A miss renders the shared AccessRefused naming the
 * required roles and issues no reads: the gate wraps the screen, so gated
 * children never mount. The API's Cedar decisions remain the enforcement
 * (design › UI › Authorization rules; threat-model S2, E1).
 */
import type { ReactNode } from 'react';
import { AccessRefused } from '@galaxy/ui-kit';
import { useRoles } from '@/lib/auth/AuthProvider';
import { hasAnyRole, type Role } from '@/lib/roles';

export interface RoleGateProps {
  /** Roles permitted to render the children (holding any one is enough). */
  roles: Role[];
  children: ReactNode;
  /** Optional replacement for the default AccessRefused state. */
  fallback?: ReactNode;
}

export function RoleGate({ roles, children, fallback }: RoleGateProps) {
  const granted = useRoles();
  if (!hasAnyRole(granted, roles)) {
    return (
      <>
        {fallback ?? (
          <AccessRefused message={`This screen requires one of these roles: ${roles.join(', ')}.`} />
        )}
      </>
    );
  }
  return <>{children}</>;
}
