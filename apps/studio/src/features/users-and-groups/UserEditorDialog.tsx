/**
 * UserEditorDialog — platform-admin editor for a user's roles and direct
 * customer assignments (task 6.4; design › UI › Components/files, States;
 * studio spec "Users and groups screen configures groups, memberships and
 * user access" and "Users and groups screen uses searchable pickers with no
 * typed identifiers").
 *
 * - Roles and direct customers are chosen from `SearchablePicker`s listing
 *   roles by name and customers by name; there is no free-text input at all.
 * - Save diffs the selections against the user's current assignments and
 *   issues `POST`/`DELETE /userRole` and `POST`/`DELETE /customerAssignment`,
 *   each command with a fresh `Idempotency-Key`.
 * - A 409/400 refusal renders the inline `users-and-groups-save-error` alert
 *   with the TMF reason and correlation id, leaves the refused change
 *   unapplied (the mutation's `onSettled` invalidation reloads the lists); a
 *   503 renders `ErrorState` with the correlation id and a Retry that keeps
 *   the selections and re-submits the same operations with the same keys; a
 *   403 renders `AccessRefused` with the reason and correlation id.
 * - Server text is rendered as React text nodes (no dangerouslySetInnerHTML).
 */
import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import {
  AccessRefused,
  ErrorState,
  Modal,
  SearchablePicker,
  type SearchablePickerOption,
} from '@galaxy/ui-kit';
import { idempotencyKey } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import {
  useCreateCustomerAssignment,
  useCreateUserRole,
  useCustomerAssignments,
  useCustomers,
  useDeleteCustomerAssignment,
  useDeleteUserRole,
  useRoles,
  useUserRoles,
  type User,
} from './usersAndGroupsQueries';

export interface UserEditorDialogProps {
  /** Controlled open state. */
  open: boolean;
  /** Called with the next open state. */
  onOpenChange: (open: boolean) => void;
  /** The user whose roles and direct customers are edited. */
  user: User;
  /** Called when a save is refused with 403 so the screen can refresh its probe. */
  onAccessRefused?: () => void;
}

type AccessOperation =
  | { kind: 'role-add'; roleId: string; key: string }
  | { kind: 'role-remove'; assignmentId: string; key: string }
  | { kind: 'customer-add'; customerId: string; key: string }
  | { kind: 'customer-remove'; assignmentId: string; key: string };

