/**
 * RefusalNotice — renders a refused assignment command's TMF error.
 *
 * Shows the API's message (which names the target and the failing condition),
 * the machine reason code and the correlation id — never a bare status. A 403
 * (Cedar deny) renders as the access-refused variant with the reason and the
 * correlation id. Every server value is a React text node; never interpreted
 * as HTML (threat-model B11).
 */
import { toRefusal } from '@/lib/api/errors';

export interface RefusalNoticeProps {
  /** The refused command's error (an `ApiError`, a parsed TMF error or any thrown error). */
  error: unknown;
  /** Root test hook; defaults to `refusal-notice`. */
  testId?: string;
}

export function RefusalNotice({ error, testId = 'refusal-notice' }: RefusalNoticeProps) {
  const refusal = toRefusal(error);
  if (!refusal) return null;
  return (
    <div
      data-testid={testId}
      data-variant={refusal.accessRefused ? 'access-refused' : 'refusal'}
      role="alert"
      className="flex flex-col items-start gap-2 rounded-lg border border-danger/40 bg-danger-bg px-4 py-3"
    >
      <div className="flex items-start gap-2">
        <svg
          viewBox="0 0 20 20"
          width="18"
          height="18"
          aria-hidden="true"
          className="mt-0.5 shrink-0 text-danger"
        >
          <path
            d="M10 3 18 17H2Z"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinejoin="round"
          />
          <path d="M10 8.5v3.2M10 14.2v0.2" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
        </svg>
        <div>
          <p className="text-sm font-semibold text-foreground">
            {refusal.accessRefused ? 'Access refused' : 'Action refused'}
          </p>
          <p data-testid="refusal-message" className="text-sm text-muted-foreground">
            {refusal.message}
          </p>
          {refusal.reason ? (
            <p className="mt-1 text-xs text-muted-foreground">
              Reason: <code data-testid="refusal-reason">{refusal.reason}</code>
            </p>
          ) : null}
          {refusal.correlationId ? (
            <p className="mt-1 text-xs text-muted-foreground">
              Correlation id: <code data-testid="refusal-correlation-id">{refusal.correlationId}</code>
            </p>
          ) : null}
        </div>
      </div>
    </div>
  );
}
