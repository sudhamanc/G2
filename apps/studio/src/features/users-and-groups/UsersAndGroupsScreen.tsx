/**
 * UsersAndGroupsScreen — Galaxy Studio `/admin/users-and-groups` (task 6.5;
 * design › UI › Route and navigation, Components/files, States; Decision 7;
 * studio spec "Users and groups screen configures groups, memberships and
 * user access", "Users and groups screen uses searchable pickers with no typed
 * identifiers", "Users and groups screen gates access by platform admin and
 * group administration", "Group admin view is limited to members of
 * administered groups"; threat-model I-3, I-7, I-8, I-9, T-8, E-3, E-5).
 *
 * - The authority probe (`GET /userGroupAuthority`) is the screen's first and
 *   only request: while it runs the screen shows the loading skeleton, a probe
 *   error shows `ErrorState` with its correlation id and a Retry that refetches
 *   only the probe, and a caller with neither flag set sees `AccessRefused`
 *   naming the required authority with no group or user data requested or
 *   rendered. A probe 403 renders `AccessRefused` with the TMF reason and
 *   correlation id.
 * - The admin view (`platformAdmin: true`, including a user who is also a
 *   group admin) loads `/userGroup` (limit 200), `/user` (limit 200), `/role`,
 *   `/userRole`, `/customerAssignment` and `/demoCustomer`. Groups and Users
 *   `DataTable`s show every group and user (email, roles, direct customers,
 *   group memberships); create/edit/delete of a group and edit of a user's
 *   roles and direct customers use the dialogs of task 6.4, so every choice is
 *   a searchable picker and no field accepts a typed identifier. The empty
 *   groups state offers "New group".
 * - The group-admin view (`groupAdmin: true` and not `platformAdmin`) loads
 *   ONLY `/userGroup` (the server returns administered groups only), renders
 *   administrators and covered customers as read-only text and offers only
 *   "Manage members" (member add/remove through `GET /user?search=` and
 *   `POST/DELETE /userGroupMember`). There is no Users section, no role or
 *   direct-customer value, field or control and no `/role`, `/userRole`,
 *   `/customerAssignment` or `/demoCustomer` read.
 * - A 403 on a later read or save renders `AccessRefused` with the TMF reason
 *   and correlation id, clears the cached group/user data and refreshes the
 *   probe. An addressed group (`?group=`) that the caller does not administer
 *   renders `AccessRefused` with no data. The probe is uncached (6.3), so a
 *   reload re-probes and an appointment or removal takes effect on the next
 *   load.
 * - All server text is rendered as React text nodes only (no raw HTML injection).
 */
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useRouterState } from '@tanstack/react-router';
import { useQueryClient, type QueryClient } from '@tanstack/react-query';
import {
  AccessRefused,
  ConfirmAction,
  DataTable,
  EmptyState,
  ErrorState,
  Skeleton,
  type ColumnDef,
} from '@galaxy/ui-kit';
import { idempotencyKey } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import {
  useCustomerAssignments,
  useCustomers,
  useDeleteUserGroup,
  useRoles,
  useUserGroupAuthority,
  useUserGroups,
  useUserRoles,
  useUsers,
  type User,
  type UserGroup,
} from './usersAndGroupsQueries';
import { GroupEditorDialog } from './GroupEditorDialog';
import { UserEditorDialog } from './UserEditorDialog';
import { GroupMembersDialog } from './GroupMembersDialog';

const REQUIRED_AUTHORITY_MESSAGE =
  'This screen requires platform admin or group administrator authority.';
const NEUTRAL_DESCRIPTION = 'View your user groups and their members.';
const ADMIN_VIEW_DESCRIPTION =
  'Manage user groups, their members and covered customers, and user roles and direct customer assignments.';
const GROUP_VIEW_DESCRIPTION = 'View the user groups you administer and manage their members.';

const BUTTON_CLASS =
  'rounded-md border border-border bg-card px-2.5 py-1 text-xs font-medium text-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const PRIMARY_BUTTON_CLASS =
  'rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';

