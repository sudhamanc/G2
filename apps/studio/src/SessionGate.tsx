/**
 * SessionGate — the auth guard (design › UI app-shell: "the auth guard +
 * login redirect").
 *
 * Unauthenticated visits are redirected to the Cognito hosted UI (PKCE) once
 * per page load; if Cognito is not configured (local dev without env) or the
 * redirect cannot proceed, the sign-in screen renders instead — the guard
 * never loops. Tokens stay in memory for the session (never localStorage —
 * AGENTS.md §8.5).
 */
import { useEffect, useRef } from 'react';
import { RouterProvider } from '@tanstack/react-router';
import { useAuth } from '@/lib/auth/AuthProvider';
import { router } from './router';

function SignInScreen() {
  const { signIn, status } = useAuth();
  return (
    <div className="mx-auto flex max-w-md flex-col items-center gap-4 px-4 py-24 text-center">
      <h1 className="text-xl font-semibold text-foreground">Galaxy Studio</h1>
      <p className="text-sm text-muted-foreground">
        Sign in with your Galaxy account to manage the operational reference-data registry.
      </p>
      <button
        type="button"
        data-testid="sign-in"
        disabled={status === 'loading'}
        onClick={() => void signIn().catch(() => undefined)}
        className="rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50"
      >
        {status === 'loading' ? 'Starting…' : 'Sign in'}
      </button>
    </div>
  );
}

export function SessionGate() {
  const { status, signIn } = useAuth();
  // Auto-redirect to the hosted UI at most once per page load (no loop when
  // the token exchange fails); a session that was signed in before this page
  // load never auto-redirects after an explicit sign-out.
  const autoRedirectAttempted = useRef(false);
  const hadSession = useRef(false);

  useEffect(() => {
    if (status === 'signedIn') hadSession.current = true;
  }, [status]);

  useEffect(() => {
    if (status === 'signedOut' && !autoRedirectAttempted.current && !hadSession.current) {
      autoRedirectAttempted.current = true;
      void signIn().catch(() => undefined);
    }
  }, [status, signIn]);

  if (status === 'loading') {
    return (
      <div data-testid="auth-loading" role="status" className="mx-auto max-w-md px-4 py-24 text-center text-sm text-muted-foreground">
        Checking your session…
      </div>
    );
  }
  if (status === 'signedOut') return <SignInScreen />;
  return <RouterProvider router={router} />;
}
