/**
 * TanStack Query hooks for the Model registry screen (`/admin/model-registry`)
 * over the generated model-registry client (design › UI › Service and query
 * layer, › Command idempotency lifecycle; task 2.2; threat-model T4, T5, T6,
 * D1, I7, I8, V-5, V-9, V-11).
 *
 * - `useModelProfiles` reads `GET /modelProfile?limit=200` and `useAgentBindings`
 *   reads `GET /agentModelBinding?limit=200`; both apply the `expectList` guard
 *   (a non-JSON 200 SPA fallback is rejected as a retryable error, never an
 *   empty list), `staleTime: 0`, `refetchOnMount: 'always'` and no
 *   `refetchInterval`; `retry: false` is inherited from the Studio QueryClient.
 * - Every command hook accepts an optional `idempotencyKey` supplied from the
 *   caller's `PendingCommand` (a fresh key is minted only when omitted) and
 *   sends it through `params.header` as `Idempotency-Key`.
 * - `useUpdateModelProfile` and `useRebindAgent` carry
 *   `Content-Type: application/merge-patch+json`.
 * - `useTestModelProfile` sends the connectivity probe (`POST
 *   /modelProfile/{id}/test`) with **no `Idempotency-Key`** and no body, and
 *   invalidates nothing (read-only probe).
 * - Mutations invalidate their affected list in `onSettled`, so a 400/409
 *   refusal refreshes the list too. Keys are never logged or persisted.
 */
import {
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
  type UseQueryResult,
} from '@tanstack/react-query';
import type { components as ModelRegistryComponents } from '@galaxy/api-clients/generated/model-registry';
import { ADMIN_LIST_LIMIT, adminQueryKeys } from '@/features/admin-common/adminQueryKeys';
import { expectList } from '@/features/admin-common/adminResponse';
import { idempotencyKey, useApi } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';

/* -------------------------------------------------------------------------- */
/* Generated types (never hand-written API shapes)                            */
/* -------------------------------------------------------------------------- */

export type ModelProfile = ModelRegistryComponents['schemas']['ModelProfile'];
export type ModelProfileCreate = ModelRegistryComponents['schemas']['ModelProfileCreate'];
export type ModelProfileUpdate = ModelRegistryComponents['schemas']['ModelProfileUpdate'];
export type ModelProfileTestResult = ModelRegistryComponents['schemas']['ModelProfileTestResult'];
export type AgentModelBinding = ModelRegistryComponents['schemas']['AgentModelBinding'];
export type AgentModelBindingCreate = ModelRegistryComponents['schemas']['AgentModelBindingCreate'];
export type AgentModelBindingUpdate = ModelRegistryComponents['schemas']['AgentModelBindingUpdate'];

const MERGE_PATCH_JSON = 'application/merge-patch+json';

/** Re-throw the ApiError so the UI renders the SERVER's TMF message verbatim. */
function throwIfError(error: unknown): void {
  if (error instanceof ApiError) throw error;
}

function invalidate(queryClient: QueryClient, queryKey: readonly unknown[]): void {
  void queryClient.invalidateQueries({ queryKey });
}

/* -------------------------------------------------------------------------- */
/* Reads                                                                      */
/* -------------------------------------------------------------------------- */

/**
 * Model-profile list (`GET /modelProfile?limit=200`). The `expectList` guard
 * rejects a non-JSON 200 (the SPA fallback `index.html`) as a retryable error —
 * never an empty list. Uncached on mount so a created/edited profile appears on
 * re-open; no polling.
 */
export function useModelProfiles(): UseQueryResult<ModelProfile[]> {
  const client = useApi().modelRegistry;
  return useQuery({
    queryKey: adminQueryKeys.modelProfiles,
    queryFn: async (): Promise<ModelProfile[]> => {
      const res = await client.GET('/modelProfile', {
        params: { query: { limit: ADMIN_LIST_LIMIT } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listModelProfile failed');
      }
      return expectList<ModelProfile>(res.data, 'model-registry modelProfile');
    },
    staleTime: 0,
    refetchOnMount: 'always',
    retry: false,
  });
}

/**
 * Agent-to-profile binding list (`GET /agentModelBinding?limit=200`) with the
 * same `expectList` guard and uncached-on-mount policy as the profile list.
 */
export function useAgentBindings(): UseQueryResult<AgentModelBinding[]> {
  const client = useApi().modelRegistry;
  return useQuery({
    queryKey: adminQueryKeys.agentBindings,
    queryFn: async (): Promise<AgentModelBinding[]> => {
      const res = await client.GET('/agentModelBinding', {
        params: { query: { limit: ADMIN_LIST_LIMIT } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listAgentModelBinding failed');
      }
      return expectList<AgentModelBinding>(res.data, 'model-registry agentModelBinding');
    },
    staleTime: 0,
    refetchOnMount: 'always',
    retry: false,
  });
}

/* -------------------------------------------------------------------------- */
/* Profile commands                                                           */
/* -------------------------------------------------------------------------- */

export interface CreateModelProfileInput {
  body: ModelProfileCreate;
  /** The submission's `PendingCommand` key; omitted ⇒ mint a fresh one. */
  idempotencyKey?: string;
}

/** `POST /modelProfile` with `Idempotency-Key`; invalidates `modelProfiles` on settle. */
export function useCreateModelProfile() {
  const client = useApi().modelRegistry;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['admin', 'createModelProfile'],
    mutationFn: async (input: CreateModelProfileInput): Promise<ModelProfile> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.POST('/modelProfile', {
        params: { header: { 'Idempotency-Key': key } },
        body: input.body,
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('createModelProfile failed');
      }
      return res.data as ModelProfile;
    },
    onSettled: () => {
      invalidate(queryClient, adminQueryKeys.modelProfiles);
    },
  });
}

export interface UpdateModelProfileInput {
  id: string;
  patch: ModelProfileUpdate;
  /** The submission's `PendingCommand` key; omitted ⇒ mint a fresh one. */
  idempotencyKey?: string;
}

/** `PATCH /modelProfile/{id}` (merge-patch) with `Idempotency-Key`; invalidates `modelProfiles`. */
export function useUpdateModelProfile() {
  const client = useApi().modelRegistry;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['admin', 'updateModelProfile'],
    mutationFn: async (input: UpdateModelProfileInput): Promise<ModelProfile> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.PATCH('/modelProfile/{id}', {
        params: { path: { id: input.id }, header: { 'Idempotency-Key': key } },
        headers: { 'Content-Type': MERGE_PATCH_JSON },
        body: input.patch,
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('patchModelProfile failed');
      }
      return res.data as ModelProfile;
    },
    onSettled: () => {
      invalidate(queryClient, adminQueryKeys.modelProfiles);
    },
  });
}