interface LateRefusal {
  reason: string;
  correlationId: string | null;
}

interface ViewProps {
  /** Report a 403 on a later read so the screen refuses, clears data and refreshes the probe. */
  onForbidden: (error: ApiError) => void;
  /** Dialog save refused with 403: clear data and refresh the probe. */
  onAccessRefused: () => void;
}

function formatList(values: readonly string[] | undefined): string {
  if (!values || values.length === 0) return '—';
  return values.join(', ');
}

function correlationIdOf(error: unknown): string | null {
  return error instanceof ApiError ? error.parsed.correlationId : null;
}

/**
 * The most recent failed command carrying a 403 (the dialog hooks are the
 * command runners; their error lives on the shared mutation cache). Used so the
 * screen can keep showing the server's reason and correlation id after a
 * refused save.
 */
function latestForbiddenMutation(queryClient: QueryClient): LateRefusal | null {
  const failed = queryClient
    .getMutationCache()
    .getAll()
    .filter(
      (mutation) =>
        mutation.state.status === 'error' &&
        mutation.state.error instanceof ApiError &&
        mutation.state.error.status === 403,
    )
    .sort((left, right) => right.state.submittedAt - left.state.submittedAt);
  const error = failed[0]?.state.error;
  if (error instanceof ApiError) {
    return { reason: error.reason, correlationId: error.parsed.correlationId };
  }
  return null;
}

function ScreenFrame({ description, children }: { description: string; children: ReactNode }) {
  return (
    <div data-testid="users-and-groups-screen" className="flex flex-col gap-4">
      <div>
        <h2 className="text-base font-semibold text-foreground">Users and groups</h2>
        <p className="text-sm text-muted-foreground">{description}</p>
      </div>
      {children}
    </div>
  );
}

function RefusalFrame({
  message,
  reason,
  correlationId,
  testId = 'users-and-groups-access-refused',
}: {
  message: string;
  reason?: string | null;
  correlationId?: string | null;
  testId?: string;
}) {
  return (
    <ScreenFrame description={NEUTRAL_DESCRIPTION}>
      <AccessRefused message={message} reason={reason} correlationId={correlationId} testId={testId} />
    </ScreenFrame>
  );
}

/* -------------------------------------------------------------------------- */
/* Admin view                                                                 */
/* -------------------------------------------------------------------------- */

