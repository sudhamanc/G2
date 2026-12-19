/**
 * Capability gate for the read-only rendering mode (task 10.5).
 *
 * `internalReadOnly` callers see every view but NO mutating control: the
 * hiding list lives in one auditable module (`readOnlyHidden`), and every
 * mutating control in the portal renders only when `can(control)` is true.
 * The API's TMF 403 is the enforcement — a direct attempt (stale tab, crafted
 * request) surfaces the API's refusal as an access-refused message.
 */
import { useMemo } from 'react';
import { useRoles } from '@/lib/auth/AuthProvider';
import { ROLES, type Role } from '@/lib/roles';
import { type ReadOnlyHiddenControl } from '@/lib/readOnlyHidden';

export interface Capabilities {
  /** True when the caller renders in read-only mode (internalReadOnly). */
  readOnly: boolean;
  /** True when the caller holds at least one mutating role. */
  canMutate: boolean;
  /** Whether a mutating control may render for this caller. */
  can: (control: ReadOnlyHiddenControl) => boolean;
}

export function useCapabilities(): Capabilities {
  const roles = useRoles();
  return useMemo(() => {
    const holds = (role: Role) => roles.includes(role);
    const canMutate = holds(ROLES.customerProjectManager) || holds(ROLES.programManager) || holds(ROLES.admin);
    // A caller holding internalReadOnly renders read-only even if they also
    // hold a mutating role (the design's read-only persona is deny-by-
    // absence at the API; the UI mirrors the stricter reading).
    const isReadOnlyCaller = holds(ROLES.internalReadOnly);
    const readOnly = isReadOnlyCaller || !canMutate;
    return {
      readOnly,
      canMutate,
      // Every mutating control asks this; read-only callers get false for all
      // of the audited `readOnlyHidden` controls.
      can: (_control: ReadOnlyHiddenControl) => !readOnly,
    };
  }, [roles]);
}