interface PendingPlan {
  operations: AccessOperation[];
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

export function UserEditorDialog({
  open,
  onOpenChange,
  user,
  onAccessRefused,
}: UserEditorDialogProps) {
  const [selectedRoleIds, setSelectedRoleIds] = useState<string[]>([]);
  const [selectedCustomerIds, setSelectedCustomerIds] = useState<string[]>([]);
  const [failure, setFailure] = useState<unknown>(null);
  const [pending, setPending] = useState<PendingPlan | null>(null);
  const [busy, setBusy] = useState(false);
  const savingRef = useRef(false);

  const rolesQuery = useRoles();
  const customersQuery = useCustomers();
  const userRolesQuery = useUserRoles();
  const assignmentsQuery = useCustomerAssignments();
  const createUserRole = useCreateUserRole();
  const deleteUserRole = useDeleteUserRole();
  const createAssignment = useCreateCustomerAssignment();
  const deleteAssignment = useDeleteCustomerAssignment();

  const savedRoles = useMemo(
    () =>
      (userRolesQuery.data ?? [])
        .filter((assignment) => assignment.user.id === user.id)
        .map((assignment) => ({ assignmentId: assignment.id, roleId: assignment.role.id })),
    [userRolesQuery.data, user.id],
  );

  const savedCustomers = useMemo(
    () =>
      (assignmentsQuery.data ?? [])
        .filter((assignment) => assignment.user.id === user.id)
        .map((assignment) => ({ assignmentId: assignment.id, customerId: assignment.customer.id })),
    [assignmentsQuery.data, user.id],
  );

  const savedRoleIds = useMemo(() => savedRoles.map((role) => role.roleId), [savedRoles]);
  const savedCustomerIds = useMemo(
    () => savedCustomers.map((customer) => customer.customerId),
    [savedCustomers],
  );
  const savedKey = JSON.stringify([savedRoleIds, savedCustomerIds]);

  // Seed the selections from the user's saved access whenever the dialog opens
  // or the saved state changes (for example after a save invalidates the reads).
  useEffect(() => {
    if (!open || savingRef.current) return;
    setSelectedRoleIds(savedRoleIds);
    setSelectedCustomerIds(savedCustomerIds);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, user.id, savedKey]);

  const roleOptions = useMemo<SearchablePickerOption[]>(
    () =>
      (rolesQuery.data ?? []).map((role) => ({
        id: role.id,
        label: role.name,
        description: role.description,
      })),
    [rolesQuery.data],
  );

  const customerOptions = useMemo<SearchablePickerOption[]>(
    () =>
      (customersQuery.data ?? []).map((customer) => ({
        id: customer.customerKey,
        label: customer.name,
      })),
    [customersQuery.data],
  );

  const apiFailure = failure instanceof ApiError ? failure : null;
  const readForbidden = [
    rolesQuery.error,
    customersQuery.error,
    userRolesQuery.error,
    assignmentsQuery.error,
  ].find((error): error is ApiError => error instanceof ApiError && error.status === 403);
  const forbidden = apiFailure?.status === 403 ? apiFailure : (readForbidden ?? null);
  const unavailable = apiFailure?.status === 503 ? apiFailure : null;

  function clearFeedback() {
    setFailure(null);
    setPending(null);
  }

  function buildPlan(): PendingPlan | null {
    const operations: AccessOperation[] = [];

    const savedRoleSet = new Set(savedRoles.map((role) => role.roleId));
    const selectedRoleSet = new Set(selectedRoleIds);
    for (const roleId of selectedRoleIds) {
      if (!savedRoleSet.has(roleId)) {
        operations.push({ kind: 'role-add', roleId, key: idempotencyKey() });
      }
    }
    for (const assignment of savedRoles) {
      if (!selectedRoleSet.has(assignment.roleId)) {
        operations.push({ kind: 'role-remove', assignmentId: assignment.assignmentId, key: idempotencyKey() });
      }
    }

    const savedCustomerSet = new Set(savedCustomers.map((customer) => customer.customerId));
    const selectedCustomerSet = new Set(selectedCustomerIds);
    for (const customerId of selectedCustomerIds) {
      if (!savedCustomerSet.has(customerId)) {
        operations.push({ kind: 'customer-add', customerId, key: idempotencyKey() });
      }
    }
    for (const assignment of savedCustomers) {
      if (!selectedCustomerSet.has(assignment.customerId)) {
        operations.push({
          kind: 'customer-remove',
          assignmentId: assignment.assignmentId,
          key: idempotencyKey(),
        });
      }
    }

    if (operations.length === 0) return null;
    return { operations };
  }

  async function executePlan(plan: PendingPlan) {
    if (busy) return;
    savingRef.current = true;
    setBusy(true);
    setFailure(null);
    try {
      for (const operation of plan.operations) {
        switch (operation.kind) {
          case 'role-add':
            await createUserRole.mutateAsync({
              userId: user.id,
              roleId: operation.roleId,
              idempotencyKey: operation.key,
            });
            break;
          case 'role-remove':
            await deleteUserRole.mutateAsync({ id: operation.assignmentId, idempotencyKey: operation.key });
            break;
          case 'customer-add':
            await createAssignment.mutateAsync({
              userId: user.id,
              customerId: operation.customerId,
              idempotencyKey: operation.key,
            });
            break;
          case 'customer-remove':
            await deleteAssignment.mutateAsync({
              id: operation.assignmentId,
              idempotencyKey: operation.key,
            });
            break;
        }
      }
      setPending(null);
      setFailure(null);
      onOpenChange(false);
    } catch (error) {
      setFailure(error);
      // A failed command does not consume its keys: keep the plan for the Retry.
      if (error instanceof ApiError && error.status === 503) {
        setPending(plan);
      } else {
        setPending(null);
      }
      if (error instanceof ApiError && error.status === 403) {
        onAccessRefused?.();
      }
    } finally {
      savingRef.current = false;
      setBusy(false);
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setFailure(null);
    setPending(null);
    const plan = buildPlan();
    if (!plan) {
      onOpenChange(false);
      return;
    }
    setPending(plan);
    await executePlan(plan);
  }

  function handleRetry() {
    if (!pending || busy) return;
    void executePlan(pending);
  }

  return (
    <Modal
      open={open}
      onOpenChange={(next) => {
        if (!busy) onOpenChange(next);
      }}
      title={`Edit user access — ${user.email ?? user.id}`}
      description="Assign roles and direct customers to this user. Changes take effect on the user's next request."
      testId="user-editor-dialog"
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
              title="Could not save user access"
            />
          ) : failure !== null ? (
            <SaveErrorAlert error={failure} />
          ) : null}

          <SearchablePicker
            label="Roles"
            options={roleOptions}
            selected={selectedRoleIds}
            onChange={(ids) => {
              setSelectedRoleIds(ids);
              clearFeedback();
            }}
            isLoading={rolesQuery.isLoading}
            error={rolesQuery.error}
            onRetry={() => void rolesQuery.refetch()}
            emptyMessage="No matching roles."
            testId="user-editor-roles"
          />

          <SearchablePicker
            label="Direct customers"
            options={customerOptions}
            selected={selectedCustomerIds}
            onChange={(ids) => {
              setSelectedCustomerIds(ids);
              clearFeedback();
            }}
            isLoading={customersQuery.isLoading}
            error={customersQuery.error}
            onRetry={() => void customersQuery.refetch()}
            emptyMessage="No matching customers."
            testId="user-editor-customers"
          />

          <div className="mt-1 flex flex-wrap items-center justify-end gap-2">
            <button
              type="button"
              data-testid="user-editor-cancel"
              disabled={busy}
              onClick={() => onOpenChange(false)}
              className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              Cancel
            </button>
            <button
              type="submit"
              data-testid="user-editor-save"
              disabled={busy}
              className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              {busy ? 'Saving…' : 'Save changes'}
            </button>
          </div>
        </form>
      )}
    </Modal>
  );
}