function AdminView({ onForbidden, onAccessRefused }: ViewProps) {
  const [editorOpen, setEditorOpen] = useState(false);
  const [editingGroup, setEditingGroup] = useState<UserGroup | undefined>(undefined);
  const [userEditorOpen, setUserEditorOpen] = useState(false);
  const [editingUser, setEditingUser] = useState<User | null>(null);

  const groupsQuery = useUserGroups();
  const usersQuery = useUsers();
  const rolesQuery = useRoles();
  const userRolesQuery = useUserRoles();
  const assignmentsQuery = useCustomerAssignments();
  const customersQuery = useCustomers();
  const deleteGroup = useDeleteUserGroup();

  const groups = useMemo(() => groupsQuery.data ?? [], [groupsQuery.data]);
  const users = useMemo(() => usersQuery.data ?? [], [usersQuery.data]);
  const roles = useMemo(() => rolesQuery.data ?? [], [rolesQuery.data]);
  const userRoles = useMemo(() => userRolesQuery.data ?? [], [userRolesQuery.data]);
  const assignments = useMemo(() => assignmentsQuery.data ?? [], [assignmentsQuery.data]);
  const customers = useMemo(() => customersQuery.data ?? [], [customersQuery.data]);

  const userLabelById = useMemo(() => {
    const labels = new Map<string, string>();
    for (const user of users) labels.set(user.id, user.email ?? user.id);
    return labels;
  }, [users]);

  const customerLabelById = useMemo(() => {
    const labels = new Map<string, string>();
    for (const customer of customers) labels.set(customer.customerKey, customer.name);
    return labels;
  }, [customers]);

  const roleNameById = useMemo(() => {
    const names = new Map<string, string>();
    for (const role of roles) names.set(role.id, role.name);
    return names;
  }, [roles]);

  const rolesByUserId = useMemo(() => {
    const byUser = new Map<string, string[]>();
    for (const assignment of userRoles) {
      const name = roleNameById.get(assignment.role.id) ?? assignment.role.id;
      const list = byUser.get(assignment.user.id);
      if (list) list.push(name);
      else byUser.set(assignment.user.id, [name]);
    }
    return byUser;
  }, [userRoles, roleNameById]);

  const directCustomersByUserId = useMemo(() => {
    const byUser = new Map<string, string[]>();
    for (const assignment of assignments) {
      const name = customerLabelById.get(assignment.customer.id) ?? assignment.customer.id;
      const list = byUser.get(assignment.user.id);
      if (list) list.push(name);
      else byUser.set(assignment.user.id, [name]);
    }
    return byUser;
  }, [assignments, customerLabelById]);

  const groupNamesByMemberUserId = useMemo(() => {
    const byUser = new Map<string, string[]>();
    for (const group of groups) {
      for (const member of group.members ?? []) {
        const list = byUser.get(member.user.id);
        if (list) list.push(group.name);
        else byUser.set(member.user.id, [group.name]);
      }
    }
    return byUser;
  }, [groups]);

  // Error precedence: any later 403 wins as AccessRefused (reason + correlation
  // id) reported to the screen, which clears the data and refreshes the probe.
  const forbidden =
    [groupsQuery.error, usersQuery.error, rolesQuery.error, userRolesQuery.error, assignmentsQuery.error, customersQuery.error].find(
      (error): error is ApiError => error instanceof ApiError && error.status === 403,
    ) ?? null;
  const reportedForbidden = useRef<string | null>(null);
  useEffect(() => {
    if (!forbidden) {
      reportedForbidden.current = null;
      return;
    }
    const signature = `${forbidden.reason}|${forbidden.parsed.correlationId ?? ''}`;
    if (reportedForbidden.current !== signature) {
      reportedForbidden.current = signature;
      onForbidden(forbidden);
    }
  }, [forbidden, onForbidden]);

  async function confirmDeleteGroup(group: UserGroup): Promise<void> {
    try {
      await deleteGroup.mutateAsync({ id: group.id, idempotencyKey: idempotencyKey() });
    } catch (error) {
      if (error instanceof ApiError) {
        if (error.status === 403) {
          onForbidden(error);
          throw error;
        }
        throw new Error(
          error.parsed.correlationId
            ? `${error.reason} — correlation id ${error.parsed.correlationId}`
            : error.reason,
        );
      }
      throw error;
    }
  }

  function openCreate() {
    setEditingGroup(undefined);
    setEditorOpen(true);
  }

  function openEdit(group: UserGroup) {
    setEditingGroup(group);
    setEditorOpen(true);
  }

  const newGroupButton = (
    <button type="button" data-testid="users-and-groups-new-group" onClick={openCreate} className={PRIMARY_BUTTON_CLASS}>
      New group
    </button>
  );

  const groupColumns: ColumnDef<UserGroup>[] = [
    { header: 'Name', render: (group) => group.name, cellTestId: 'user-group-name' },
    {
      header: 'Administrators',
      render: (group) =>
        formatList(group.administrators.map((ref) => userLabelById.get(ref.id) ?? ref.id)),
      cellTestId: 'user-group-administrators',
    },
    {
      header: 'Members',
      render: (group) =>
        formatList((group.members ?? []).map((ref) => userLabelById.get(ref.user.id) ?? ref.user.id)),
      cellTestId: 'user-group-members',
    },
    {
      header: 'Covered customers',
      render: (group) =>
        formatList(group.coveredCustomers.map((ref) => customerLabelById.get(ref.id) ?? ref.id)),
      cellTestId: 'user-group-covered-customers',
    },
    {
      header: 'Actions',
      render: (group) => (
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            data-testid={`user-group-edit-${group.id}`}
            aria-label={`Edit group ${group.name}`}
            onClick={() => openEdit(group)}
            className={BUTTON_CLASS}
          >
            Edit
          </button>
          <ConfirmAction
            label="Delete"
            title={`Delete group "${group.name}"?`}
            description="Deleting the group removes its administrators, members and covered customers. Members lose the group's customer coverage on their next request."
            confirmLabel="Delete group"
            destructive
            triggerTestId={`user-group-delete-${group.id}`}
            dialogTestId={`user-group-delete-dialog-${group.id}`}
            confirmTestId={`user-group-delete-confirm-${group.id}`}
            onConfirm={() => confirmDeleteGroup(group)}
          />
        </div>
      ),
    },
  ];

  const userColumns: ColumnDef<User>[] = [
    { header: 'Email', render: (user) => user.email ?? user.id, cellTestId: 'user-email' },
    {
      header: 'Roles',
      render: (user) => formatList(rolesByUserId.get(user.id)),
      cellTestId: 'user-roles',
    },
    {
      header: 'Direct customers',
      render: (user) => formatList(directCustomersByUserId.get(user.id)),
      cellTestId: 'user-direct-customers',
    },
    {
      header: 'Group memberships',
      render: (user) => formatList(groupNamesByMemberUserId.get(user.id)),
      cellTestId: 'user-group-memberships',
    },
    {
      header: 'Actions',
      render: (user) => (
        <button
          type="button"
          data-testid={`user-edit-${user.id}`}
          aria-label={`Edit access for ${user.email ?? user.id}`}
          onClick={() => {
            setEditingUser(user);
            setUserEditorOpen(true);
          }}
          className={BUTTON_CLASS}
        >
          Edit
        </button>
      ),
    },
  ];

  return (
    <ScreenFrame description={ADMIN_VIEW_DESCRIPTION}>
      {forbidden ? (
        <AccessRefused
          testId="users-and-groups-access-refused"
          message="You do not have permission to view users and groups."
          reason={forbidden.reason}
          correlationId={forbidden.parsed.correlationId}
        />
      ) : (
        <>
          <section
            aria-labelledby="users-and-groups-groups-heading"
            data-testid="users-and-groups-groups"
            className="flex flex-col gap-3"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 id="users-and-groups-groups-heading" className="text-sm font-semibold text-foreground">
                User groups
              </h3>
              {groups.length > 0 ? newGroupButton : null}
            </div>
            <DataTable
              caption="User groups"
              columns={groupColumns}
              rows={groups}
              rowKey={(group) => group.id}
              rowTestId="user-group-row"
              isLoading={groupsQuery.isPending}
              error={groupsQuery.error}
              onRetry={() => void groupsQuery.refetch()}
              correlationId={correlationIdOf(groupsQuery.error)}
              empty={
                <EmptyState
                  testId="users-and-groups-groups-empty"
                  title="No user groups yet"
                  description="Create a user group to name its administrators, members and covered customers."
                  action={newGroupButton}
                />
              }
            />
          </section>

          <section
            aria-labelledby="users-and-groups-users-heading"
            data-testid="users-and-groups-users"
            className="flex flex-col gap-3"
          >
            <h3 id="users-and-groups-users-heading" className="text-sm font-semibold text-foreground">
              Users
            </h3>
            <DataTable
              caption="Users"
              columns={userColumns}
              rows={users}
              rowKey={(user) => user.id}
              rowTestId="user-row"
              isLoading={usersQuery.isPending}
              error={usersQuery.error}
              onRetry={() => void usersQuery.refetch()}
              correlationId={correlationIdOf(usersQuery.error)}
              empty={
                <EmptyState
                  testId="users-and-groups-users-empty"
                  title="No users found"
                  description="No directory users are mirrored yet."
                />
              }
            />
          </section>
        </>
      )}

      {editorOpen ? (
        <GroupEditorDialog
          open={editorOpen}
          onOpenChange={(next) => {
            setEditorOpen(next);
            if (!next) setEditingGroup(undefined);
          }}
          group={editingGroup}
          onAccessRefused={onAccessRefused}
        />
      ) : null}
      {userEditorOpen && editingUser ? (
        <UserEditorDialog
          open={userEditorOpen}
          onOpenChange={(next) => {
            setUserEditorOpen(next);
            if (!next) setEditingUser(null);
          }}
          user={editingUser}
          onAccessRefused={onAccessRefused}
        />
      ) : null}
    </ScreenFrame>
  );
}

