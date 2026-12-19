/**
 * AssignDialog / TransferDialog — PGM/admin assignment actions with a target
 * user field. The API validates the target (active PM covering the project's
 * customer — TM-2) and the caller's scope (Cedar); a refusal surfaces the
 * API's TMF error as an access-refused / invalid-target message.
 */
import { useState, type ReactNode } from 'react';
import * as Dialog from '@radix-ui/react-dialog';
import { errorMessage } from '@/lib/api/errors';

export interface TargetOwnerDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description: ReactNode;
  confirmLabel: string;
  /** Async handler; throws to keep the dialog open with the error. */
  onSubmit: (targetOwner: string) => Promise<void>;
  testIdPrefix: string;
}

export function TargetOwnerDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel,
  onSubmit,
  testIdPrefix,
}: TargetOwnerDialogProps) {
  const [target, setTarget] = useState('');
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  async function submit() {
    if (!target.trim() || busy) return;
    setBusy(true);
    setFailure(null);
    try {
      await onSubmit(target.trim());
      setTarget('');
      onOpenChange(false);
    } catch (err) {
      setFailure(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog.Root open={open} onOpenChange={(next) => { onOpenChange(next); if (!next) { setFailure(null); setTarget(''); } }}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 bg-black/40" />
        <Dialog.Content
          data-testid={`${testIdPrefix}-dialog`}
          className="fixed left-1/2 top-1/2 z-50 w-full max-w-md -translate-x-1/2 -translate-y-1/2 rounded-lg border border-border bg-card p-5 shadow-lg"
        >
          <Dialog.Title className="text-base font-semibold text-foreground">{title}</Dialog.Title>
          <Dialog.Description asChild>
            <div className="mt-2 text-sm text-muted-foreground">{description}</div>
          </Dialog.Description>
          <label className="mt-3 block text-sm">
            <span className="font-medium text-foreground">Target project manager (user id)</span>
            <input
              data-testid={`${testIdPrefix}-target`}
              value={target}
              onChange={(e) => setTarget(e.target.value)}
              className="mt-1 w-full rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground"
              placeholder="e.g. pm-2"
            />
          </label>
          {failure ? (
            <p role="alert" data-testid={`${testIdPrefix}-error`} className="mt-3 text-sm text-danger">
              {failure}
            </p>
          ) : null}
          <div className="mt-4 flex justify-end gap-2">
            <Dialog.Close asChild>
              <button
                type="button"
                data-testid={`${testIdPrefix}-cancel`}
                className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
              >
                Cancel
              </button>
            </Dialog.Close>
            <button
              type="button"
              data-testid={`${testIdPrefix}-confirm`}
              disabled={!target.trim() || busy}
              onClick={submit}
              className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              {busy ? 'Working…' : confirmLabel}
            </button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}