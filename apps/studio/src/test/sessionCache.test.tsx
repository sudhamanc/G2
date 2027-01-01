/**
 * Task 1.2 — sign-out cache reset (TM-2; design › Integration › Sign-out cache
 * reset).
 *
 * `SessionCacheReset` clears the in-memory TanStack Query cache (queries and
 * mutations) when `useAuth().status` becomes `signedOut`, so admin rows (roles,
 * profiles with secret references and base URLs, bindings, audit rows) do not
 * survive in the JS heap for the next caller on a shared tab. It is a no-op
 * while the session is `loading` or `signedIn` and renders nothing.
 */
import { render } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, expect, it, vi } from 'vitest';
import { AuthContext, type AuthContextValue, type AuthStatus } from '@/lib/auth/AuthProvider';
import { SessionCacheReset } from '@/lib/auth/SessionCacheReset';
import { rolesOfGroups } from '@/lib/roles';
import { modelProfileFixture, roleFixture } from './helpers';

const ADMIN_KEY = ['admin', 'modelRegistry', 'modelProfileList'];
const IDENTITY_KEY = ['identity', 'roles'];

function makeQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
}

function fakeAuth(status: AuthStatus): AuthContextValue {
  const signedIn = status === 'signedIn';
  return {
    status,
    user: signedIn
      ? {
          sub: 'admin-1',
          groups: ['admin'],
          roles: rolesOfGroups(['admin']),
          email: 'admin@galaxy.test',
        }
      : null,
    getAccessToken: () => (signedIn ? 'admin-access-token' : null),
    signIn: vi.fn(async () => undefined),
    signOut: vi.fn(),
  };
}

/** A query client seeded with admin rows, an identity key and a mutation. */
function seededClient(): QueryClient {
  const queryClient = makeQueryClient();
  queryClient.setQueryData(ADMIN_KEY, [modelProfileFixture({ name: 'fast' })]);
  queryClient.setQueryData(IDENTITY_KEY, [roleFixture({ id: 'r-billing', name: 'billingClerk' })]);
  queryClient.getMutationCache().build(queryClient, {
    mutationKey: ['admin', 'seedMutation'],
    mutationFn: async () => undefined,
  });
  return queryClient;
}

function renderReset(queryClient: QueryClient, status: AuthStatus) {
  return render(
    <AuthContext.Provider value={fakeAuth(status)}>
      <QueryClientProvider client={queryClient}>
        <SessionCacheReset />
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
}

describe('SessionCacheReset — sign-out cache reset (TM-2)', () => {
  it('clears the query and mutation caches when the session signs out', () => {
    const queryClient = seededClient();
    expect(queryClient.getQueryCache().getAll()).toHaveLength(2);
    expect(queryClient.getMutationCache().getAll()).toHaveLength(1);

    const rendered = renderReset(queryClient, 'signedIn');
    // A signed-in render leaves the cache intact.
    expect(queryClient.getQueryCache().getAll()).toHaveLength(2);
    expect(queryClient.getQueryData(ADMIN_KEY)).toEqual([modelProfileFixture({ name: 'fast' })]);

    rendered.rerender(
      <AuthContext.Provider value={fakeAuth('signedOut')}>
        <QueryClientProvider client={queryClient}>
          <SessionCacheReset />
        </QueryClientProvider>
      </AuthContext.Provider>,
    );

    expect(queryClient.getQueryCache().getAll()).toHaveLength(0);
    expect(queryClient.getMutationCache().getAll()).toHaveLength(0);
    expect(queryClient.getQueryData(ADMIN_KEY)).toBeUndefined();
    expect(queryClient.getQueryData(IDENTITY_KEY)).toBeUndefined();
    expect(rendered.container.childNodes).toHaveLength(0);
  });

  it('leaves the cache untouched while the session is signed in or loading', () => {
    const queryClient = seededClient();
    const adminData = [modelProfileFixture({ name: 'fast' })];

    const rendered = renderReset(queryClient, 'signedIn');
    expect(queryClient.getQueryCache().getAll()).toHaveLength(2);
    expect(queryClient.getQueryData(ADMIN_KEY)).toEqual(adminData);
    expect(queryClient.getMutationCache().getAll()).toHaveLength(1);

    rendered.rerender(
      <AuthContext.Provider value={fakeAuth('loading')}>
        <QueryClientProvider client={queryClient}>
          <SessionCacheReset />
        </QueryClientProvider>
      </AuthContext.Provider>,
    );
    expect(queryClient.getQueryCache().getAll()).toHaveLength(2);
    expect(queryClient.getQueryData(ADMIN_KEY)).toEqual(adminData);
    expect(queryClient.getMutationCache().getAll()).toHaveLength(1);
  });

  it('does not clear the cache on a first mount while loading', () => {
    const queryClient = seededClient();
    renderReset(queryClient, 'loading');
    expect(queryClient.getQueryCache().getAll()).toHaveLength(2);
    expect(queryClient.getQueryData(ADMIN_KEY)).toEqual([modelProfileFixture({ name: 'fast' })]);
    expect(queryClient.getMutationCache().getAll()).toHaveLength(1);
  });
});