/* -------------------------------------------------------------------------- */
/* Group-admin view                                                           */
/* -------------------------------------------------------------------------- */

function GroupAdminView({
  requestedGroupId,
  onForbidden,
  onAccessRefused,
}: ViewProps & { requestedGroupId: string | null }) {
  const groupsQuery = useUserGroups();
  const [membersGroup, setMembersGroup] = useState<UserGroup | null>(null);

  const groups = useMemo(() => groupsQuery.data ?? [], [groupsQuery.data]);

  const forbidden =
    groupsQuery.error instanceof ApiError && groupsQuery.error.status === 403
      ? groupsQuery.error
      : null;
  const reportedForbidden = useRef<string | null>(null);
  useEffect(() => {
    if (!forbidden) {
      reportedForbidden.current = null;
      return;
    }
    const signature = `${forbidden.reason}|${forbidden.parsed.correlationId ?? ''}`;
    if (reportedForbidden.current !== signature) {
      reportedForbidden.current = signature;
      onForbidden(forbidden);
    }
  }, [forbidden, onForbidden]);

  const addressedGroup =
    requestedGroupId !== null ? (groups.find((group) => group.id === requestedGroupId) ?? null) : null;
  const addressedMissing =
    requestedGroupId !== null && groupsQuery.isSuccess && addressedGroup === null;
  const rows = requestedGroupId !== null ? (addressedGroup ? [addressedGroup] : []) : groups;

  const groupColumns: ColumnDef<UserGroup>[] = [
    { header: 'Name', render: (group) => group.name, cellTestId: 'user-group-name' },
    {
      header: 'Administrators',
      render: (group) => formatList(group.administrators.map((ref) => ref.id)),
      cellTestId: 'user-group-administrators',
    },
    {
      header: 'Members',
      render: (group) => formatList((group.members ?? []).map((ref) => ref.user.id)),
      cellTestId: 'user-group-members',
    },
    {
      header: 'Covered customers',
      render: (group) => formatList(group.coveredCustomers.map((ref) => ref.id)),
      cellTestId: 'user-group-covered-customers',
    },
    {
      header: 'Actions',
      render: (group) => (
        <button
          type="button"
          data-testid={`user-group-manage-members-${group.id}`}
          aria-label={`Manage members of ${group.name}`}
          onClick={() => setMembersGroup(group)}
          className={BUTTON_CLASS}
        >
          Manage members
        </button>
      ),
    },
  ];

  if (forbidden) {
    return (
      <RefusalFrame
        message="You do not have permission to view user groups."
        reason={forbidden.reason}
        correlationId={forbidden.parsed.correlationId}
      />
    );
  }

  if (addressedMissing) {
    return <RefusalFrame message="You do not have permission to view this user group." />;
  }

  return (
    <ScreenFrame description={GROUP_VIEW_DESCRIPTION}>
      <section
        aria-labelledby="users-and-groups-groups-heading"
        data-testid="users-and-groups-groups"
        className="flex flex-col gap-3"
      >
        <h3 id="users-and-groups-groups-heading" className="text-sm font-semibold text-foreground">
          User groups
        </h3>
        <DataTable
          caption="User groups you administer"
          columns={groupColumns}
          rows={rows}
          rowKey={(group) => group.id}
          rowTestId="user-group-row"
          isLoading={groupsQuery.isPending}
          error={groupsQuery.error}
          onRetry={() => void groupsQuery.refetch()}
          correlationId={correlationIdOf(groupsQuery.error)}
          empty={
            <EmptyState
              testId="users-and-groups-groups-empty"
              title="No administered user groups"
              description="You do not administer any user groups yet. A platform admin can appoint you as a group administrator."
            />
          }
        />
      </section>

      {membersGroup ? (
        <GroupMembersDialog
          open={membersGroup !== null}
          onOpenChange={(next) => {
            if (!next) setMembersGroup(null);
          }}
          group={membersGroup}
          onAccessRefused={onAccessRefused}
        />
      ) : null}
    </ScreenFrame>
  );
}

