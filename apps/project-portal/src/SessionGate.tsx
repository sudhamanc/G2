/**
 * SessionGate — signed-out visitors get the sign-in screen; signed-in users
 * get the router. (Cognito PKCE; tokens in memory only.)
 */
import { RouterProvider } from '@tanstack/react-router';
import { useAuth } from '@/lib/auth/AuthProvider';
import { router } from './router';

function SignInScreen() {
  const { signIn, status } = useAuth();
  return (
    <div className="mx-auto flex max-w-md flex-col items-center gap-4 px-4 py-24 text-center">
      <h1 className="text-xl font-semibold text-foreground">Galaxy Project Portal</h1>
      <p className="text-sm text-muted-foreground">
        Sign in with your Galaxy account to track customer projects, supervision assignments and checklists.
      </p>
      <button
        type="button"
        data-testid="sign-in"
        disabled={status === 'loading'}
        onClick={() => void signIn()}
        className="rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50"
      >
        {status === 'loading' ? 'Starting…' : 'Sign in'}
      </button>
    </div>
  );
}

export function SessionGate() {
  const { status } = useAuth();
  if (status === 'signedOut') return <SignInScreen />;
  return <RouterProvider router={router} />;
}