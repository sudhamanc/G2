import { describe, expect, it, vi } from 'vitest';
import type { QueryClient } from '@tanstack/react-query';
import type { LiveEvent } from '../live/types';
import {
  FALLBACK_POLL_MS,
  SeenEventIds,
  applyLiveEvent,
  invalidateMappedKeys,
} from '../live/cache';

type Invalidator = Pick<QueryClient, 'invalidateQueries'>;

function event(overrides: Partial<LiveEvent> = {}): LiveEvent {
  return {
    id: 'evt-1',
    type: 'galaxy.orchestration.PlanItemStateChangeEvent',
    subject: 'pi-2',
    orderId: 'po-1',
    correlationId: 'corr-1',
    data: { event: {} },
    ...overrides,
  };
}

describe('FALLBACK_POLL_MS (threat-model D1)', () => {
  it('is exactly 30 000 ms and never faster than 30 seconds', () => {
    expect(FALLBACK_POLL_MS).toBe(30_000);
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });
});

describe('SeenEventIds (threat-model T5, D1)', () => {
  it('is bounded to 500 ids by default and evicts the oldest first', () => {
    const seen = new SeenEventIds();
    for (let i = 0; i < 500; i++) {
      seen.add(`e-${i}`);
    }
    expect(seen.has('e-0')).toBe(true);
    expect(seen.has('e-499')).toBe(true);

    seen.add('e-500');
    expect(seen.has('e-0')).toBe(false);
    expect(seen.has('e-1')).toBe(true);
    expect(seen.has('e-500')).toBe(true);
  });

  it('honours a custom maximum with FIFO eviction', () => {
    const seen = new SeenEventIds(2);
    seen.add('a');
    seen.add('b');
    expect(seen.has('a')).toBe(true);
    expect(seen.has('b')).toBe(true);

    seen.add('c');
    expect(seen.has('a')).toBe(false);
    expect(seen.has('b')).toBe(true);
    expect(seen.has('c')).toBe(true);
  });

  it('does not evict or reorder when an existing id is added again', () => {
    const seen = new SeenEventIds(2);
    seen.add('a');
    seen.add('b');
    seen.add('a');
    expect(seen.has('a')).toBe(true);
    expect(seen.has('b')).toBe(true);

    seen.add('c');
    expect(seen.has('a')).toBe(false);
    expect(seen.has('b')).toBe(true);
    expect(seen.has('c')).toBe(true);
  });

  it('reports an unknown id as not seen', () => {
    const seen = new SeenEventIds();
    expect(seen.has('never-added')).toBe(false);
  });
});

describe('invalidateMappedKeys', () => {
  it('calls invalidateQueries once per mapped key', () => {
    const invalidateQueries = vi.fn();
    const queryClient: Invalidator = { invalidateQueries };

    invalidateMappedKeys(queryClient, [['orderStatus', 'po-1'], ['orderPlans'], ['orderPlan', 'plan-po-1']]);

    expect(invalidateQueries).toHaveBeenCalledTimes(3);
    expect(invalidateQueries).toHaveBeenNthCalledWith(1, { queryKey: ['orderStatus', 'po-1'] });
    expect(invalidateQueries).toHaveBeenNthCalledWith(2, { queryKey: ['orderPlans'] });
    expect(invalidateQueries).toHaveBeenNthCalledWith(3, { queryKey: ['orderPlan', 'plan-po-1'] });
  });

  it('does nothing for an empty key list', () => {
    const invalidateQueries = vi.fn();
    invalidateMappedKeys({ invalidateQueries }, []);
    expect(invalidateQueries).not.toHaveBeenCalled();
  });
});

describe('applyLiveEvent (threat-model T5, T6, D1)', () => {
  it('applies a new event once, invalidating each mapped key', () => {
    const invalidateQueries = vi.fn();
    const queryClient: Invalidator = { invalidateQueries };
    const seen = new SeenEventIds();
    const mapKeys = vi.fn(() => [['orderStatus', 'po-1'], ['orderPlans', 'order', 'po-1']]);

    const result = applyLiveEvent(event(), queryClient, { seen, mapKeys });

    expect(result).toBe('applied');
    expect(mapKeys).toHaveBeenCalledTimes(1);
    expect(invalidateQueries).toHaveBeenCalledTimes(2);
    expect(invalidateQueries).toHaveBeenNthCalledWith(1, { queryKey: ['orderStatus', 'po-1'] });
    expect(invalidateQueries).toHaveBeenNthCalledWith(2, { queryKey: ['orderPlans', 'order', 'po-1'] });
  });

  it('returns duplicate for a repeated event id and maps or invalidates nothing', () => {
    const invalidateQueries = vi.fn();
    const queryClient: Invalidator = { invalidateQueries };
    const seen = new SeenEventIds();
    const mapKeys = vi.fn(() => [['orderStatus', 'po-1']]);

    expect(applyLiveEvent(event(), queryClient, { seen, mapKeys })).toBe('applied');
    expect(invalidateQueries).toHaveBeenCalledTimes(1);

    const second = applyLiveEvent(event(), queryClient, { seen, mapKeys });

    expect(second).toBe('duplicate');
    expect(mapKeys).toHaveBeenCalledTimes(1);
    expect(invalidateQueries).toHaveBeenCalledTimes(1);
  });

  it('ignores an event without an id: not deduped and no invalidation', () => {
    const invalidateQueries = vi.fn();
    const queryClient: Invalidator = { invalidateQueries };
    const seen = new SeenEventIds();
    const mapKeys = vi.fn(() => [['orderStatus', 'po-1']]);
    const idless = event({ id: undefined });

    expect(applyLiveEvent(idless, queryClient, { seen, mapKeys })).toBe('ignored');
    expect(mapKeys).not.toHaveBeenCalled();
    expect(invalidateQueries).not.toHaveBeenCalled();

    // No id is not stored, so a second id-less event is ignored again, not a duplicate.
    expect(applyLiveEvent(idless, queryClient, { seen, mapKeys })).toBe('ignored');
    expect(invalidateQueries).not.toHaveBeenCalled();
  });

  it('treats an empty-string id as no id', () => {
    const invalidateQueries = vi.fn();
    const queryClient: Invalidator = { invalidateQueries };
    const seen = new SeenEventIds();
    const mapKeys = vi.fn(() => [['orderStatus', 'po-1']]);

    expect(applyLiveEvent(event({ id: '' }), queryClient, { seen, mapKeys })).toBe('ignored');
    expect(invalidateQueries).not.toHaveBeenCalled();
  });
});
