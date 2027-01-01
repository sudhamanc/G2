/**
 * Root layout — the Studio shell: the authenticated app frame, the primary
 * nav (reference data, Users and groups for every signed-in user — authority
 * is data, not a token claim — plus Orders, Umbrella orders and Fallout for
 * order-operations/admin callers, and Dead letter for eventOperator/admin
 * callers), the live indicator in the header and the stale banner under the
 * header (mirroring the Portal layout; design › UI › Routes and screens, Route
 * and navigation; threat-model S2, E1).
 */
import { Outlet, Link } from '@tanstack/react-router';
import { LiveIndicator, StaleBanner, useLiveEvents as useSharedLiveEvents } from '@galaxy/ui-kit';
import { useAuth } from '@/lib/auth/AuthProvider';
import { hasAnyRole, EVENT_OPERATOR_ROLES, ORDER_OPERATIONS_VIEW_ROLES } from '@/lib/roles';

const NAV_LINK_CLASS = 'rounded-md px-3 py-1.5 text-sm text-foreground hover:bg-muted';
const NAV_ACTIVE_CLASS = 'rounded-md bg-muted px-3 py-1.5 text-sm font-semibold';

/**
 * The indicator and banner read the shared live-events context the Studio
 * LiveEventsProvider (App.tsx) mounts above the router. The shell stays
 * renderable without that provider (the auth-guard tests render the router in
 * isolation), so the live chrome is rendered only when a context is present.
 */
function useLiveStatusAvailable(): boolean {
  try {
    useSharedLiveEvents();
    return true;
  } catch {
    return false;
  }
}

export function RootLayout() {
  const { user, signOut } = useAuth();
  const canViewOperations = hasAnyRole(user?.groups ?? [], ORDER_OPERATIONS_VIEW_ROLES);
  const canViewDeadLetter = hasAnyRole(user?.groups ?? [], EVENT_OPERATOR_ROLES);
  const liveAvailable = useLiveStatusAvailable();

  return (
    <div data-testid="studio-shell" className="mx-auto flex min-h-screen max-w-6xl flex-col gap-4 px-4 py-6">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-border pb-3">
        <div className="flex items-center gap-4">
          <h1 className="text-lg font-semibold text-foreground">Galaxy Studio</h1>
          <nav aria-label="Primary" className="flex gap-1">
            <Link
              to="/operations/reference-data"
              className={NAV_LINK_CLASS}
              activeProps={{ className: NAV_ACTIVE_CLASS }}
            >
              Reference data
            </Link>
            <Link
              to="/admin/users-and-groups"
              className={NAV_LINK_CLASS}
              activeProps={{ className: NAV_ACTIVE_CLASS }}
            >
              Users and groups
            </Link>
            {canViewOperations ? (
              <>
                <Link
                  to="/operations/orders"
                  className={NAV_LINK_CLASS}
                  activeProps={{ className: NAV_ACTIVE_CLASS }}
                >
                  Orders
                </Link>
                <Link
                  to="/operations/umbrella-orders"
                  className={NAV_LINK_CLASS}
                  activeProps={{ className: NAV_ACTIVE_CLASS }}
                >
                  Umbrella orders
                </Link>
                <Link
                  to="/operations/fallout"
                  className={NAV_LINK_CLASS}
                  activeProps={{ className: NAV_ACTIVE_CLASS }}
                >
                  Fallout
                </Link>
              </>
            ) : null}
            {canViewDeadLetter ? (
              <Link
                to="/operations/dead-letter"
                className={NAV_LINK_CLASS}
                activeProps={{ className: NAV_ACTIVE_CLASS }}
              >
                Dead letter
              </Link>
            ) : null}
          </nav>
        </div>
        <div className="flex items-center gap-3">
          {liveAvailable ? <LiveIndicator /> : null}
          {user ? (
            <>
              <span className="text-xs text-muted-foreground" data-testid="current-user">
                {user.email ?? user.sub}
              </span>
              <button
                type="button"
                data-testid="sign-out"
                onClick={signOut}
                className="rounded-md border border-border px-2.5 py-1 text-xs hover:bg-muted"
              >
                Sign out
              </button>
            </>
          ) : null}
        </div>
      </header>
      {liveAvailable ? <StaleBanner /> : null}
      <main className="flex-1">
        <Outlet />
      </main>
    </div>
  );
}
