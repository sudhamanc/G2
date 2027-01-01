/**
 * Root layout — the Studio shell: the authenticated app frame, the primary
 * nav grouped into the Operations area (Reference data, Orders, Umbrella
 * orders, Fallout, Dead letter) and the Admin area (Users and groups, Role
 * definitions, Model registry, Audit trail) filtered by the session's
 * canonical roles from the one NAV_AREAS source of truth, the live indicator
 * in the header and the stale banner under the header (mirroring the Portal
 * layout; design › Decision D1, UI › Navigation, route map and role matrix;
 * threat-model S2, E1).
 */
import { Outlet, Link } from '@tanstack/react-router';
import { LiveIndicator, StaleBanner, useLiveEvents as useSharedLiveEvents } from '@galaxy/ui-kit';
import { useAuth, useRoles } from '@/lib/auth/AuthProvider';
import { NAV_AREAS, canSeeEntry } from '@/lib/navigation';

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
  const granted = useRoles();
  const liveAvailable = useLiveStatusAvailable();

  return (
    <div data-testid="studio-shell" className="mx-auto flex min-h-screen max-w-6xl flex-col gap-4 px-4 py-6">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-border pb-3">
        <div className="flex items-center gap-4">
          <h1 className="text-lg font-semibold text-foreground">Galaxy Studio</h1>
          <nav aria-label="Primary" className="flex flex-wrap items-start gap-6">
            {NAV_AREAS.map((area) => (
              <div
                key={area.id}
                role="group"
                aria-labelledby={`nav-area-${area.id}`}
                data-testid={`nav-${area.id}`}
              >
                <p
                  id={`nav-area-${area.id}`}
                  data-testid={`nav-area-${area.id}`}
                  className="mb-1 text-xs font-medium uppercase text-muted-foreground"
                >
                  {area.label}
                </p>
                <ul className="flex flex-wrap gap-1">
                  {area.entries
                    .filter((entry) => canSeeEntry(granted, entry))
                    .map((entry) => (
                      <li key={entry.to}>
                        <Link
                          to={entry.to}
                          data-testid={entry.testId}
                          className={NAV_LINK_CLASS}
                          activeProps={{ className: NAV_ACTIVE_CLASS }}
                        >
                          {entry.label}
                        </Link>
                      </li>
                    ))}
                </ul>
              </div>
            ))}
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
