/**
 * TMF error parsing — every failure path carries the TMF `Error` schema
 * (code + reason non-empty). The UI renders the server's message verbatim
 * (design › UI: the catch-all rejection scenario is the SERVER message, not a
 * client-side rule); the API is the enforcement.
 */
import type { components as PcComponents } from '@galaxy/api-clients/generated/product-catalog';

export type TmfError = PcComponents['schemas']['Error'];

export interface ParsedTmfError {
  status: number;
  code: string;
  reason: string;
  message: string;
  correlationId: string | null;
}

export function parseTmfError(status: number, body: unknown, correlationIdHeader: string | null): ParsedTmfError {
  const err = (body ?? {}) as Partial<TmfError>;
  return {
    status,
    code: typeof err.code === 'string' ? err.code : 'Unknown',
    reason: typeof err.reason === 'string' ? err.reason : 'unknownError',
    message: typeof err.message === 'string' && err.message.length > 0 ? err.message : `Request failed (${status}).`,
    correlationId: correlationIdHeader,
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

  /** Access-refused rendering (Cedar deny on a mutation). */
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
