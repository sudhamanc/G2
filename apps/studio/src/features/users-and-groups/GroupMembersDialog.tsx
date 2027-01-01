/**
 * GroupMembersDialog — membership editor used by both the platform admin and
 * the group-admin view (task 6.4; design › UI › Components/files, States;
 * studio spec "Group admin view is limited to members of administered groups"
 * and "Users and groups screen uses searchable pickers with no typed
 * identifiers").
 *
 * - Lists the group's current memberships with a remove button per membership
 *   (`DELETE /userGroupMember/{id}`).
 * - Adding a member uses a server-mode member `SearchablePicker` fed by
 *   `GET /user?search=` (type to search active users by email; the typed text
 *   is never a selection). The picker offers only selectable entries: active
 *   users who are not already members. Saving a selection calls
 *   `POST /userGroupMember` for each newly picked user with a fresh
 *   `Idempotency-Key`.
 * - No name, admins or covered-customers controls exist here (group admin is
 *   limited to membership; admins get those in `GroupEditorDialog`).
 * - A 409/400 refusal renders the inline `users-and-groups-save-error` alert
 *   with the TMF reason and correlation id, leaves the change unapplied and
 *   the invalidation reloads the group; a 503 renders `ErrorState` with the
 *   correlation id and a Retry that keeps the picked members and re-submits
 *   the same body with the same key; a 403 renders `AccessRefused` with the
 *   reason and correlation id and refreshes the view.
 * - Server text is rendered as React text nodes (no dangerouslySetInnerHTML).
 */
import { useEffect, useMemo, useState } from 'react';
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
  useCreateUserGroupMember,
  useDeleteUserGroupMember,
  useUserGroups,
  useUserSearch,
  type UserGroup,
} from './usersAndGroupsQueries';

export interface GroupMembersDialogProps {
  /** Controlled open state. */
  open: boolean;
  /** Called with the next open state. */
  onOpenChange: (open: boolean) => void;
  /** The group whose memberships are managed. */
  group: UserGroup;
  /** Called when a membership change is refused with 403 so the screen can refresh. */
  onAccessRefused?: () => void;
}

type MemberAttempt =
  | { kind: 'add'; items: { userId: string; key: string }[] }
  | { kind: 'remove'; memberId: string; key: string };

