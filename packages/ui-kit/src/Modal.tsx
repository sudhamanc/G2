/**
 * Modal — accessible modal dialog primitive (Radix Dialog: focus trap,
 * Escape, aria labelling). Used by the portal's upload dialog and any future
 * custom-form surface; ConfirmAction keeps its own purpose-built dialog.
 */
import type { ReactNode } from 'react';
import * as Dialog from '@radix-ui/react-dialog';

export interface ModalProps {
  /** Controlled open state. */
  open: boolean;
  /** Called with the next open state (Escape / overlay / cancel). */
  onOpenChange: (open: boolean) => void;
  /** Dialog title (rendered as the accessible name). */
  title: string;
  /** Dialog body description (optional accessible description). */
  description?: ReactNode;
  /** Dialog content. */
  children: ReactNode;
  /** Stable test hook for the dialog surface. */
  testId?: string;
  /** Optional footer actions (rendered after the content). */
  footer?: ReactNode;
}

export function Modal({ open, onOpenChange, title, description, children, testId = 'modal', footer }: ModalProps) {
  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-40 bg-black/40" />
        <Dialog.Content
          data-testid={testId}
          // The fixed position also anchors the absolutely-positioned close button.
          className="fixed left-1/2 top-1/2 z-50 max-h-[85vh] w-full max-w-lg -translate-x-1/2 -translate-y-1/2 overflow-y-auto rounded-lg border border-border bg-card p-5 shadow-lg"
          aria-describedby={description ? `${testId}-desc` : undefined}
        >
          <Dialog.Title className="text-base font-semibold text-foreground">{title}</Dialog.Title>
          {description ? (
            <Dialog.Description asChild>
              <div id={`${testId}-desc`} className="mt-1 text-sm text-muted-foreground">
                {description}
              </div>
            </Dialog.Description>
          ) : null}
          <div className="mt-3">{children}</div>
          {footer ? <div className="mt-4 flex justify-end gap-2">{footer}</div> : null}
          <Dialog.Close asChild>
            <button
              type="button"
              aria-label="Close"
              data-testid={`${testId}-close`}
              onClick={() => onOpenChange(false)}
              className="absolute right-3 top-3 rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              <svg viewBox="0 0 20 20" width="16" height="16" aria-hidden="true" focusable="false">
                <path d="M5 5l10 10M15 5 5 15" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
              </svg>
            </button>
          </Dialog.Close>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
