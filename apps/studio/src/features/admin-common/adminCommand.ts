/**
 * Command idempotency lifecycle types and error classification (design › UI ›
 * Command idempotency lifecycle, Decision D5; threat-model T6/D3, I7).
 *
 * One `Idempotency-Key` is minted per submission with `idempotencyKey()` and
 * kept with the form/confirmation state as a `PendingCommand`, reused on every
 * retry of the same submission; an edited submission is a new submission with
 * a new key. Keys are never logged or persisted.
 */
import { ApiError } from '@/lib/api/errors';

export interface PendingCommand<TBody> {
  /** Minted once per submission with idempotencyKey(); reused on every retry. */
  readonly key: string;
  readonly kind: 'create' | 'update' | 'activate' | 'deactivate' | 'bind' | 'rebind';
  readonly targetId?: string;
  readonly body: TBody;
}

export type CommandOutcome = 'forbidden' | 'refusal' | 'retryable';

/**
 * 403 → forbidden; 400/409 → refusal; anything else (503/5xx, network failure,
 * non-JSON guard error) → retryable.
 */
export function classifyCommandError(error: unknown): CommandOutcome {
  if (error instanceof ApiError) {
    if (error.status === 403) return 'forbidden';
    if (error.status === 400 || error.status === 409) return 'refusal';
  }
  return 'retryable';
}
