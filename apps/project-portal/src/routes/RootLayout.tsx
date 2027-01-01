/**
 * Root layout — the portal shell: nav, live indicator, stale banner, and the
 * read-only shell root (`data-testid="readonly-mode"` when the caller holds
 * `internalReadOnly` — task 10.5).
 */
import { Outlet, Link } from '@tanstack/react-router';
import { useAuth } from '@/lib/auth/AuthProvider';
import { useCapabilities } from '@/hooks/useCapabilities';
import { LiveIndicator, StaleBanner } from '@/components/LiveStatus';
import { ROLES } from '@/lib/roles';

const NAV = [
  { to: '/queue', label: 'Unassigned queue', roles: [ROLES.customerProjectManager, ROLES.programManager, ROLES.admin] },
  { to: '/group-queue', label: 'Group queues', roles: null },
  { to: '/follow-ups', label: 'My follow-ups', roles: null },
  { to: '/oversight', label: 'Oversight', roles: [ROLES.programManager, ROLES.admin] },
  { to: '/overdue', label: 'Overdue tasks', roles: [ROLES.customerProjectManager, ROLES.programManager, ROLES.admin, ROLES.internalReadOnly] },
] as const;

export function RootLayout() {
  const { user, signOut } = useAuth();
  const { readOnly } = useCapabilities();
  const groups = user?.groups ?? [];
  return (
    <div
      data-testid={readOnly ? 'readonly-mode' : 'portal-shell'}
      className="mx-auto flex min-h-screen max-w-6xl flex-col gap-4 px-4 py-6"
    >
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-border pb-3">
        <div className="flex items-center gap-4">
          <h1 className="text-lg font-semibold text-foreground">Galaxy Project Portal</h1>
          <nav aria-label="Primary" className="flex gap-1">
            {NAV.filter((item) => item.roles === null || item.roles.some((r) => groups.includes(r))).map((item) => (
              <Link
                key={item.to}
                to={item.to}
                className="rounded-md px-3 py-1.5 text-sm text-foreground hover:bg-muted"
                activeProps={{ className: 'rounded-md bg-muted px-3 py-1.5 text-sm font-semibold' }}
              >
                {item.label}
              </Link>
            ))}
          </nav>
        </div>
        <div className="flex items-center gap-3">
          <LiveIndicator />
          {readOnly ? (
            <span data-testid="readonly-badge" className="rounded-full bg-pending-bg px-2.5 py-0.5 text-xs font-medium text-pending">
              Read-only
            </span>
          ) : null}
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
      <StaleBanner />
      <main className="flex-1">
        <Outlet />
      </main>
    </div>
  );
}