/* -------------------------------------------------------------------------- */
/* Orchestrator                                                               */
/* -------------------------------------------------------------------------- */

export function UsersAndGroupsScreen() {
  const authorityQuery = useUserGroupAuthority();
  const queryClient = useQueryClient();
  const searchStr = useRouterState({ select: (state) => state.location.searchStr });
  const requestedGroupId = useMemo(() => {
    const group = new URLSearchParams(searchStr).get('group')?.trim() ?? '';
    return group.length > 0 ? group : null;
  }, [searchStr]);
  const [lateRefusal, setLateRefusal] = useState<LateRefusal | null>(null);

  const handleReadForbidden = useCallback((error: ApiError) => {
    setLateRefusal({ reason: error.reason, correlationId: error.parsed.correlationId });
  }, []);

  const handleDialogAccessRefused = useCallback(() => {
    const latest = latestForbiddenMutation(queryClient);
    if (latest) setLateRefusal(latest);
    else void authorityQuery.refetch();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [queryClient]);

  // A later 403 clears the cached group/user data and refreshes the probe so a
  // revoked caller ends at AccessRefused with no data (Decision 7).
  useEffect(() => {
    if (!lateRefusal) return;
    queryClient.removeQueries({
      predicate: (query) => query.queryKey[0] === 'identity' && query.queryKey[1] !== 'authority',
    });
    void authorityQuery.refetch();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lateRefusal, queryClient]);

  const probeFailure = authorityQuery.error instanceof ApiError ? authorityQuery.error : null;

  if (authorityQuery.isPending) {
    return (
      <ScreenFrame description={NEUTRAL_DESCRIPTION}>
        <div
          data-testid="users-and-groups-probe-loading"
          role="status"
          aria-label="Checking access"
          className="flex flex-col"
        >
          <Skeleton className="h-9 w-full" />
          <Skeleton className="mt-2 h-9 w-full" />
          <Skeleton className="mt-2 h-9 w-2/3" />
        </div>
      </ScreenFrame>
    );
  }

  if (authorityQuery.isError) {
    if (probeFailure?.status === 403) {
      return (
        <RefusalFrame
          message={REQUIRED_AUTHORITY_MESSAGE}
          reason={probeFailure.reason}
          correlationId={probeFailure.parsed.correlationId}
        />
      );
    }
    const error =
      authorityQuery.error instanceof Error
        ? authorityQuery.error
        : new Error('Could not check your access.');
    return (
      <ScreenFrame description={NEUTRAL_DESCRIPTION}>
        <ErrorState
          error={error}
          correlationId={probeFailure?.parsed.correlationId ?? null}
          onRetry={() => {
            void authorityQuery.refetch();
          }}
          title="Could not check access"
        />
      </ScreenFrame>
    );
  }

  if (lateRefusal) {
    return (
      <RefusalFrame
        message={REQUIRED_AUTHORITY_MESSAGE}
        reason={lateRefusal.reason}
        correlationId={lateRefusal.correlationId}
      />
    );
  }

  const authority = authorityQuery.data;
  if (!authority || (!authority.platformAdmin && !authority.groupAdmin)) {
    return <RefusalFrame message={REQUIRED_AUTHORITY_MESSAGE} />;
  }

  if (authority.platformAdmin) {
    return <AdminView onForbidden={handleReadForbidden} onAccessRefused={handleDialogAccessRefused} />;
  }

  return (
    <GroupAdminView
      requestedGroupId={requestedGroupId}
      onForbidden={handleReadForbidden}
      onAccessRefused={handleDialogAccessRefused}
    />
  );
}
