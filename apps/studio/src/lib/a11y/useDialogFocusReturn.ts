/**
 * useDialogFocusReturn — restores focus to the control that opened a dialog
 * when the dialog closes (design › UI › Dialog focus return; A11Y-1).
 *
 * The delivered `ui-kit` Modal/ConfirmAction never register a Radix
 * `Dialog.Trigger`, so Radix's close auto-focus skips the trigger and focus
 * falls to `<body>`. The screen owns the restore: it captures the trigger
 * element synchronously in its open handler (`event.currentTarget`), keeps it
 * in state and calls this hook. On an open -> closed transition the hook
 * focuses the trigger with `preventScroll` if it is still connected; a
 * confirmed state change that replaced the row's trigger leaves the old node
 * detached and focus falls back naturally. The hook lives in the screen (which
 * stays mounted) because the screens unmount their dialog components on close.
 */
import { useEffect, useRef } from 'react';

export function useDialogFocusReturn(open: boolean, trigger: HTMLElement | null): void {
  const wasOpen = useRef(false);
  useEffect(() => {
    const closed = wasOpen.current && !open;
    wasOpen.current = open;
    if (!closed || !trigger || !trigger.isConnected) return;
    trigger.focus({ preventScroll: true });
  }, [open, trigger]);
}
