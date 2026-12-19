/**
 * TMF error parsing — every failure path carries the TMF `Error` schema
 * (code + reason non-empty); gate refusals extend it with `openItems[]`
 * (`GateConflictError`). The UI renders these; the API is the enforcement.
 */
import type { components } from '@galaxy/api-clients/generated/project-management';

export type TmfError = components['schemas']['Error'];
export type GateConflictError = components['schemas']['GateConflictError'];
export type OpenChecklistItem = components['schemas']['OpenChecklistItem'];

export interface ParsedTmfError {
  status: number;
  code: string;
  reason: string;
  message: string;
  correlationId: string | null;
  /** Present on gate refusals (409 OpenMandatoryChecklistItems / OpenMandatoryClosureItems). */
  openItems: OpenChecklistItem[];
}

export function parseTmfError(status: number, body: unknown, correlationIdHeader: string | null): ParsedTmfError {
  const err = (body ?? {}) as Partial<TmfError>;
  return {
    status,
    code: typeof err.code === 'string' ? err.code : 'Unknown',
    reason: typeof err.reason === 'string' ? err.reason : 'unknownError',
    message: typeof err.message === 'string' && err.message.length > 0 ? err.message : `Request failed (${status}).`,
    correlationId: correlationIdHeader,
    openItems: Array.isArray((err as GateConflictError).openItems) ? (err as GateConflictError).openItems! : [],
  };
}

/** An error the UI can render: TMF-shaped when the API sent one, generic otherwise. */
export class ApiError extends Error {
  readonly parsed: ParsedTmfError;

  constructor(parsed: ParsedTmfError) {
    super(parsed.message);
    this.name = 'ApiError';
    this.parsed = parsed;
  }

  get status(): number {
    return this.parsed.status;
  }

  get reason(): string {
    return this.parsed.reason;
  }

  get openItems(): OpenChecklistItem[] {
    return this.parsed.openItems;
  }

  /** Access-refused rendering (spec: read-only direct attempt, out-of-scope PGM action). */
  get isAccessRefused(): boolean {
    return this.parsed.status === 403;
  }
}

/** Human message for any thrown error — TMF message when available. */
export function errorMessage(err: unknown): string {
  if (err instanceof ApiError) return err.parsed.message;
  if (err instanceof Error) return err.message;
  return 'An unexpected error occurred.';
}