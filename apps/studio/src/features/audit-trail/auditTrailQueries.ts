/**
 * TanStack Query hooks for the Audit trail screen (`/admin/audit`) over the
 * generated identity-access and model-registry clients (design › UI › Audit
 * trail screen, › Service and query layer; task 2.4; threat-model V-12, I8).
 *
 * - `usePlatformAuditEntries(filters)` reads `GET /auditEntry?limit=200` with
 *   the applied filters mapped via `params.query` (trimmed `actor`/`action`,
 *   chosen `outcome`, UTC ISO `createdFrom`/`createdTo`, empty/unparsable
 *   values omitted); `expectList` rejects a non-JSON 200 fallback.
 * - `useAuditEntry(id)` reads `GET /auditEntry/{id}` and is enabled only while
 *   an id is present; `expectRecord` guards the detail shape and a 404 stays an
 *   `ApiError` the dialog renders as not found.
 * - `useRegistryAuditEntries()` reads `GET /registryAuditEntry?limit=200` with
 *   `expectList`. All list reads use `staleTime: 0` and
 *   `refetchOnMount: 'always'`, with no polling (`refetchInterval` absent) and
 *   `retry: false` inherited. Newest-first order is the server's.
 */
import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import type {
  components as IdentityComponents,
  operations as IdentityOperations,
} from '@galaxy/api-clients/generated/identity-access';
import type { components as ModelRegistryComponents } from '@galaxy/api-clients/generated/model-registry';
import {
  ADMIN_LIST_LIMIT,
  adminQueryKeys,
  type PlatformAuditFilters,
} from '@/features/admin-common/adminQueryKeys';
import { expectList, expectRecord } from '@/features/admin-common/adminResponse';
import { useApi } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import { toUtcIso } from './auditTrailFormat';

export type AuditEntry = IdentityComponents['schemas']['AuditEntry'];
export type RegistryAuditEntry = ModelRegistryComponents['schemas']['RegistryAuditEntry'];

/** A bounded newest-first page plus the raw `X-Total-Count` header (null when absent). */
export interface Paged<T> {
  items: T[];
  total: number | null;
}

type AuditEntryListQuery = NonNullable<IdentityOperations['listAuditEntry']['parameters']['query']>;

/** Re-throw the ApiError so the UI renders the SERVER's TMF message verbatim. */
function throwIfError(error: unknown): void {
  if (error instanceof ApiError) throw error;
}

/** Raw `X-Total-Count` header → number, or null when absent/malformed. */
function readTotalCount(response: Response | undefined): number | null {
  const raw = response?.headers.get('X-Total-Count');
  if (raw === null || raw === undefined || raw.trim() === '') return null;
  const parsed = Number.parseInt(raw, 10);
  return Number.isInteger(parsed) && parsed >= 0 ? parsed : null;
}

/** Map the applied filters to query parameters: trimmed, empties omitted, UTC ISO window. */
function buildAuditQuery(filters: PlatformAuditFilters): AuditEntryListQuery {
  const query: AuditEntryListQuery = { limit: ADMIN_LIST_LIMIT };
  const actor = filters.actor.trim();
  const action = filters.action.trim();
  if (actor) query.actor = actor;
  if (action) query.action = action;
  if (filters.outcome) query.outcome = filters.outcome;
  const createdFrom = toUtcIso(filters.createdFrom);
  const createdTo = toUtcIso(filters.createdTo);
  if (createdFrom) query.createdFrom = createdFrom;
  if (createdTo) query.createdTo = createdTo;
  return query;
}

/* -------------------------------------------------------------------------- */
/* Reads                                                                      */
/* -------------------------------------------------------------------------- */

/** Platform audit list (`GET /auditEntry?limit=200` + filters), newest first. */
export function usePlatformAuditEntries(
  filters: PlatformAuditFilters,
): UseQueryResult<Paged<AuditEntry>> {
  const client = useApi().identityAccess;
  return useQuery({
    queryKey: adminQueryKeys.platformAudit(filters),
    queryFn: async (): Promise<Paged<AuditEntry>> => {
      const res = await client.GET('/auditEntry', {
        params: { query: buildAuditQuery(filters) },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listAuditEntry failed');
      }
      return {
        items: expectList<AuditEntry>(res.data, 'identity-access auditEntry'),
        total: readTotalCount(res.response),
      };
    },
    staleTime: 0,
    refetchOnMount: 'always',
    retry: false,
  });
}

/**
 * One platform audit entry (`GET /auditEntry/{id}`), enabled only while an id
 * is present. A 404 stays an `ApiError` so the dialog renders not found; a
 * non-JSON 200 fails the `expectRecord` guard.
 */
export function useAuditEntry(id: string | null): UseQueryResult<AuditEntry> {
  const client = useApi().identityAccess;
  return useQuery({
    queryKey: adminQueryKeys.auditEntry(id ?? ''),
    enabled: id !== null,
    queryFn: async (): Promise<AuditEntry> => {
      if (id === null) throw new Error('The audit entry id is missing.');
      const res = await client.GET('/auditEntry/{id}', { params: { path: { id } } });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('getAuditEntry failed');
      }
      return expectRecord<AuditEntry>(res.data, 'identity-access auditEntry');
    },
    staleTime: 0,
    refetchOnMount: 'always',
    retry: false,
  });
}

/** Model-registry audit list (`GET /registryAuditEntry?limit=200`), newest first. */
export function useRegistryAuditEntries(): UseQueryResult<Paged<RegistryAuditEntry>> {
  const client = useApi().modelRegistry;
  return useQuery({
    queryKey: adminQueryKeys.registryAudit,
    queryFn: async (): Promise<Paged<RegistryAuditEntry>> => {
      const res = await client.GET('/registryAuditEntry', {
        params: { query: { limit: ADMIN_LIST_LIMIT } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listRegistryAuditEntry failed');
      }
      return {
        items: expectList<RegistryAuditEntry>(res.data, 'model-registry registryAuditEntry'),
        total: readTotalCount(res.response),
      };
    },
    staleTime: 0,
    refetchOnMount: 'always',
    retry: false,
  });
}
