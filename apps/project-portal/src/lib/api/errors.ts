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

/** Closure-gate 409 reasons (project-management contract 1.5.0). */
export const CLOSURE_GATE_REASONS = {
  noClosureChecklist: 'NoClosureChecklist',
  openMandatoryClosureItems: 'OpenMandatoryClosureItems',
  missingCustomerAcceptance: 'MissingCustomerAcceptance',
} as const;

/** How a gate refusal renders: named open items, missing acceptance, no closure checklist, or a plain message. */
export type GateRefusalKind = 'open-items' | 'missing-acceptance' | 'no-closure-checklist' | 'other';

/** Classify a refusal from its 409 `reason` (and `openItems[]` when present). */
export function gateRefusalKind(err: ParsedTmfError): GateRefusalKind {
  if (err.status === 409) {
    if (err.reason === CLOSURE_GATE_REASONS.missingCustomerAcceptance) return 'missing-acceptance';
    if (err.reason === CLOSURE_GATE_REASONS.noClosureChecklist) return 'no-closure-checklist';
    if (err.reason === CLOSURE_GATE_REASONS.openMandatoryClosureItems && err.openItems.length > 0) return 'open-items';
  }
  return err.openItems.length > 0 ? 'open-items' : 'other';
}

/** Plain wording for refusals a user can act on. Used only when the API sends no message. */
const REASON_MESSAGES: Record<string, string> = {
  InvalidTarget: "That user is not an active project manager for this project's customer.",
  AlreadyClaimed: 'Someone else has already claimed this project.',
  ProjectClosed: 'This project is closed, so its owner can no longer change.',
  Forbidden: 'Access denied by policy.',
  StateConflict: 'The assignment changed concurrently; please try again.',
  GroupOwnsProjects: 'This user group owns projects and cannot be deleted.',
};

function refusalMessage(status: number, err: Partial<TmfError>): string {
  // Prefer the API's message (it names the target and the failing condition);
  // a blank or absent message falls back to the reason wording.
  const message = typeof err.message === 'string' ? err.message.trim() : '';
  if (message.length > 0) return message;
  const reason = typeof err.reason === 'string' ? err.reason : '';
  const fallback = Object.hasOwn(REASON_MESSAGES, reason) ? REASON_MESSAGES[reason] : undefined;
  return fallback ?? (reason ? `Request failed (${status}: ${reason}).` : `Request failed (${status}).`);
}

export function parseTmfError(status: number, body: unknown, correlationIdHeader: string | null): ParsedTmfError {
  const err = (body ?? {}) as Partial<TmfError>;
  return {
    status,
    code: typeof err.code === 'string' ? err.code : 'Unknown',
    reason: typeof err.reason === 'string' ? err.reason : 'unknownError',
    message: refusalMessage(status, err),
    correlationId: correlationIdHeader,
    openItems: Array.isArray((err as GateConflictError).openItems) ? (err as GateConflictError).openItems! : [],
  };
}

/** A refusal normalized for rendering: status, message, reason and correlation id. */
export interface Refusal {
  status: number | null;
  message: string;
  reason: string | null;
  correlationId: string | null;
  /** True for a 403 (Cedar deny) — renders as the access-refused variant. */
  accessRefused: boolean;
}

/** Normalize any thrown command error into the fields a refusal notice renders. */
export function toRefusal(err: unknown): Refusal | null {
  if (err === null || err === undefined) return null;
  if (err instanceof ApiError) {
    const parsed = err.parsed;
    return {
      status: parsed.status,
      message: parsed.message,
      reason: parsed.reason,
      correlationId: parsed.correlationId,
      accessRefused: parsed.status === 403,
    };
  }
  if (err instanceof Error) {
    const message = err.message.trim().length > 0 ? err.message : 'An unexpected error occurred.';
    return { status: null, message, reason: null, correlationId: null, accessRefused: false };
  }
  if (typeof err === 'object') {
    const record = err as Record<string, unknown>;
    const numericStatus =
      typeof record.status === 'number'
        ? record.status
        : typeof record.status === 'string' && Number.isFinite(Number(record.status))
          ? Number(record.status)
          : null;
    const message =
      typeof record.message === 'string' && record.message.trim().length > 0
        ? record.message
        : 'An unexpected error occurred.';
    const reason = typeof record.reason === 'string' && record.reason.length > 0 ? record.reason : null;
    const correlationId =
      typeof record.correlationId === 'string' && record.correlationId.length > 0 ? record.correlationId : null;
    return { status: numericStatus, message, reason, correlationId, accessRefused: numericStatus === 403 };
  }
  const message = typeof err === 'string' && err.trim().length > 0 ? err : 'An unexpected error occurred.';
  return { status: null, message, reason: null, correlationId: null, accessRefused: false };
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

  /** Which refusal view to render, from the 409 reason/message (task 10.9). */
  get gateRefusal(): GateRefusalKind {
    return gateRefusalKind(this.parsed);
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