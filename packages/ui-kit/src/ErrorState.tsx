/**
 * ErrorState — error views carry retry and the correlation id
 * (galaxy-ui skill: "error with retry and correlation id").
 */
export interface ErrorStateProps {
  error: Error | { message?: string } | null;
  onRetry?: () => void;
  correlationId?: string | null;
  title?: string;
  testId?: string;
}

export function ErrorState({ error, onRetry, correlationId, title = 'Something went wrong', testId = 'error-state' }: ErrorStateProps) {
  const message = error && 'message' in error && error.message ? error.message : 'An unexpected error occurred.';
  return (
    <div
      data-testid={testId}
      role="alert"
      className="flex flex-col items-start gap-3 rounded-lg border border-danger/40 bg-danger-bg px-5 py-4"
    >
      <div className="flex items-start gap-2">
        <svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true" className="mt-0.5 shrink-0 text-danger">
          <path d="M10 3 18 17H2Z" fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" />
          <path d="M10 8.5v3.2M10 14.2v0.2" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
        </svg>
        <div>
          <p className="text-sm font-semibold text-foreground">{title}</p>
          <p className="text-sm text-muted-foreground">{message}</p>
          {correlationId ? (
            <p className="mt-1 text-xs text-muted-foreground">
              Correlation id: <code data-testid="error-correlation-id">{correlationId}</code>
            </p>
          ) : null}
        </div>
      </div>
      {onRetry ? (
        <button
          type="button"
          data-testid="error-retry"
          onClick={onRetry}
          className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
        >
          Retry
        </button>
      ) : null}
    </div>
  );
}