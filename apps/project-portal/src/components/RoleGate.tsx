/**
 * RoleGate + PermissionDenied — route guards from `cognito:groups` (the UI
 * is a convenience; the API's 403 is the enforcement — design › UI). A guard
 * miss renders the same access-refused message the API's 403 would, so the
 * two paths are indistinguishable to the user.
 */
import type { ReactNode } from 'react';
import { useRoles } from '@/lib/auth/AuthProvider';
import { hasAnyRole, type Role } from '@/lib/roles';

export function RoleGate({ roles, children, fallback }: { roles: Role[]; children: ReactNode; fallback?: ReactNode }) {
  const groups = useRoles();
  if (!hasAnyRole(groups, roles)) {
    return <>{fallback ?? <PermissionDenied />}</>;
  }
  return <>{children}</>;
}

export function PermissionDenied({ message }: { message?: string }) {
  return (
    <div
      data-testid="permission-denied"
      role="alert"
      className="rounded-lg border border-danger/40 bg-danger-bg px-5 py-4"
    >
      <p className="text-sm font-semibold text-foreground">Access refused</p>
      <p className="text-sm text-muted-foreground">
        {message ?? 'Your role does not permit this action. The API refused the request (TMF 403); nothing was changed.'}
      </p>
    </div>
  );
}