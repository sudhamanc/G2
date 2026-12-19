/**
 * ConfirmAction — a button that opens an accessible confirmation dialog
 * (Radix Dialog: focus trap, Escape, aria). Optional mandatory free-text
 * reason (bypass carries a mandatory reason — design › UI). The confirm
 * action stays disabled until a required reason is non-empty.
 */
import { useState, type ReactNode } from 'react';
import * as Dialog from '@radix-ui/react-dialog';

export interface ConfirmActionProps {
  /** Trigger button label. */
  label: string;
  /** Dialog title. */
  title: string;
  /** Dialog body. */
  description?: ReactNode;
  /** Confirm button label; defaults to "Confirm". */
  confirmLabel?: string;
  /** Async confirm handler; receives the reason (trimmed) when `requireReason`; the dialog closes on resolve, stays open on throw. */
  onConfirm: (reason: string) => Promise<void> | void;
  /** When true, a mandatory reason field gates the confirm button. */
  requireReason?: boolean;
  reasonLabel?: string;
  /** Disable the trigger (e.g. read-only mode hides it entirely upstream). */
  disabled?: boolean;
  /** Stable test hooks: `{triggerTestId}`, `{dialogTestId}`, `{confirmTestId}`, `{reasonTestId}`. */
  triggerTestId?: string;
  dialogTestId?: string;
  confirmTestId?: string;
  reasonTestId?: string;
  /** Destructive styling (bypass, close). */
  destructive?: boolean;
}

export function ConfirmAction({
  label,
  title,
  description,
  confirmLabel = 'Confirm',
  onConfirm,
  requireReason = false,
  reasonLabel = 'Reason',
  disabled = false,
  triggerTestId = 'confirm-trigger',
  dialogTestId = 'confirm-dialog',
  confirmTestId = 'confirm-action-confirm',
  reasonTestId = 'confirm-action-reason',
  destructive = false,
}: ConfirmActionProps) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  const reasonSatisfied = !requireReason || reason.trim().length > 0;

  async function handleConfirm() {
    if (!reasonSatisfied || busy) return;
    setBusy(true);
    setFailure(null);
    try {
      await onConfirm(reason.trim());
      setOpen(false);
      setReason('');
    } catch (err) {
      setFailure(err instanceof Error ? err.message : 'The action failed.');
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <button
        type="button"
        data-testid={triggerTestId}
        disabled={disabled}
        onClick={() => setOpen(true)}
        className={
          destructive
            ? 'rounded-md border border-danger/50 px-3 py-1.5 text-sm font-medium text-danger hover:bg-danger-bg disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-danger'
            : 'rounded-md border border-border bg-card px-3 py-1.5 text-sm font-medium text-foreground hover:bg-muted disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary'
        }
      >
        {label}
      </button>
      <Dialog.Root open={open} onOpenChange={(next) => { setOpen(next); if (!next) { setReason(''); setFailure(null); } }}>
        <Dialog.Portal>
          <Dialog.Overlay className="fixed inset-0 bg-black/40" />
          <Dialog.Content
            data-testid={dialogTestId}
            className="fixed left-1/2 top-1/2 z-50 w-full max-w-md -translate-x-1/2 -translate-y-1/2 rounded-lg border border-border bg-card p-5 shadow-lg"
            aria-describedby={`${dialogTestId}-desc`}
          >
            <Dialog.Title className="text-base font-semibold text-foreground">{title}</Dialog.Title>
            <Dialog.Description asChild>
              <div id={`${dialogTestId}-desc`} className="mt-2 text-sm text-muted-foreground">
                {description ?? <span>Are you sure?</span>}
              </div>
            </Dialog.Description>
            {requireReason ? (
              <label className="mt-3 block text-sm">
                <span className="font-medium text-foreground">{reasonLabel}</span>
                <textarea
                  data-testid={reasonTestId}
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                  rows={3}
                  className="mt-1 w-full rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground"
                  required
                />
              </label>
            ) : null}
            {failure ? (
              <p role="alert" data-testid={`${dialogTestId}-error`} className="mt-3 text-sm text-danger">
                {failure}
              </p>
            ) : null}
            <div className="mt-4 flex justify-end gap-2">
              <Dialog.Close asChild>
                <button
                  type="button"
                  data-testid={`${dialogTestId}-cancel`}
                  className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
                >
                  Cancel
                </button>
              </Dialog.Close>
              <button
                type="button"
                data-testid={confirmTestId}
                disabled={!reasonSatisfied || busy}
                onClick={handleConfirm}
                className={
                  destructive
                    ? 'rounded-md bg-danger px-3 py-1.5 text-sm font-medium text-white hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-danger'
                    : 'rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary'
                }
              >
                {busy ? 'Working…' : confirmLabel}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </>
  );
}