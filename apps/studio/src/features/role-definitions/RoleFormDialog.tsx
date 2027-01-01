/**
 * RoleFormDialog — create/edit role dialog for the Role definitions screen
 * (design › UI › Role definitions screen, › Forms and validation, › Command
 * idempotency lifecycle; threat-model T3/TM-1, T6, I1, V-6).
 *
 * - Create shows a role-name input; a non-system edit shows the name input
 *   seeded from the role; a system-role edit shows the name as read-only text
 *   with NO input control (`role-form-name-readonly`).
 * - The only client rule is a trimmed non-empty name ("Role name is required.",
 *   `role-form-name-error`), which moves focus to the name input and sends no
 *   request. All other rules are the server's 400/409 rendered verbatim.
 * - Create sends `RoleCreate` (`name`, optional `description`) as `POST /role`;
 *   edit sends a minimal `RoleUpdate` diff as `PATCH /role/{id}` with
 *   `application/merge-patch+json`; an empty diff closes with no request.
 * - One `PendingCommand` `Idempotency-Key` is minted per submission, kept on a
 *   503/network failure for the Retry (same body, same key) and cleared on
 *   success, an edit or a 400/409; `isSystem`, `id` and `href` are never in a
 *   request body.
 * - Outcomes: 2xx closes and `onSettled` re-reads `roles`; 400/409 renders the
 *   `RefusalBanner` (`role-form-error`) keeping the form values; 403 calls the
 *   screen's `onAccessRefused` (the screen switches to `AccessRefused` and the
 *   dialog unmounts); 503/network renders `ErrorState` `role-form-error-state`
 *   with its correlation id (null for network) and Retry.
 */
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ErrorState, Modal } from '@galaxy/ui-kit';
import { RefusalBanner } from '@/components/RefusalBanner';
import { classifyCommandError, type PendingCommand } from '@/features/admin-common/adminCommand';
import { correlationIdOf } from '@/features/admin-common/adminState';
import { idempotencyKey } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import {
  useCreateRole,
  useUpdateRole,
  type Role,
  type RoleCreate,
  type RoleUpdate,
} from './roleDefinitionsQueries';

type RoleCommandBody = RoleCreate | RoleUpdate;

export interface RoleFormDialogProps {
  /** Controlled open state. */
  open: boolean;
  /** Called with the next open state (cancel, Escape, overlay). */
  onOpenChange: (open: boolean) => void;
  /** Existing role to edit; omitted creates a new role. */
  role?: Role;
  /** Called when a save is refused with 403 so the screen can switch to AccessRefused. */
  onAccessRefused?: (error: ApiError) => void;
}

const NAME_INPUT_CLASS =
  'w-full rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const SECONDARY_BUTTON_CLASS =
  'rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const PRIMARY_BUTTON_CLASS =
  'rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';

function isSameBody(left: RoleCommandBody, right: RoleCommandBody): boolean {
  return JSON.stringify(left) === JSON.stringify(right);
}

