/**
 * GroupEditorDialog — platform-admin create/edit/delete of a user group
 * (task 6.4; design › UI › Components/files, States; studio spec "Users and
 * groups screen configures groups, memberships and user access" and "Users and
 * groups screen uses searchable pickers with no typed identifiers").
 *
 * - The group name is the only free-text field (never an identifier);
 *   administrators, members and covered customers are chosen from
 *   `SearchablePicker`s (customers by `name`, users by email, active users
 *   only) so no identifier is typed anywhere.
 * - Save issues `POST /userGroup` (create) or a minimal
 *   `application/merge-patch+json` `PATCH /userGroup/{id}` (edit) with a fresh
 *   `Idempotency-Key`. Delete runs through a destructive `ConfirmAction`.
 * - A 409/400 refusal renders the inline `users-and-groups-save-error` alert
 *   with the TMF reason and correlation id, leaves the change unapplied and
 *   the mutation's `onSettled` invalidation reloads the list; a 503 renders
 *   `ErrorState` with the correlation id and a Retry that keeps the entered
 *   values and re-submits the same body with the same `Idempotency-Key`; a 403
 *   renders `AccessRefused` with the reason and correlation id.
 * - Server text is rendered as React text nodes (no dangerouslySetInnerHTML).
 */
import { useEffect, useMemo, useState, type FormEvent } from 'react';
import {
  AccessRefused,
  ConfirmAction,
  ErrorState,
  Modal,
  SearchablePicker,
  type SearchablePickerOption,
} from '@galaxy/ui-kit';
import { idempotencyKey } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import {
  useCreateUserGroup,
  useCustomers,
  useDeleteUserGroup,
  useUpdateUserGroup,
  useUsers,
  type UserGroup,
  type UserGroupCreate,
  type UserGroupUpdate,
} from './usersAndGroupsQueries';

export interface GroupEditorDialogProps {
  /** Controlled open state. */
  open: boolean;
  /** Called with the next open state. */
  onOpenChange: (open: boolean) => void;
  /** Existing group to edit; omitted creates a new group. */
  group?: UserGroup;
  /** Called after a successful delete. */
  onDeleted?: (groupId: string) => void;
  /** Called when a save is refused with 403 so the screen can refresh its probe. */
  onAccessRefused?: () => void;
}

interface PendingSave {
  key: string;
  kind: 'create' | 'update';
  groupId?: string;
  body: UserGroupCreate | UserGroupUpdate;
}

function toRefs(ids: readonly string[]): { id: string }[] {
  return ids.map((id) => ({ id }));
}

function sameSet(left: readonly string[], right: readonly string[]): boolean {
  if (left.length !== right.length) return false;
  const sortedLeft = [...left].sort();
  const sortedRight = [...right].sort();
  return sortedLeft.every((value, index) => value === sortedRight[index]);
}

function SaveErrorAlert({ error }: { error: unknown }) {
  const apiError = error instanceof ApiError ? error : null;
  const message =
    apiError?.parsed.message ?? (error instanceof Error ? error.message : 'The save failed.');
  return (
    <div
      role="alert"
      data-testid="users-and-groups-save-error"
      className="flex flex-col gap-1 rounded-md border border-danger/40 bg-danger-bg px-3 py-2 text-sm text-foreground"
    >
      {apiError ? (
        <p className="font-medium">
          Reason: <span data-testid="users-and-groups-save-error-reason">{apiError.reason}</span>
        </p>
      ) : null}
      <p className="text-muted-foreground">{message}</p>
      {apiError?.parsed.correlationId ? (
        <p className="text-xs text-muted-foreground">
          Correlation id:{' '}
          <code data-testid="users-and-groups-save-error-correlation-id">
            {apiError.parsed.correlationId}
          </code>
        </p>
      ) : null}
    </div>
  );
}

