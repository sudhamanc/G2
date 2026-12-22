/**
 * TanStack Query hooks for the reference-data registry (design › UI).
 *
 * Data + live updates: generated api-client + TanStack Query ONLY. Mutations
 * invalidate the list query on success — NO AppSync Events channel is required
 * (there is no server-side cache to invalidate; the events exist for external
 * consumers) and NO polling. Commands carry a fresh `Idempotency-Key`
 * (AGENTS.md §8.2; the create route requires one).
 *
 * Query keys:
 *   ['referenceData', component, statusFilter ?? '']   the list (per scope)
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useApi, idempotencyKey } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import type { components as PcComponents } from '@galaxy/api-clients/generated/product-catalog';
import type { components as ScComponents } from '@galaxy/api-clients/generated/service-catalog';
import type {
  ReferenceDataComponent,
  ReferenceDataListFilters,
  ReferenceDataStatus,
} from './referenceDataConfig';

/** The entry shape rendered by the screen — the generated schemas of both
 *  catalogs (structurally identical but for the component's fixed `type`
 *  enum). Never hand-written: derived from the contracts. */
export type ReferenceDataEntry = PcComponents['schemas']['ReferenceData'] | ScComponents['schemas']['ReferenceData'];

const MERGE_PATCH_JSON = 'application/merge-patch+json';

/**
 * Narrow structural adapter for the referenceData operations shared by both
 * generated clients (the two `Client<paths>` unions differ per contract, so
 * the call site types the three operations it needs; the schema types above
 * remain the generated ones).
 */
interface ReferenceDataOperations {
  GET(
    path: '/referenceData',
    options: { params?: { query?: { limit?: number; status?: ReferenceDataStatus } } },
  ): Promise<{ data?: ReferenceDataEntry[]; error?: unknown }>;
  POST(
    path: '/referenceData',
    options: { body?: unknown; headers?: Record<string, string> },
  ): Promise<{ data?: ReferenceDataEntry; error?: unknown }>;
  PATCH(
    path: '/referenceData/{id}',
    options: { params: { path: { id: string } }; body?: unknown; headers?: Record<string, string> },
  ): Promise<{ data?: ReferenceDataEntry; error?: unknown }>;
}

/** Re-throw the ApiError so the UI renders the SERVER's TMF message verbatim. */
function throwIfError(error: unknown): void {
  if (error instanceof ApiError) throw error;
}

function useReferenceDataClient(component: ReferenceDataComponent): ReferenceDataOperations {
  const api = useApi();
  const client = component === 'product-catalog' ? api.productCatalog : api.serviceCatalog;
  return client as unknown as ReferenceDataOperations;
}

export function useReferenceDataList(component: ReferenceDataComponent, filters: ReferenceDataListFilters = {}) {
  const client = useReferenceDataClient(component);
  return useQuery({
    queryKey: ['referenceData', component, filters.status ?? ''],
    queryFn: async (): Promise<ReferenceDataEntry[]> => {
      const { data, error } = await client.GET('/referenceData', {
        params: {
          query: {
            limit: 200,
            ...(filters.status ? { status: filters.status } : {}),
          },
        },
      });
      if (error) {
        // The auth-fetch wrapper throws ApiError for non-2xx; a typed error
        // here would be an unexpected transport-level failure.
        throwIfError(error);
        throw new Error('listReferenceData failed');
      }
      return (data ?? []) as ReferenceDataEntry[];
    },
  });
}

export interface ReferenceDataCreateInput {
  type: string;
  code: string;
  name: string;
  description?: string;
  attributes?: Record<string, unknown>;
}

export function useCreateReferenceData(component: ReferenceDataComponent) {
  const client = useReferenceDataClient(component);
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (input: ReferenceDataCreateInput): Promise<ReferenceDataEntry> => {
      const body: Record<string, unknown> = { type: input.type, code: input.code, name: input.name };
      if (input.description !== undefined) body.description = input.description;
      if (input.attributes !== undefined) body.attributes = input.attributes;
      const { data, error } = await client.POST('/referenceData', {
        body,
        headers: { 'Idempotency-Key': idempotencyKey() },
      });
      if (error) {
        throwIfError(error);
        throw new Error('createReferenceData failed');
      }
      return data as ReferenceDataEntry;
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['referenceData', component] });
    },
  });
}

export interface ReferenceDataEditInput {
  name: string;
  description?: string;
  attributes?: Record<string, unknown>;
}

/** Content edit (name/description/attributes). `type`/`code` are immutable. */
export function useUpdateReferenceData(component: ReferenceDataComponent) {
  const client = useReferenceDataClient(component);
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, patch }: { id: string; patch: ReferenceDataEditInput }): Promise<ReferenceDataEntry> => {
      const body: Record<string, unknown> = { name: patch.name };
      if (patch.description !== undefined) body.description = patch.description;
      if (patch.attributes !== undefined) body.attributes = patch.attributes;
      const { data, error } = await client.PATCH('/referenceData/{id}', {
        params: { path: { id } },
        body,
        headers: { 'Content-Type': MERGE_PATCH_JSON },
      });
      if (error) {
        throwIfError(error);
        throw new Error('patchReferenceData failed');
      }
      return data as ReferenceDataEntry;
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['referenceData', component] });
    },
  });
}

/** Retirement: `status: "retired"` — final (reactivation is a server 409). */
export function useRetireReferenceData(component: ReferenceDataComponent) {
  const client = useReferenceDataClient(component);
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string): Promise<ReferenceDataEntry> => {
      const { data, error } = await client.PATCH('/referenceData/{id}', {
        params: { path: { id } },
        body: { status: 'retired' satisfies ReferenceDataStatus },
        headers: { 'Content-Type': MERGE_PATCH_JSON },
      });
      if (error) {
        throwIfError(error);
        throw new Error('retire failed');
      }
      return data as ReferenceDataEntry;
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['referenceData', component] });
    },
  });
}
