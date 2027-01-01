/**
 * DeadLetterScreen — Studio `/operations/dead-letter` (task 1.3; design › UI ›
 * Routes and screens / States and data-testid conventions / Event-type parsing
 * and body rendering / Queries; threat-model S4, T3, T4, I1, I10, V-7, ADV-2
 * m-5308).
 *
 * - Role-gated (`EVENT_OPERATOR_ROLES` = `eventOperator`, `admin`): a caller
 *   without either role sees the shared `AccessRefused` naming the roles and
 *   the gated content never mounts, so zero dead-letter reads are issued.
 * - Inside the gate `configured = useApi().eventHub !== null`; when the
 *   event-hub address is unconfigured the view renders only the
 *   `dead-letter-not-configured` notice (no list, no empty state, no request).
 * - Otherwise the list `DataTable` reads `GET /deadLetter` (`limit: 100`) and
 *   the optional detail section reads `GET /deadLetter/{id}` with the search
 *   `messageId` trimmed and passed only as the generated client's
 *   `params.path.id` — no hand-built URL, no interpolation.
 * - State precedence: role gate → not configured → loading → 403
 *   `AccessRefused` (reason + correlation id, no data) → detail 404
 *   `dead-letter-not-found` naming the id → `ErrorState` (correlation id and
 *   Retry refetching every failed query; network text `Could not reach the
 *   API.` without a correlation id) → empty (`dead-letter-empty`) → list and
 *   detail.
 * - The detail body is a React text node in `<pre data-testid=
 *   "dead-letter-detail-body">` (`JSON.stringify(body ?? null, null, 2)`), never
 *   `dangerouslySetInnerHTML`; no URL or link is derived from the body.
 * - Redrive runs through `ConfirmAction`: one `Idempotency-Key` per dialog
 *   instance (kept for a resubmission after a refusal or network failure and
 *   rotated after a successful settle), no request body, no optimistic row
 *   removal. The result banner reports the returned result; a 403/404/5xx
 *   refusal or a network failure renders the `role="alert"` refusal banner with
 *   the TMF reason, message and correlation id (network: message only). The
 *   list is refreshed after every settle through the hook's `onSettled`
 *   invalidation, and the banner state lives here so it survives a refresh
 *   that empties the list.
 *
 * All server text is rendered as React text nodes (no `dangerouslySetInnerHTML`).
 */
import { useState, type ReactNode } from 'react';
import {
  Link,
  useNavigate,
  useSearch,
  type AnyRouter,
  type LinkOptions,
  type NavigateOptions,
} from '@tanstack/react-router';
import {
  AccessRefused,
  ConfirmAction,
  DataTable,
  EmptyState,
  ErrorState,
  Skeleton,
  type ColumnDef,
} from '@galaxy/ui-kit';
import { RoleGate } from '@/components/RoleGate';
import { idempotencyKey, useApi } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import { EVENT_OPERATOR_ROLES } from '@/lib/roles';
import { deadLetterBodyText, deadLetterEventType, UNKNOWN_EVENT_TYPE } from './deadLetterFormat';
import {
  useDeadLetterDetail,
  useDeadLetterList,
  useRedriveDeadLetter,
  type DeadLetterMessageProjection,
  type RedriveResult,
} from './deadLetterQueries';

const DEAD_LETTER_PATH = '/operations/dead-letter';
const NO_VALUE = '—';
const NETWORK_ERROR_MESSAGE = 'Could not reach the API.';
const NOT_CONFIGURED_MESSAGE =
  'The dead-letter view is not configured — set VITE_EVENT_HUB_API_BASE_URL for this app.';
const QUEUE_REFUSED_MESSAGE = 'You do not have permission to view the dead-letter queue.';
const DETAIL_REFUSED_MESSAGE = 'You do not have permission to view this dead-lettered message.';

/**
 * The `/operations/dead-letter` route is registered in task 1.4. Until the
 * route exists in the shared route tree, the link and navigation options are
 * typed against `AnyRouter` so this screen compiles ahead of that wiring;
 * navigation still goes through the router's route path and search, never a
 * hand-built URL.
 */
function inspectLinkOptions(messageId: string): LinkOptions<AnyRouter> {
  return { to: DEAD_LETTER_PATH, search: { messageId } };
}

function closeDetailNavigateOptions(): NavigateOptions<AnyRouter> {
  return { to: DEAD_LETTER_PATH, search: {} };
}

