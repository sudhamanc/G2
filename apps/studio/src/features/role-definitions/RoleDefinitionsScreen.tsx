/**
 * RoleDefinitionsScreen — Galaxy Studio `/admin/roles` (task 2.1; design › UI
 * › Role definitions screen, › Shared admin screen state machine, › Rendering
 * conventions, › Test design hooks; studio spec "Role definitions screen lists,
 * creates and updates roles", "Admin screens are usable only by platform
 * admins", "Admin screens show loading, empty and retryable failure states";
 * threat-model S1, T1, T2, T3/TM-1, T6, E1, E2, I1, V-1, V-6, V-10).
 *
 * - Wrapped in `<RoleGate roles={ADMIN_ROLES}>`: a gate miss renders the
 *   delivered `AccessRefused` (`access-refused`, naming `admin`) and the
 *   gated child never mounts, so zero requests are issued and no screen testid
 *   is rendered.
 * - List `GET /role?limit=200` via `useAdminRoles` in a `DataTable` (Name,
 *   Description, System, Actions). State precedence: read 403 → screen
 *   `AccessRefused` (`role-definitions-access-refused`) with the server reason
 *   and correlation id and the `admin` query cache removed; other read error →
 *   `ErrorState` with correlation id and Retry refetching `roles` only;
 *   loading → `table-loading`; empty → `role-definitions-empty` with the New
 *   role action; data → table with the New role button in the section header.
 * - The `admin` role is a seeded system role listed with `System role`; this
 *   screen never creates it and a system role's name is read-only in the form.
 * - Create/edit run in `RoleFormDialog`; a 403 from a save hands the error to
 *   the screen, which renders `AccessRefused` with reason and correlation id
 *   and clears the `admin` query cache.
 */
import { useCallback, useEffect, useState, type MouseEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { AccessRefused, DataTable, EmptyState, type ColumnDef } from '@galaxy/ui-kit';
import { AdminScreenFrame } from '@/components/AdminScreenFrame';
import { RoleGate } from '@/components/RoleGate';
import { correlationIdOf, isForbidden, type RefusalState } from '@/features/admin-common/adminState';
import { useDialogFocusReturn } from '@/lib/a11y/useDialogFocusReturn';
import { ApiError } from '@/lib/api/errors';
import { ADMIN_ROLES } from '@/lib/roles';
import { RoleFormDialog } from './RoleFormDialog';
import { useAdminRoles, type Role } from './roleDefinitionsQueries';

const TITLE = 'Role definitions';
const DESCRIPTION =
  'List, create and update role records. Assigning roles to users happens in Users and groups.';
const NO_VALUE = '—';

const BUTTON_CLASS =
  'rounded-md border border-border bg-card px-2.5 py-1 text-xs font-medium text-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const PRIMARY_BUTTON_CLASS =
  'rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';

function RoleDefinitionsContent() {
  const rolesQuery = useAdminRoles();
  const queryClient = useQueryClient();
  const [refusal, setRefusal] = useState<RefusalState | null>(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingRole, setEditingRole] = useState<Role | undefined>(undefined);
  // A11Y-1: the trigger that opened the role form; kept after close so the
  // focus-return hook can restore focus on the open -> closed transition.
  const [dialogTrigger, setDialogTrigger] = useState<HTMLElement | null>(null);
  useDialogFocusReturn(dialogOpen, dialogTrigger);

  const readError = rolesQuery.error;
  const readRefusal: RefusalState | null =
    readError instanceof ApiError && isForbidden(readError)
      ? { reason: readError.reason, correlationId: correlationIdOf(readError) }
      : null;
  const activeRefusal = refusal ?? readRefusal;

  const refusalSignature = activeRefusal
    ? `${activeRefusal.reason}|${activeRefusal.correlationId ?? ''}`
    : null;
  // A 403 from any read or command clears cached admin data so no role row
  // survives the refusal.
  useEffect(() => {
    if (refusalSignature === null) return;
    queryClient.removeQueries({ predicate: (query) => query.queryKey[0] === 'admin' });
  }, [refusalSignature, queryClient]);

  const openCreate = useCallback((event: MouseEvent<HTMLButtonElement>) => {
    setDialogTrigger(event.currentTarget);
    setEditingRole(undefined);
    setDialogOpen(true);
  }, []);

  const openEdit = useCallback((role: Role, event: MouseEvent<HTMLButtonElement>) => {
    setDialogTrigger(event.currentTarget);
    setEditingRole(role);
    setDialogOpen(true);
  }, []);

  const handleDialogOpenChange = useCallback((next: boolean) => {
    setDialogOpen(next);
    if (!next) setEditingRole(undefined);
  }, []);

  const handleAccessRefused = useCallback((error: ApiError) => {
    setRefusal({ reason: error.reason, correlationId: correlationIdOf(error) });
    setDialogOpen(false);
    setEditingRole(undefined);
  }, []);

  const rows = rolesQuery.data ?? [];
  const hasRoles = rows.length > 0;

  const newRoleButton = (
    <button
      type="button"
      data-testid="role-definitions-new-role"
      onClick={openCreate}
      className={PRIMARY_BUTTON_CLASS}
    >
      New role
    </button>
  );

  const columns: ColumnDef<Role>[] = [
    { header: 'Name', cellTestId: 'role-name', render: (role) => role.name },
    {
      header: 'Description',
      cellTestId: 'role-description',
      render: (role) => (role.description ? role.description : NO_VALUE),
    },
    {
      header: 'System',
      cellTestId: 'role-system',
      render: (role) => (role.isSystem === true ? 'System role' : 'Not a system role'),
    },
    {
      header: 'Actions',
      render: (role) => (
        <button
          type="button"
          data-testid={`role-edit-${role.id}`}
          aria-label={`Edit role ${role.name}`}
          onClick={(event) => openEdit(role, event)}
          className={BUTTON_CLASS}
        >
          Edit
        </button>
      ),
    },
  ];

  return (
    <AdminScreenFrame testId="role-definitions-screen" title={TITLE} description={DESCRIPTION}>
      {activeRefusal ? (
        <AccessRefused
          testId="role-definitions-access-refused"
          reason={activeRefusal.reason}
          correlationId={activeRefusal.correlationId}
        />
      ) : (
        <>
          <section aria-labelledby="role-definitions-roles-heading" className="flex flex-col gap-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 id="role-definitions-roles-heading" className="text-sm font-semibold text-foreground">
                Roles
              </h3>
              {hasRoles ? newRoleButton : null}
            </div>
            <DataTable
              caption="Roles"
              columns={columns}
              rows={rows}
              rowKey={(role) => role.id}
              rowTestId="role-row"
              isLoading={rolesQuery.isPending}
              error={rolesQuery.error}
              onRetry={() => {
                void rolesQuery.refetch();
              }}
              correlationId={correlationIdOf(rolesQuery.error)}
              empty={
                <EmptyState
                  testId="role-definitions-empty"
                  title="No roles yet"
                  description="Create a role to name a set of platform permissions."
                  action={newRoleButton}
                />
              }
            />
          </section>

          {dialogOpen ? (
            <RoleFormDialog
              open={dialogOpen}
              onOpenChange={handleDialogOpenChange}
              role={editingRole}
              onAccessRefused={handleAccessRefused}
            />
          ) : null}
        </>
      )}
    </AdminScreenFrame>
  );
}

export function RoleDefinitionsScreen() {
  return (
    <RoleGate roles={ADMIN_ROLES}>
      <RoleDefinitionsContent />
    </RoleGate>
  );
}