export function RoleFormDialog({ open, onOpenChange, role, onAccessRefused }: RoleFormDialogProps) {
  const editing = role !== undefined;
  const isSystemRole = role?.isSystem === true;

  const [name, setName] = useState(role?.name ?? '');
  const [description, setDescription] = useState(role?.description ?? '');
  const [validationError, setValidationError] = useState<string | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [pending, setPending] = useState<PendingCommand<RoleCommandBody> | null>(null);
  const [busy, setBusy] = useState(false);
  const nameInputRef = useRef<HTMLInputElement>(null);

  const createRole = useCreateRole();
  const updateRole = useUpdateRole();

  // Seed the form from the role each time the dialog opens or the role changes.
  useEffect(() => {
    if (!open) return;
    setName(role?.name ?? '');
    setDescription(role?.description ?? '');
    setValidationError(null);
    setFailure(null);
    setPending(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, role?.id]);

  function clearFeedback() {
    setValidationError(null);
    setFailure(null);
    setPending(null);
  }

  function validate(): string | null {
    if (isSystemRole) return null;
    return name.trim().length === 0 ? 'Role name is required.' : null;
  }

  function buildAttempt(): PendingCommand<RoleCommandBody> | null {
    const trimmedDescription = description.trim();
    if (!editing) {
      const trimmedName = name.trim();
      const body: RoleCreate = {
        name: trimmedName,
        ...(trimmedDescription ? { description: trimmedDescription } : {}),
      };
      return { key: idempotencyKey(), kind: 'create', body };
    }
    if (!role) return null;
    const trimmedName = isSystemRole ? role.name : name.trim();
    const patch: RoleUpdate = {};
    if (!role.isSystem && trimmedName !== role.name) patch.name = trimmedName;
    if (trimmedDescription !== (role.description ?? '')) patch.description = trimmedDescription;
    if (Object.keys(patch).length === 0) return null;
    return { key: idempotencyKey(), kind: 'update', targetId: role.id, body: patch };
  }

  async function executeSave(command: PendingCommand<RoleCommandBody>) {
    if (busy) return;
    setBusy(true);
    setFailure(null);
    try {
      if (command.kind === 'create') {
        await createRole.mutateAsync({
          body: command.body as RoleCreate,
          idempotencyKey: command.key,
        });
      } else {
        await updateRole.mutateAsync({
          id: command.targetId ?? role?.id ?? '',
          patch: command.body as RoleUpdate,
          idempotencyKey: command.key,
        });
      }
      setPending(null);
      setFailure(null);
      onOpenChange(false);
    } catch (error) {
      setFailure(error);
      const outcome = classifyCommandError(error);
      if (outcome === 'refusal') {
        // 400/409: clear the pending key; the next edit is a new submission.
        setPending(null);
      } else if (outcome === 'forbidden') {
        setPending(null);
        if (error instanceof ApiError) onAccessRefused?.(error);
      } else {
        // 503/network: keep the same body and Idempotency-Key for the Retry.
        setPending(command);
      }
    } finally {
      setBusy(false);
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setFailure(null);
    const validation = validate();
    if (validation) {
      setValidationError(validation);
      setPending(null);
      nameInputRef.current?.focus();
      return;
    }
    setValidationError(null);
    const attempt = buildAttempt();
    if (!attempt) {
      setPending(null);
      onOpenChange(false);
      return;
    }
    // An edited submission is a new submission (its field change cleared
    // `pending`); pressing Save again without editing reuses the same key.
    const command: PendingCommand<RoleCommandBody> =
      pending &&
      pending.kind === attempt.kind &&
      pending.targetId === attempt.targetId &&
      isSameBody(pending.body, attempt.body)
        ? { ...attempt, key: pending.key }
        : attempt;
    setPending(command);
    await executeSave(command);
  }

  function handleRetry() {
    if (!pending || busy) return;
    void executeSave(pending);
  }

  const outcome = failure === null ? null : classifyCommandError(failure);
  const apiFailure = failure instanceof ApiError ? failure : null;
  const refusal = outcome === 'refusal' && apiFailure ? apiFailure : null;
  const retryableFailure = outcome === 'retryable' ? failure : null;

  return (
    <Modal
      open={open}
      onOpenChange={(next) => {
        if (!busy) onOpenChange(next);
      }}
      title={editing && role ? `Edit role — ${role.name}` : 'New role'}
      description={
        editing && role
          ? `Update ${role.isSystem ? 'the description of' : 'the name or description of'} role ${role.name}.`
          : 'Create a role with a name and an optional description.'
      }
      testId="role-form-dialog"
    >
      <form onSubmit={handleSubmit} className="flex flex-col gap-3">
        {refusal ? (
          <RefusalBanner
            prefix="role-form-error"
            reason={refusal.reason}
            message={refusal.parsed.message}
            correlationId={refusal.parsed.correlationId}
          />
        ) : null}
        {retryableFailure !== null ? (
          <ErrorState
            error={
              retryableFailure instanceof Error
                ? retryableFailure
                : new Error('The role save failed.')
            }
            correlationId={correlationIdOf(retryableFailure)}
            onRetry={handleRetry}
            title="Could not save role"
            testId="role-form-error-state"
          />
        ) : null}
        {validationError ? (
          <p
            id="role-form-name-error"
            role="alert"
            data-testid="role-form-name-error"
            className="text-sm text-danger"
          >
            {validationError}
          </p>
        ) : null}

        {isSystemRole && role ? (
          <div className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-foreground">
              Role name (system role — not editable)
            </span>
            <p
              data-testid="role-form-name-readonly"
              className="rounded-md border border-border bg-muted/40 px-2 py-1.5 text-sm text-foreground"
            >
              {role.name}
            </p>
          </div>
        ) : (
          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-foreground">Role name</span>
            <input
              ref={nameInputRef}
              data-testid="role-form-name"
              value={name}
              disabled={busy}
              autoComplete="off"
              aria-invalid={validationError ? true : undefined}
              aria-describedby={validationError ? 'role-form-name-error' : undefined}
              onChange={(event) => {
                setName(event.target.value);
                clearFeedback();
              }}
              className={NAME_INPUT_CLASS}
            />
          </label>
        )}

        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium text-foreground">Description</span>
          <textarea
            data-testid="role-form-description"
            value={description}
            disabled={busy}
            autoComplete="off"
            rows={3}
            onChange={(event) => {
              setDescription(event.target.value);
              clearFeedback();
            }}
            className={NAME_INPUT_CLASS}
          />
        </label>

        <div className="mt-1 flex flex-wrap items-center justify-end gap-2">
          <button
            type="button"
            data-testid="role-form-cancel"
            disabled={busy}
            onClick={() => onOpenChange(false)}
            className={SECONDARY_BUTTON_CLASS}
          >
            Cancel
          </button>
          <button
            type="submit"
            data-testid="role-form-save"
            disabled={busy}
            className={PRIMARY_BUTTON_CLASS}
          >
            {busy ? 'Saving…' : editing ? 'Save changes' : 'Create role'}
          </button>
        </div>
      </form>
    </Modal>
  );
}
