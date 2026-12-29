/**
 * AccessRefused — permission-denied state. Shows the refusal, an optional
 * message naming what is required, and the server's TMF reason and
 * correlation id when present (galaxy-ui skill; WCAG 2.2 AA role="alert").
 */
export interface AccessRefusedProps {
  /** Human-readable explanation; defaults to a generic refusal message. */
  message?: string;
  /** TMF error reason (for example `Forbidden`) from a server 403. */
  reason?: string | null;
  /** Response correlation id from a server 403. */
  correlationId?: string | null;
  /** Stable test hook; defaults to `access-refused`. */
  testId?: string;
}

export function AccessRefused({
  message = 'You do not have permission to view this content.',
  reason,
  correlationId,
  testId = 'access-refused',
}: AccessRefusedProps) {
  return (
    <div
      data-testid={testId}
      role="alert"
      className="flex flex-col items-start gap-3 rounded-lg border border-danger/40 bg-danger-bg px-5 py-4"
    >
      <div className="flex items-start gap-2">
        <svg
          viewBox="0 0 20 20"
          width="18"
          height="18"
          aria-hidden="true"
          className="mt-0.5 shrink-0 text-danger"
        >
          <path d="M5 5l10 10M15 5 5 15" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" />
        </svg>
        <div>
          <p className="text-sm font-semibold text-foreground">Access refused</p>
          <p data-testid="access-refused-message" className="text-sm text-muted-foreground">
            {message}
          </p>
          {reason ? (
            <p className="mt-1 text-xs text-muted-foreground">
              Reason: <code data-testid="access-refused-reason">{reason}</code>
            </p>
          ) : null}
          {correlationId ? (
            <p className="mt-1 text-xs text-muted-foreground">
              Correlation id: <code data-testid="access-refused-correlation-id">{correlationId}</code>
            </p>
          ) : null}
        </div>
      </div>
    </div>
  );
}
