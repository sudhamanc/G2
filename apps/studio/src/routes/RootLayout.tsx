/**
 * Root layout — the minimal Studio shell (design › UI app-shell decision
 * tree, branch A): the authenticated app frame and NOTHING pre-built for
 * other Studio areas. Nav grows with the screens that land.
 */
import { Outlet, Link } from '@tanstack/react-router';
import { useAuth } from '@/lib/auth/AuthProvider';

export function RootLayout() {
  const { user, signOut } = useAuth();
  return (
    <div data-testid="studio-shell" className="mx-auto flex min-h-screen max-w-6xl flex-col gap-4 px-4 py-6">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-border pb-3">
        <div className="flex items-center gap-4">
          <h1 className="text-lg font-semibold text-foreground">Galaxy Studio</h1>
          <nav aria-label="Primary" className="flex gap-1">
            <Link
              to="/operations/reference-data"
              className="rounded-md px-3 py-1.5 text-sm text-foreground hover:bg-muted"
              activeProps={{ className: 'rounded-md bg-muted px-3 py-1.5 text-sm font-semibold' }}
            >
              Reference data
            </Link>
          </nav>
        </div>
        <div className="flex items-center gap-3">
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
      <main className="flex-1">
        <Outlet />
      </main>
    </div>
  );
}
