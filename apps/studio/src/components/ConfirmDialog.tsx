/**
 * ConfirmDialog — local confirmation dialog built on the delivered `Modal`
 * (design › UI › Dialog focus return; A11Y-1). It replaces the delivered
 * `ConfirmAction` for the admin activate/deactivate confirmations because the
 * delivered `ConfirmAction` owns its trigger and open state internally, so the
 * screen cannot restore focus to the trigger on close. The screen renders the
 * trigger button and owns `open`/`onOpenChange`; the same copy, labels,
 * destructive styling, test ids and onConfirm semantics are kept.
 *
 * - `onConfirm` is awaited, then `onOpenChange(false)` is called on resolve
 *   (matching the delivered `ConfirmAction`); if `onConfirm` throws the error
 *   message renders in a `role="alert"` line `${dialogTestId}-error` and the
 *   dialog stays open.
 * - The Cancel button `${dialogTestId}-cancel` calls `onOpenChange(false)` and
 *   is disabled while busy; the confirm button `confirmTestId` shows
 *   `confirmLabel` (`Working…` while busy) with destructive styling when
 *   `destructive` is set.
 */
import { useState, type ReactNode } from 'react';
import { Modal } from '@galaxy/ui-kit';

export interface ConfirmDialogProps {
  /** Controlled open state. */
  open: boolean;
  /** Called with the next open state (Cancel, Escape, overlay). */
  onOpenChange: (next: boolean) => void;
  /** Dialog title (rendered as the accessible name). */
  title: string;
  /** Dialog description (accessible description). */
  description: ReactNode;
  /** Confirm button label. */
  confirmLabel: string;
  /** Destructive styling for the confirm button. */
  destructive?: boolean;
  /** Dialog surface test hook. */
  dialogTestId: string;
  /** Confirm button test hook. */
  confirmTestId: string;
  /** Async confirm handler; the dialog closes on resolve. */
  onConfirm: () => Promise<void> | void;
}

const SECONDARY_BUTTON_CLASS =
  'rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const PRIMARY_BUTTON_CLASS =
  'rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const DESTRUCTIVE_BUTTON_CLASS =
  'rounded-md bg-danger px-3 py-1.5 text-sm font-medium text-white hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-danger';

export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel,
  destructive = false,
  dialogTestId,
  confirmTestId,
  onConfirm,
}: ConfirmDialogProps) {
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  async function handleConfirm() {
    if (busy) return;
    setBusy(true);
    setFailure(null);
    try {
      await onConfirm();
      onOpenChange(false);
    } catch (err) {
      setFailure(err instanceof Error ? err.message : 'The action failed.');
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal
      open={open}
      onOpenChange={(next) => {
        if (busy) return;
        if (!next) setFailure(null);
        onOpenChange(next);
      }}
      title={title}
      description={description}
      testId={dialogTestId}
    >
      {failure ? (
        <p role="alert" data-testid={`${dialogTestId}-error`} className="mb-3 text-sm text-danger">
          {failure}
        </p>
      ) : null}
      <div className="flex justify-end gap-2">
        <button
          type="button"
          data-testid={`${dialogTestId}-cancel`}
          disabled={busy}
          onClick={() => onOpenChange(false)}
          className={SECONDARY_BUTTON_CLASS}
        >
          Cancel
        </button>
        <button
          type="button"
          data-testid={confirmTestId}
          disabled={busy}
          onClick={() => {
            void handleConfirm();
          }}
          className={destructive ? DESTRUCTIVE_BUTTON_CLASS : PRIMARY_BUTTON_CLASS}
        >
          {busy ? 'Working…' : confirmLabel}
        </button>
      </div>
    </Modal>
  );
}
