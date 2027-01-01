/**
 * RefusalBanner — the local `role="alert"` banner for a 400/409 command
 * refusal (design › UI › File inventory, › Rendering conventions, › Error
 * model; VS-5). It renders exactly the server `reason`, `message` and
 * `correlationId` it is given as React text children (never raw HTML) and
 * hard-codes no refusal text.
 */
export interface RefusalBannerProps {
  /** Test-id prefix for the banner and its children (`<prefix>`, `-reason`, `-message`, `-correlation-id`). */
  prefix: string;
  /** Server TMF error `reason`, rendered verbatim. */
  reason: string;
  /** Server TMF error `message`, rendered verbatim. */
  message: string;
  /** Response correlation id; `null` renders no correlation-id line. */
  correlationId: string | null;
}

export function RefusalBanner({ prefix, reason, message, correlationId }: RefusalBannerProps) {
  return (
    <div
      role="alert"
      data-testid={prefix}
      className="flex flex-col gap-1 rounded-md border border-danger/40 bg-danger-bg px-3 py-2 text-sm text-foreground"
    >
      <p className="text-sm font-medium">
        Reason: <code data-testid={`${prefix}-reason`}>{reason}</code>
      </p>
      <p data-testid={`${prefix}-message`} className="text-sm text-muted-foreground">
        {message}
      </p>
      {correlationId ? (
        <p className="text-xs text-muted-foreground">
          Correlation id: <code data-testid={`${prefix}-correlation-id`}>{correlationId}</code>
        </p>
      ) : null}
    </div>
  );
}
