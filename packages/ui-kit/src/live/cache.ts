/**
 * Shared live-events cache helpers (design › UI › Shared live-events module;
 * threat-model T5, T6, D1).
 *
 * Events are invalidation triggers only — the projection re-read is
 * authoritative (LLD-D3). Apps supply their own `mapKeys` function.
 */
import type { QueryClient, QueryKey } from '@tanstack/react-query';
import type { LiveEvent } from './types';

/** Fallback poll interval — never faster than 30 s (galaxy-ui; threat-model D1). */
export const FALLBACK_POLL_MS = 30_000;

const DEFAULT_SEEN_LIMIT = 500;

/**
 * Bounded FIFO set of seen event ids (default max 500, one per session).
 * Adding an id that is already present is a no-op: it does not refresh the
 * entry's position in the FIFO and does not evict anything.
 */
export class SeenEventIds {
  private readonly ids = new Set<string>();
  private readonly max: number;

  constructor(max: number = DEFAULT_SEEN_LIMIT) {
    this.max = max;
  }

  has(id: string): boolean {
    return this.ids.has(id);
  }

  add(id: string): void {
    if (this.max <= 0) return;
    if (this.ids.has(id)) return;
    if (this.ids.size >= this.max) {
      // A Set preserves insertion order, so the first value is the oldest id.
      const oldest = this.ids.values().next().value;
      if (oldest !== undefined) this.ids.delete(oldest);
    }
    this.ids.add(id);
  }
}

/** Call `invalidateQueries` once per mapped query key. */
export function invalidateMappedKeys(
  queryClient: Pick<QueryClient, 'invalidateQueries'>,
  keys: readonly QueryKey[],
): void {
  for (const queryKey of keys) {
    queryClient.invalidateQueries({ queryKey });
  }
}

export interface ApplyLiveEventOptions {
  seen: SeenEventIds;
  mapKeys: (event: LiveEvent) => readonly QueryKey[];
}

/**
 * Apply one live event to the query cache: dedupe on `event.id` first, then
 * invalidate every key the app-supplied map returns. Returns `'duplicate'`
 * for a repeated id, `'ignored'` for an event without an id (cannot be
 * deduped; no invalidation — the poll reconciles) and `'applied'` otherwise.
 */
export function applyLiveEvent(
  event: LiveEvent,
  queryClient: Pick<QueryClient, 'invalidateQueries'>,
  options: ApplyLiveEventOptions,
): 'applied' | 'duplicate' | 'ignored' {
  if (!event.id) return 'ignored';
  if (options.seen.has(event.id)) return 'duplicate';
  options.seen.add(event.id);
  invalidateMappedKeys(queryClient, options.mapKeys(event));
  return 'applied';
}