export function GroupEditorDialog({
  open,
  onOpenChange,
  group,
  onDeleted,
  onAccessRefused,
}: GroupEditorDialogProps) {
  const editing = group !== undefined;

  const [name, setName] = useState(group?.name ?? '');
  const [adminIds, setAdminIds] = useState<string[]>(group ? group.administrators.map((ref) => ref.id) : []);
  const [memberIds, setMemberIds] = useState<string[]>(group ? group.members.map((ref) => ref.user.id) : []);
  const [customerIds, setCustomerIds] = useState<string[]>(
    group ? group.coveredCustomers.map((ref) => ref.id) : [],
  );
  const [validationError, setValidationError] = useState<string | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [pending, setPending] = useState<PendingSave | null>(null);
  const [busy, setBusy] = useState(false);

  const usersQuery = useUsers();
  const customersQuery = useCustomers();
  const createGroup = useCreateUserGroup();
  const updateGroup = useUpdateUserGroup();
  const deleteGroup = useDeleteUserGroup();

  const userOptions = useMemo<SearchablePickerOption[]>(
    () =>
      (usersQuery.data ?? [])
        .filter((user) => user.status === 'active')
        .map((user) => ({ id: user.id, label: user.email ?? user.id })),
    [usersQuery.data],
  );

  const customerOptions = useMemo<SearchablePickerOption[]>(
    () =>
      (customersQuery.data ?? []).map((customer) => ({
        id: customer.customerKey,
        label: customer.name,
      })),
    [customersQuery.data],
  );

  // Seed the form from the group each time the dialog opens or the group changes.
  useEffect(() => {
    if (!open) return;
    setName(group?.name ?? '');
    setAdminIds(group ? group.administrators.map((ref) => ref.id) : []);
    setMemberIds(group ? group.members.map((ref) => ref.user.id) : []);
    setCustomerIds(group ? group.coveredCustomers.map((ref) => ref.id) : []);
    setValidationError(null);
    setFailure(null);
    setPending(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, group?.id]);

  function clearFeedback() {
    setValidationError(null);
    setFailure(null);
    setPending(null);
  }

  const apiFailure = failure instanceof ApiError ? failure : null;
  const readForbidden = [usersQuery.error, customersQuery.error].find(
    (error): error is ApiError => error instanceof ApiError && error.status === 403,
  );
  const forbidden = apiFailure?.status === 403 ? apiFailure : (readForbidden ?? null);
  const unavailable = apiFailure?.status === 503 ? apiFailure : null;

  function validate(): string | null {
    const trimmed = name.trim();
    if (trimmed.length === 0) return 'Group name is required.';
    if (trimmed.length > 200) return 'Group name must be 200 characters or fewer.';
    if (adminIds.length === 0) return 'Select at least one administrator.';
    return null;
  }

  function buildAttempt(): PendingSave | null {
    const trimmedName = name.trim();
    if (!editing) {
      const body: UserGroupCreate = {
        name: trimmedName,
        administrators: toRefs(adminIds),
        members: toRefs(memberIds),
        coveredCustomers: toRefs(customerIds),
      };
      return { key: idempotencyKey(), kind: 'create', body };
    }
    if (!group) return null;
    const patch: UserGroupUpdate = {};
    if (trimmedName !== group.name) patch.name = trimmedName;
    if (!sameSet(adminIds, group.administrators.map((ref) => ref.id))) {
      patch.administrators = toRefs(adminIds);
    }
    if (!sameSet(memberIds, group.members.map((ref) => ref.user.id))) {
      patch.members = toRefs(memberIds);
    }
    if (!sameSet(customerIds, group.coveredCustomers.map((ref) => ref.id))) {
      patch.coveredCustomers = toRefs(customerIds);
    }
    if (Object.keys(patch).length === 0) return null;
    return { key: idempotencyKey(), kind: 'update', groupId: group.id, body: patch };
  }

  async function executeSave(attempt: PendingSave) {
    if (busy) return;
    setBusy(true);
    setValidationError(null);
    setFailure(null);
    try {
      if (attempt.kind === 'create') {
        await createGroup.mutateAsync({
          body: attempt.body as UserGroupCreate,
          idempotencyKey: attempt.key,
        });
      } else {
        await updateGroup.mutateAsync({
          id: attempt.groupId ?? group?.id ?? '',
          patch: attempt.body as UserGroupUpdate,
          idempotencyKey: attempt.key,
        });
      }
      setPending(null);
      setFailure(null);
      onOpenChange(false);
    } catch (error) {
      setFailure(error);
      // A failed command does not consume its key: keep it for the Retry.
      if (error instanceof ApiError && error.status === 503) {
        setPending(attempt);
      } else {
        setPending(null);
      }
      if (error instanceof ApiError && error.status === 403) {
        onAccessRefused?.();
      }
    } finally {
      setBusy(false);
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setFailure(null);
    setPending(null);
    const validation = validate();
    if (validation) {
      setValidationError(validation);
      return;
    }
    setValidationError(null);
    const attempt = buildAttempt();
    if (!attempt) {
      onOpenChange(false);
      return;
    }
    setPending(attempt);
    await executeSave(attempt);
  }

  function handleRetry() {
    if (!pending || busy) return;
    void executeSave(pending);
  }

  async function handleDelete(): Promise<void> {
    if (!group || busy) return;
    setBusy(true);
    try {
      await deleteGroup.mutateAsync({ id: group.id, idempotencyKey: idempotencyKey() });
    } catch (error) {
      if (error instanceof ApiError) {
        if (error.status === 403) onAccessRefused?.();
        throw new Error(
          error.parsed.correlationId
            ? `${error.reason} — correlation id ${error.parsed.correlationId}`
            : error.reason,
        );
      }
      throw error;
    } finally {
      setBusy(false);
    }
    setPending(null);
    setFailure(null);
    onDeleted?.(group.id);
    onOpenChange(false);
  }

  return (
    <Modal
      open={open}
      onOpenChange={(next) => {
        if (!busy) onOpenChange(next);
      }}
      title={editing && group ? `Edit group — ${group.name}` : 'New group'}
      description={
        editing
          ? 'Rename the group or change its administrators, members and covered customers.'
          : 'Create a user group with a name, at least one administrator and optional members and covered customers.'
      }
      testId="group-editor-dialog"
    >
      {forbidden ? (
        <AccessRefused reason={forbidden.reason} correlationId={forbidden.parsed.correlationId} />
      ) : (
        <form onSubmit={handleSubmit} className="flex flex-col gap-3">
          {unavailable ? (
            <ErrorState
              error={unavailable}
              correlationId={unavailable.parsed.correlationId}
              onRetry={handleRetry}
              title="Could not save group"
            />
          ) : failure !== null ? (
            <SaveErrorAlert error={failure} />
          ) : null}
          {validationError ? (
            <p role="alert" data-testid="group-editor-validation-error" className="text-sm text-danger">
              {validationError}
            </p>
          ) : null}

          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-foreground">Group name</span>
            <input
              data-testid="group-editor-name"
              value={name}
              disabled={busy}
              maxLength={200}
              autoComplete="off"
              onChange={(event) => {
                setName(event.target.value);
                clearFeedback();
              }}
              className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            />
          </label>

          <SearchablePicker
            label="Administrators"
            options={userOptions}
            selected={adminIds}
            onChange={(ids) => {
              setAdminIds(ids);
              clearFeedback();
            }}
            isLoading={usersQuery.isLoading}
            error={usersQuery.error}
            onRetry={() => void usersQuery.refetch()}
            emptyMessage="No matching active users."
            testId="group-editor-administrators"
          />

          <SearchablePicker
            label="Members"
            options={userOptions}
            selected={memberIds}
            onChange={(ids) => {
              setMemberIds(ids);
              clearFeedback();
            }}
            isLoading={usersQuery.isLoading}
            error={usersQuery.error}
            onRetry={() => void usersQuery.refetch()}
            emptyMessage="No matching active users."
            testId="group-editor-members"
          />

          <SearchablePicker
            label="Covered customers"
            options={customerOptions}
            selected={customerIds}
            onChange={(ids) => {
              setCustomerIds(ids);
              clearFeedback();
            }}
            isLoading={customersQuery.isLoading}
            error={customersQuery.error}
            onRetry={() => void customersQuery.refetch()}
            emptyMessage="No matching customers."
            testId="group-editor-customers"
          />

          <div className="mt-1 flex flex-wrap items-center justify-end gap-2">
            {editing && group ? (
              <ConfirmAction
                label="Delete group"
                title={`Delete group "${group.name}"?`}
                description="Deleting the group removes its administrators, members and covered customers. Members lose the group's customer coverage on their next request."
                confirmLabel="Delete group"
                destructive
                triggerTestId="group-editor-delete"
                dialogTestId="group-editor-delete-dialog"
                confirmTestId="group-editor-delete-confirm"
                onConfirm={handleDelete}
              />
            ) : null}
            <button
              type="button"
              data-testid="group-editor-cancel"
              disabled={busy}
              onClick={() => onOpenChange(false)}
              className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              Cancel
            </button>
            <button
              type="submit"
              data-testid="group-editor-save"
              disabled={busy}
              className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              {busy ? 'Saving…' : editing ? 'Save changes' : 'Create group'}
            </button>
          </div>
        </form>
      )}
    </Modal>
  );
}