function SaveErrorAlert({ error }: { error: unknown }) {
  const apiError = error instanceof ApiError ? error : null;
  const message =
    apiError?.parsed.message ?? (error instanceof Error ? error.message : 'The change failed.');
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

export function GroupMembersDialog({
  open,
  onOpenChange,
  group,
  onAccessRefused,
}: GroupMembersDialogProps) {
  const [searchTerm, setSearchTerm] = useState('');
  const [pendingAddIds, setPendingAddIds] = useState<string[]>([]);
  const [knownLabels, setKnownLabels] = useState<Record<string, string>>({});
  const [failure, setFailure] = useState<unknown>(null);
  const [pending, setPending] = useState<MemberAttempt | null>(null);
  const [busy, setBusy] = useState(false);

  const groupsQuery = useUserGroups();
  const searchQuery = useUserSearch(searchTerm);
  const createMember = useCreateUserGroupMember();
  const deleteMember = useDeleteUserGroupMember();

  const currentGroup = useMemo(() => {
    const found = (groupsQuery.data ?? []).find((candidate) => candidate.id === group.id);
    return found ?? group;
  }, [groupsQuery.data, group]);

  const members = useMemo(() => currentGroup.members ?? [], [currentGroup]);

  const memberUserIds = useMemo(
    () => new Set(members.map((member) => member.user.id)),
    [members],
  );

  const searchOptions = useMemo<SearchablePickerOption[]>(
    () =>
      (searchQuery.data ?? [])
        .filter((user) => user.status === 'active' && !memberUserIds.has(user.id))
        .map((user) => ({ id: user.id, label: user.email ?? user.id })),
    [searchQuery.data, memberUserIds],
  );

  // Remember labels of searched users so existing member rows and selected
  // chips keep naming the person when a later search narrows the options.
  useEffect(() => {
    const data = searchQuery.data;
    if (!data || data.length === 0) return;
    setKnownLabels((previous) => {
      const next = { ...previous };
      let changed = false;
      for (const user of data) {
        const label = user.email ?? user.id;
        if (next[user.id] !== label) {
          next[user.id] = label;
          changed = true;
        }
      }
      return changed ? next : previous;
    });
  }, [searchQuery.data]);

  // Reset the transient form state each time the dialog opens for a group.
  useEffect(() => {
    if (!open) return;
    setSearchTerm('');
    setPendingAddIds([]);
    setFailure(null);
    setPending(null);
  }, [open, group.id]);

  const apiFailure = failure instanceof ApiError ? failure : null;
  const readForbidden = [groupsQuery.error, searchQuery.error].find(
    (error): error is ApiError => error instanceof ApiError && error.status === 403,
  );
  const forbidden = apiFailure?.status === 403 ? apiFailure : (readForbidden ?? null);
  const unavailable = apiFailure?.status === 503 ? apiFailure : null;

  function clearFeedback() {
    setFailure(null);
    setPending(null);
  }

  async function executeAttempt(attempt: MemberAttempt) {
    if (busy) return;
    setBusy(true);
    setFailure(null);
    try {
      if (attempt.kind === 'add') {
        for (const item of attempt.items) {
          await createMember.mutateAsync({
            groupId: group.id,
            userId: item.userId,
            idempotencyKey: item.key,
          });
        }
        setPendingAddIds([]);
      } else {
        await deleteMember.mutateAsync({ memberId: attempt.memberId, idempotencyKey: attempt.key });
      }
      setPending(null);
      setFailure(null);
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

  async function handleSaveMembers() {
    if (busy || pendingAddIds.length === 0) return;
    setFailure(null);
    const items = pendingAddIds.map((userId) => ({ userId, key: idempotencyKey() }));
    const attempt: MemberAttempt = { kind: 'add', items };
    setPending(attempt);
    await executeAttempt(attempt);
  }

  async function handleRemoveMember(memberId: string) {
    if (busy) return;
    setFailure(null);
    const attempt: MemberAttempt = { kind: 'remove', memberId, key: idempotencyKey() };
    setPending(attempt);
    await executeAttempt(attempt);
  }

  function handleRetry() {
    if (!pending || busy) return;
    void executeAttempt(pending);
  }

  function labelFor(userId: string): string {
    return knownLabels[userId] ?? userId;
  }

  return (
    <Modal
      open={open}
      onOpenChange={(next) => {
        if (!busy) onOpenChange(next);
      }}
      title={`Manage members — ${currentGroup.name}`}
      description="Add active users to the group or remove current members. Membership gives the group's covered customers on the next request."
      testId="group-members-dialog"
    >
      {forbidden ? (
        <AccessRefused reason={forbidden.reason} correlationId={forbidden.parsed.correlationId} />
      ) : (
        <div className="flex flex-col gap-3">
          {unavailable ? (
            <ErrorState
              error={unavailable}
              correlationId={unavailable.parsed.correlationId}
              onRetry={handleRetry}
              title="Could not update members"
            />
          ) : failure !== null ? (
            <SaveErrorAlert error={failure} />
          ) : null}

          <section aria-label="Current members" className="flex flex-col gap-1">
            <h3 className="text-sm font-medium text-foreground">Current members</h3>
            {members.length === 0 ? (
              <p data-testid="group-members-empty" className="text-sm text-muted-foreground">
                No members yet.
              </p>
            ) : (
              <ul data-testid="group-members-list" className="flex flex-col gap-1">
                {members.map((member) => {
                  const label = labelFor(member.user.id);
                  return (
                    <li
                      key={member.id}
                      data-testid={`group-members-row-${member.id}`}
                      className="flex items-center justify-between rounded-md border border-border bg-card px-2 py-1.5 text-sm text-foreground"
                    >
                      <span>{label}</span>
                      <button
                        type="button"
                        data-testid={`group-members-remove-${member.id}`}
                        aria-label={`Remove ${label}`}
                        disabled={busy}
                        onClick={() => void handleRemoveMember(member.id)}
                        className="rounded-md border border-danger/50 px-2 py-1 text-xs font-medium text-danger hover:bg-danger-bg disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-danger"
                      >
                        Remove
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          <SearchablePicker
            label="Add members"
            options={searchOptions}
            selected={pendingAddIds}
            onChange={(ids) => {
              setPendingAddIds(ids);
              clearFeedback();
            }}
            searchQuery={searchTerm}
            onSearchChange={setSearchTerm}
            isLoading={searchQuery.isFetching}
            error={searchQuery.error}
            onRetry={() => void searchQuery.refetch()}
            emptyMessage={
              searchTerm.trim().length > 0
                ? 'No matching active users.'
                : 'Type an email to search for active users.'
            }
            testId="group-members-picker"
          />

          <div className="mt-1 flex flex-wrap items-center justify-end gap-2">
            <button
              type="button"
              data-testid="group-members-close"
              disabled={busy}
              onClick={() => onOpenChange(false)}
              className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              Close
            </button>
            <button
              type="button"
              data-testid="group-members-save"
              disabled={busy || pendingAddIds.length === 0}
              onClick={() => void handleSaveMembers()}
              className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              {busy ? 'Saving…' : 'Save members'}
            </button>
          </div>
        </div>
      )}
    </Modal>
  );
}