/** Receive count rendered verbatim; a missing optional count renders "—". */
function receiveCountLabel(count: number | undefined): string {
  return count != null ? String(count) : NO_VALUE;
}

/** The success banner text built from the returned `RedriveResult`. */
function redriveStatusText(result: RedriveResult): string {
  const event = result.eventId ? ` (event ${result.eventId})` : '';
  return `Redriven message ${result.messageId} to ${result.consumerId}${event} at ${result.redrivenAt}.`;
}

interface RedriveErrorState {
  reason: string | null;
  message: string;
  correlationId: string | null;
}

interface DeadLetterRedriveTriggerProps {
  messageId: string;
  /** Runs the confirmation with this dialog instance's Idempotency-Key. */
  onSubmit: (messageId: string, key: string) => Promise<void>;
}

/**
 * One redrive confirmation trigger. The `Idempotency-Key` belongs to the
 * dialog instance: a resubmission of the still-open dialog after a refusal or
 * network failure reuses the same key, and the key rotates once the
 * confirmation settles successfully (the dialog closes) so the next
 * confirmation is a new one.
 */
function DeadLetterRedriveTrigger({ messageId, onSubmit }: DeadLetterRedriveTriggerProps) {
  const [key, setKey] = useState(() => idempotencyKey());

  async function handleConfirm(): Promise<void> {
    const confirmationKey = key;
    // A thrown error keeps the dialog open (ConfirmAction shows its error) and
    // leaves the key untouched for the resubmission; a resolved confirmation
    // closes the dialog and rotates the key for the next one.
    await onSubmit(messageId, confirmationKey);
    setKey(idempotencyKey());
  }

  return (
    <ConfirmAction
      label="Redrive"
      title={`Redrive dead-lettered message "${messageId}"?`}
      description="Moves the message back to the consumer's queue. The action is audited with you as the operator."
      confirmLabel="Redrive message"
      triggerTestId={`dead-letter-redrive-${messageId}`}
      dialogTestId={`dead-letter-redrive-dialog-${messageId}`}
      confirmTestId={`dead-letter-redrive-confirm-${messageId}`}
      onConfirm={handleConfirm}
    />
  );
}

interface DeadLetterRedriveBannerProps {
  error: RedriveErrorState | null;
  status: string | null;
}

/** The `dead-letter-redrive-error` alert and `dead-letter-redrive-status` banners. */
function DeadLetterRedriveBanner({ error, status }: DeadLetterRedriveBannerProps) {
  return (
    <>
      {error ? (
        <div
          role="alert"
          data-testid="dead-letter-redrive-error"
          className="flex items-start gap-2 rounded-lg border border-danger/40 bg-danger-bg px-5 py-4"
        >
          <svg
            viewBox="0 0 20 20"
            width="18"
            height="18"
            aria-hidden="true"
            className="mt-0.5 shrink-0 text-danger"
          >
            <path d="M10 3 18 17H2Z" fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" />
            <path d="M10 8.5v3.2M10 14.2v0.2" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
          </svg>
          <div className="flex flex-col gap-1">
            <p className="text-sm font-semibold text-foreground">Redrive failed</p>
            {error.reason ? (
              <p className="text-sm text-foreground">
                Reason: <span data-testid="dead-letter-redrive-error-reason">{error.reason}</span>
              </p>
            ) : null}
            <p data-testid="dead-letter-redrive-error-message" className="text-sm text-muted-foreground">
              {error.message}
            </p>
            {error.correlationId ? (
              <p className="text-xs text-muted-foreground">
                Correlation id:{' '}
                <code data-testid="dead-letter-redrive-error-correlation-id">{error.correlationId}</code>
              </p>
            ) : null}
          </div>
        </div>
      ) : null}

      {status ? (
        <p
          role="status"
          data-testid="dead-letter-redrive-status"
          className="rounded-md border border-border bg-muted/60 px-4 py-2 text-sm text-foreground"
        >
          {status}
        </p>
      ) : null}
    </>
  );
}

