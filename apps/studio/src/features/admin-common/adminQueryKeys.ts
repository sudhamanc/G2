/**
 * Shared admin query keys and list-filter types (design › UI › Service and
 * query layer). Every key lives under one `admin` prefix, distinct from the
 * delivered `identity` prefix used by Users and groups, so a 403 refusal on an
 * admin screen can clear `admin` queries only.
 */
export const ADMIN_LIST_LIMIT = 200;

export type AuditOutcome = 'success' | 'denied' | 'failed';

export interface PlatformAuditFilters {
  /** Trimmed; '' = no filter. */
  readonly actor: string;
  /** Trimmed; '' = no filter. */
  readonly action: string;
  readonly outcome: AuditOutcome | '';
  /** ISO 8601 UTC; '' = no filter. */
  readonly createdFrom: string;
  /** ISO 8601 UTC; '' = no filter. */
  readonly createdTo: string;
}

export const EMPTY_AUDIT_FILTERS: PlatformAuditFilters = {
  actor: '',
  action: '',
  outcome: '',
  createdFrom: '',
  createdTo: '',
};

export const adminQueryKeys = {
  roles: ['admin', 'identity', 'roleList'] as const,
  platformAudit: (filters: PlatformAuditFilters) =>
    ['admin', 'identity', 'auditEntryList', filters] as const,
  auditEntry: (id: string) => ['admin', 'identity', 'auditEntry', id] as const,
  modelProfiles: ['admin', 'modelRegistry', 'modelProfileList'] as const,
  agentBindings: ['admin', 'modelRegistry', 'agentModelBindingList'] as const,
  registryAudit: ['admin', 'modelRegistry', 'registryAuditEntryList'] as const,
} as const;
