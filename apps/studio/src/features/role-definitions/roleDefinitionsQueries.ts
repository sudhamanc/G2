/**
 * TanStack Query hooks for the Role definitions screen (`/admin/roles`) over
 * the generated identity-access client (design › UI › Service and query
 * layer, › Command idempotency lifecycle; threat-model T6, I7, I8).
 *
 * - `useAdminRoles` reads `GET /role?limit=200` with the `expectList` guard,
 *   `staleTime: 0` and `refetchOnMount: 'always'` so every screen open
 *   re-reads; no polling (`refetchInterval` absent), `retry: false` inherited.
 * - `useCreateRole` (`POST /role`) and `useUpdateRole`
 *   (`PATCH /role/{id}`, `application/merge-patch+json`) carry the caller's
 *   `PendingCommand` `Idempotency-Key` (a fresh key only when omitted) and
 *   invalidate `adminQueryKeys.roles` in `onSettled`, so a 400/409 refusal
 *   refreshes the list too. Keys are never logged or persisted.
 */
import {
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
  type UseQueryResult,
} from '@tanstack/react-query';
import type { components as IdentityComponents } from '@galaxy/api-clients/generated/identity-access';
import { ADMIN_LIST_LIMIT, adminQueryKeys } from '@/features/admin-common/adminQueryKeys';
import { expectList } from '@/features/admin-common/adminResponse';
import { idempotencyKey, useApi } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';

/* -------------------------------------------------------------------------- */
/* Generated types (never hand-written API shapes)                            */
/* -------------------------------------------------------------------------- */

export type Role = IdentityComponents['schemas']['Role'];
export type RoleCreate = IdentityComponents['schemas']['RoleCreate'];
export type RoleUpdate = IdentityComponents['schemas']['RoleUpdate'];

const MERGE_PATCH_JSON = 'application/merge-patch+json';

/** Re-throw the ApiError so the UI renders the SERVER's TMF message verbatim. */
function throwIfError(error: unknown): void {
  if (error instanceof ApiError) throw error;
}

function invalidateRoles(queryClient: QueryClient): void {
  void queryClient.invalidateQueries({ queryKey: adminQueryKeys.roles });
}

/* -------------------------------------------------------------------------- */
/* Read                                                                       */
/* -------------------------------------------------------------------------- */

/**
 * Role list (`GET /role?limit=200`). The `expectList` guard rejects a non-JSON
 * 200 (the SPA fallback `index.html`) as a retryable error — never an empty
 * list. Uncached on mount so a newly created or edited role appears on re-open.
 */
export function useAdminRoles(): UseQueryResult<Role[]> {
  const client = useApi().identityAccess;
  return useQuery({
    queryKey: adminQueryKeys.roles,
    queryFn: async (): Promise<Role[]> => {
      const res = await client.GET('/role', {
        params: { query: { limit: ADMIN_LIST_LIMIT } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listRole failed');
      }
      return expectList<Role>(res.data, 'identity-access role');
    },
    staleTime: 0,
    refetchOnMount: 'always',
    retry: false,
  });
}

/* -------------------------------------------------------------------------- */
/* Commands                                                                   */
/* -------------------------------------------------------------------------- */

export interface CreateRoleInput {
  body: RoleCreate;
  /** The submission's `PendingCommand` key; omitted ⇒ mint a fresh one. */
  idempotencyKey?: string;
}

/** `POST /role` with `Idempotency-Key`; invalidates `roles` on settle. */
export function useCreateRole() {
  const client = useApi().identityAccess;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['admin', 'createRole'],
    mutationFn: async (input: CreateRoleInput): Promise<Role> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.POST('/role', {
        params: { header: { 'Idempotency-Key': key } },
        body: input.body,
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('createRole failed');
      }
      return res.data as Role;
    },
    onSettled: () => {
      invalidateRoles(queryClient);
    },
  });
}

export interface UpdateRoleInput {
  id: string;
  patch: RoleUpdate;
  /** The submission's `PendingCommand` key; omitted ⇒ mint a fresh one. */
  idempotencyKey?: string;
}

/** `PATCH /role/{id}` (merge-patch) with `Idempotency-Key`; invalidates `roles` on settle. */
export function useUpdateRole() {
  const client = useApi().identityAccess;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['admin', 'updateRole'],
    mutationFn: async (input: UpdateRoleInput): Promise<Role> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.PATCH('/role/{id}', {
        params: { path: { id: input.id }, header: { 'Idempotency-Key': key } },
        headers: { 'Content-Type': MERGE_PATCH_JSON },
        body: input.patch,
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('patchRole failed');
      }
      return res.data as Role;
    },
    onSettled: () => {
      invalidateRoles(queryClient);
    },
  });
}