function DeadLetterScreenContent() {
  const { eventHub } = useApi();
  const configured = eventHub !== null;
  const search = useSearch({ strict: false }) as unknown as Record<string, unknown>;
  const messageId = typeof search.messageId === 'string' ? search.messageId.trim() : '';
  const navigate = useNavigate();

  // Hooks stay unconditional; they are disabled while unconfigured (zero reads).
  const list = useDeadLetterList(configured);
  const detail = useDeadLetterDetail(messageId, configured);
  const redrive = useRedriveDeadLetter();
  const [redriveError, setRedriveError] = useState<RedriveErrorState | null>(null);
  const [redriveStatus, setRedriveStatus] = useState<string | null>(null);

  const rows = list.data ?? [];

  // Error precedence (design › UI › States and data-testid conventions): any
  // 403 wins as access refused with no data; then a detail 404 not-found;
  // then the first non-403 failure as the retryable error state.
  const listRefusal = list.error instanceof ApiError && list.error.isAccessRefused ? list.error : null;
  const detailRefusal = detail.error instanceof ApiError && detail.error.isAccessRefused ? detail.error : null;
  const refusal = listRefusal ?? detailRefusal;
  const listFailure = list.error && !listRefusal ? list.error : null;
  const detailFailure = detail.error && !detailRefusal ? detail.error : null;
  const failure = listFailure ?? detailFailure;
  const failureCorrelationId = failure instanceof ApiError ? failure.parsed.correlationId : null;
  const displayError: Error | null =
    failure === null ? null : failure instanceof ApiError ? failure : new Error(NETWORK_ERROR_MESSAGE);
  // The detail hook resolves a 404 to `data: null`; that is the not-found state.
  const detailNotFound = messageId.length > 0 && detail.isSuccess && detail.data === null;

  async function runRedrive(id: string, key: string): Promise<void> {
    setRedriveError(null);
    setRedriveStatus(null);
    try {
      const result = await redrive.mutateAsync({ messageId: id, key });
      setRedriveError(null);
      setRedriveStatus(redriveStatusText(result));
    } catch (error) {
      setRedriveStatus(null);
      if (error instanceof ApiError) {
        setRedriveError({
          reason: error.reason,
          message: error.parsed.message,
          correlationId: error.parsed.correlationId,
        });
        // Rethrow so ConfirmAction keeps this dialog open with its error and
        // the dialog's key is reused on a resubmission.
        throw error;
      }
      const networkError = new Error(NETWORK_ERROR_MESSAGE);
      setRedriveError({ reason: null, message: NETWORK_ERROR_MESSAGE, correlationId: null });
      throw networkError;
    }
  }

  function retry(): void {
    if (list.isError) void list.refetch();
    if (detail.isError) void detail.refetch();
  }

  function closeDetail(): void {
    void navigate(closeDetailNavigateOptions());
  }

  const columns: ColumnDef<DeadLetterMessageProjection>[] = [
    {
      header: 'Consumer',
      cellTestId: 'dead-letter-consumer',
      render: (message) => message.consumerId,
    },
    {
      header: 'Message id',
      cellTestId: 'dead-letter-message-id',
      render: (message) => message.messageId,
    },
    {
      header: 'Receive count',
      cellTestId: 'dead-letter-receive-count',
      align: 'end',
      render: (message) => receiveCountLabel(message.approximateReceiveCount),
    },
    {
      header: 'Event type',
      cellTestId: 'dead-letter-event-type',
      render: (message) => deadLetterEventType(message.body) ?? UNKNOWN_EVENT_TYPE,
    },
    {
      header: 'Actions',
      render: (message) => (
        <div className="flex flex-wrap items-center gap-2">
          <Link
            {...inspectLinkOptions(message.messageId)}
            data-testid={`dead-letter-open-${message.messageId}`}
            className="rounded-md border border-border bg-card px-3 py-1.5 text-sm font-medium text-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          >
            Inspect
          </Link>
          <DeadLetterRedriveTrigger messageId={message.messageId} onSubmit={runRedrive} />
        </div>
      ),
    },
  ];

  const footer =
    list.totalCount !== null && list.totalCount > rows.length ? (
      <p data-testid="dead-letter-footer" className="text-xs text-muted-foreground">
        Showing the first 100 of {list.totalCount} dead-lettered messages.
      </p>
    ) : null;

  let content: ReactNode;
  if (!configured) {
    content = (
      <p
        role="status"
        data-testid="dead-letter-not-configured"
        className="rounded-md border border-border bg-muted/60 px-4 py-3 text-sm text-foreground"
      >
        {NOT_CONFIGURED_MESSAGE}
      </p>
    );
  } else if (list.isPending) {
    content = (
      <div data-testid="dead-letter-loading" role="status" aria-label="Loading">
        <Skeleton className="h-9 w-full" />
        <Skeleton className="mt-2 h-9 w-full" />
        <Skeleton className="mt-2 h-9 w-2/3" />
      </div>
    );
  } else if (refusal) {
    content = (
      <AccessRefused
        message={listRefusal ? QUEUE_REFUSED_MESSAGE : DETAIL_REFUSED_MESSAGE}
        reason={refusal.reason}
        correlationId={refusal.parsed.correlationId}
      />
    );
  } else if (detailNotFound) {
    content = (
      <EmptyState
        testId="dead-letter-not-found"
        title="Dead-lettered message not found"
        description={`Dead-lettered message ${messageId} was not found.`}
      />
    );
  } else if (failure) {
    content = <ErrorState error={displayError} onRetry={retry} correlationId={failureCorrelationId} />;
  } else if (rows.length === 0) {
    content = (
      <EmptyState
        testId="dead-letter-empty"
        title="No dead-lettered messages"
        description="Nothing is waiting in any active consumer's dead-letter queue."
      />
    );
  } else {
    content = (
      <>
        <DataTable
          caption="Dead-lettered messages"
          columns={columns}
          rows={[...rows]}
          rowKey={(message) => message.messageId}
          rowTestId="dead-letter-row"
          footer={footer}
        />
        {messageId.length > 0 ? (
          <section
            aria-labelledby="dead-letter-detail-heading"
            data-testid="dead-letter-detail"
            className="flex flex-col gap-3 rounded-lg border border-border bg-card px-4 py-4"
          >
            <h3 id="dead-letter-detail-heading" className="text-sm font-semibold text-foreground">
              Dead-lettered message
            </h3>
            {detail.isPending ? (
              <div data-testid="dead-letter-detail-loading" role="status" aria-label="Loading message">
                <Skeleton className="h-6 w-1/2" />
                <Skeleton className="mt-2 h-24 w-full" />
              </div>
            ) : detail.data ? (
              <>
                <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-sm">
                  <div className="flex flex-col gap-0.5">
                    <dt className="text-xs text-muted-foreground">Consumer</dt>
                    <dd data-testid="dead-letter-detail-consumer" className="text-foreground">
                      {detail.data.consumerId}
                    </dd>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <dt className="text-xs text-muted-foreground">Message id</dt>
                    <dd data-testid="dead-letter-detail-message-id" className="text-foreground">
                      {detail.data.messageId}
                    </dd>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <dt className="text-xs text-muted-foreground">Receive count</dt>
                    <dd
                      data-testid="dead-letter-detail-receive-count"
                      className="text-foreground tabular-nums"
                    >
                      {receiveCountLabel(detail.data.approximateReceiveCount)}
                    </dd>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <dt className="text-xs text-muted-foreground">Event type</dt>
                    <dd data-testid="dead-letter-detail-event-type" className="text-foreground">
                      {deadLetterEventType(detail.data.body) ?? UNKNOWN_EVENT_TYPE}
                    </dd>
                  </div>
                </dl>
                {/* Untrusted text body rendered as a React text node — never as markup. */}
                <pre
                  data-testid="dead-letter-detail-body"
                  className="max-h-96 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-muted/60 p-3 text-xs text-foreground"
                >
                  {deadLetterBodyText(detail.data.body)}
                </pre>
                <div>
                  <button
                    type="button"
                    data-testid="dead-letter-detail-close"
                    onClick={closeDetail}
                    className="rounded-md border border-border px-3 py-1.5 text-sm font-medium text-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
                  >
                    Close
                  </button>
                </div>
              </>
            ) : null}
          </section>
        ) : null}
      </>
    );
  }

  return (
    <div data-testid="dead-letter-screen" className="flex flex-col gap-4">
      <div>
        <h2 className="text-base font-semibold text-foreground">Dead-letter queue</h2>
        <p className="text-sm text-muted-foreground">
          Dead-lettered messages of the active event-hub consumer registrations, read from the event
          hub's dead-letter interface. Data refreshes on the 30-second fallback poll.
        </p>
      </div>

      <DeadLetterRedriveBanner error={redriveError} status={redriveStatus} />

      {content}
    </div>
  );
}

export function DeadLetterScreen() {
  return (
    <RoleGate roles={EVENT_OPERATOR_ROLES}>
      <DeadLetterScreenContent />
    </RoleGate>
  );
}
