/**
 * Shared admin screen state helpers (design › UI › Shared admin screen state
 * machine): list-state precedence (error before loading before empty), the 403
 * check and the correlation-id reader used by every admin screen.
 */
import { ApiError } from '@/lib/api/errors';

export type AdminListState = 'loading' | 'empty' | 'error' | 'data';

export interface RefusalState {
  readonly reason: string;
  readonly correlationId: string | null;
}

/** The subset of a TanStack `UseQueryResult` the state derivation reads. */
export interface AdminListQuery<TItem = unknown> {
  readonly isPending: boolean;
  readonly error?: unknown;
  readonly data?: readonly TItem[] | null;
}

/**
 * Derive the screen state from a list query. Precedence is error, then
 * loading, then empty, then data — so a failed read never renders an empty
 * list in its place.
 */
export function listState<TItem>(query: AdminListQuery<TItem>): AdminListState {
  if (query.error) return 'error';
  if (query.isPending) return 'loading';
  if (!query.data || query.data.length === 0) return 'empty';
  return 'data';
}

/** A platform policy refusal: only an ApiError carrying status 403. */
export function isForbidden(error: unknown): boolean {
  return error instanceof ApiError && error.status === 403;
}

/** The response `X-Correlation-Id` carried on an ApiError, else null. */
export function correlationIdOf(error: unknown): string | null {
  return error instanceof ApiError ? error.parsed.correlationId : null;
}