export interface ModelProfileStateInput {
  id: string;
  /** The confirmation's `PendingCommand` key; omitted ⇒ mint a fresh one. */
  idempotencyKey?: string;
}

/** `POST /modelProfile/{id}/activate` with `Idempotency-Key`; invalidates `modelProfiles`. */
export function useActivateModelProfile() {
  const client = useApi().modelRegistry;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['admin', 'activateModelProfile'],
    mutationFn: async (input: ModelProfileStateInput): Promise<ModelProfile> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.POST('/modelProfile/{id}/activate', {
        params: { path: { id: input.id }, header: { 'Idempotency-Key': key } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('activateModelProfile failed');
      }
      return res.data as ModelProfile;
    },
    onSettled: () => {
      invalidate(queryClient, adminQueryKeys.modelProfiles);
    },
  });
}

/** `POST /modelProfile/{id}/deactivate` with `Idempotency-Key`; invalidates `modelProfiles`. */
export function useDeactivateModelProfile() {
  const client = useApi().modelRegistry;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['admin', 'deactivateModelProfile'],
    mutationFn: async (input: ModelProfileStateInput): Promise<ModelProfile> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.POST('/modelProfile/{id}/deactivate', {
        params: { path: { id: input.id }, header: { 'Idempotency-Key': key } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('deactivateModelProfile failed');
      }
      return res.data as ModelProfile;
    },
    onSettled: () => {
      invalidate(queryClient, adminQueryKeys.modelProfiles);
    },
  });
}

export interface TestModelProfileInput {
  id: string;
}

/**
 * Connectivity test (`POST /modelProfile/{id}/test`): a read-only probe, so it
 * sends **no `Idempotency-Key`** and no body, and invalidates nothing. The
 * result is stored in screen state.
 */
export function useTestModelProfile() {
  const client = useApi().modelRegistry;
  return useMutation({
    mutationKey: ['admin', 'testModelProfile'],
    mutationFn: async (input: TestModelProfileInput): Promise<ModelProfileTestResult> => {
      const res = await client.POST('/modelProfile/{id}/test', {
        params: { path: { id: input.id } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('testModelProfile failed');
      }
      return res.data as ModelProfileTestResult;
    },
  });
}

/* -------------------------------------------------------------------------- */
/* Binding commands                                                           */
/* -------------------------------------------------------------------------- */

export interface CreateAgentBindingInput {
  body: AgentModelBindingCreate;
  /** The submission's `PendingCommand` key; omitted ⇒ mint a fresh one. */
  idempotencyKey?: string;
}

/** `POST /agentModelBinding` with `Idempotency-Key`; invalidates `agentBindings` on settle. */
export function useCreateAgentBinding() {
  const client = useApi().modelRegistry;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['admin', 'createAgentBinding'],
    mutationFn: async (input: CreateAgentBindingInput): Promise<AgentModelBinding> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.POST('/agentModelBinding', {
        params: { header: { 'Idempotency-Key': key } },
        body: input.body,
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('createAgentModelBinding failed');
      }
      return res.data as AgentModelBinding;
    },
    onSettled: () => {
      invalidate(queryClient, adminQueryKeys.agentBindings);
    },
  });
}

export interface RebindAgentInput {
  id: string;
  patch: AgentModelBindingUpdate;
  /** The submission's `PendingCommand` key; omitted ⇒ mint a fresh one. */
  idempotencyKey?: string;
}

/** `PATCH /agentModelBinding/{id}` (merge-patch `{ profileName }`) with `Idempotency-Key`; invalidates `agentBindings`. */
export function useRebindAgent() {
  const client = useApi().modelRegistry;
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ['admin', 'rebindAgent'],
    mutationFn: async (input: RebindAgentInput): Promise<AgentModelBinding> => {
      const key = input.idempotencyKey ?? idempotencyKey();
      const res = await client.PATCH('/agentModelBinding/{id}', {
        params: { path: { id: input.id }, header: { 'Idempotency-Key': key } },
        headers: { 'Content-Type': MERGE_PATCH_JSON },
        body: input.patch,
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('patchAgentModelBinding failed');
      }
      return res.data as AgentModelBinding;
    },
    onSettled: () => {
      invalidate(queryClient, adminQueryKeys.agentBindings);
    },
  });
}
