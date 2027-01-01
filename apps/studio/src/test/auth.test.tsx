/**
 * Studio shell tests (task 4.1): the auth guard redirects unauthenticated
 * visits to the login flow (Cognito PKCE), the signed-in shell renders, and
 * unknown paths land on the 404 route. Tokens stay in memory — these tests
 * assert the guard's behaviour, never storage.
 */
import { render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RouterProvider } from '@tanstack/react-router';
import { vi } from 'vitest';
import { describe, expect, it } from 'vitest';
import { AuthContext, type AuthContextValue } from '@/lib/auth/AuthProvider';
import { ClientsProvider, type GalaxyStudioClients } from '@/lib/api/clients';
import { SessionGate } from '@/SessionGate';
import { rolesOfGroups } from '@/lib/roles';

function fakeAuth(overrides: Partial<AuthContextValue> = {}): AuthContextValue {
  return {
    status: 'signedOut',
    user: null,
    getAccessToken: () => null,
    signIn: vi.fn(async () => undefined),
    signOut: vi.fn(),
    ...overrides,
  };
}

function fakeClients(): GalaxyStudioClients {
  return {
    productCatalog: { GET: vi.fn(async () => ({ data: [] })), POST: vi.fn(), PATCH: vi.fn() } as unknown as GalaxyStudioClients['productCatalog'],
    serviceCatalog: { GET: vi.fn(async () => ({ data: [] })), POST: vi.fn(), PATCH: vi.fn() } as unknown as GalaxyStudioClients['serviceCatalog'],
    orchestration: { GET: vi.fn(async () => ({ data: [] })), POST: vi.fn() } as unknown as GalaxyStudioClients['orchestration'],
    identityAccess: { GET: vi.fn(async () => ({ data: [] })), POST: vi.fn(), PATCH: vi.fn() } as unknown as GalaxyStudioClients['identityAccess'],
    modelRegistry: {} as unknown as GalaxyStudioClients['modelRegistry'],
  };
}

function renderGate(auth: AuthContextValue) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <AuthContext.Provider value={auth}>
      <QueryClientProvider client={queryClient}>
        <ClientsProvider clients={fakeClients()}>
          <SessionGate />
        </ClientsProvider>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
}

describe('SessionGate — auth guard', () => {
  it('redirects an unauthenticated visit to the login flow', async () => {
    const auth = fakeAuth({ status: 'signedOut' });
    renderGate(auth);
    await waitFor(() => expect(auth.signIn).toHaveBeenCalled());
  });

  it('renders the sign-in screen as the fallback (never loops)', async () => {
    const auth = fakeAuth({ status: 'signedOut', signIn: vi.fn(async () => { throw new Error('not configured'); }) });
    renderGate(auth);
    expect(await screen.findByTestId('sign-in')).toBeInTheDocument();
    await waitFor(() => expect(auth.signIn).toHaveBeenCalledTimes(1));
  });

  it('shows the checking state while the session bootstraps', () => {
    renderGate(fakeAuth({ status: 'loading' }));
    expect(screen.getByTestId('auth-loading')).toBeInTheDocument();
  });

  it('renders the authenticated shell for a signed-in user', async () => {
    const auth = fakeAuth({
      status: 'signedIn',
      user: { sub: 'sub-1', groups: ['orderOperations'], roles: rolesOfGroups(['orderOperations']), email: 'ops@galaxy.test' },
    });
    renderGate(auth);
    expect(await screen.findByTestId('studio-shell')).toBeInTheDocument();
    expect(screen.getByTestId('current-user')).toHaveTextContent('ops@galaxy.test');
  });
});

describe('router — 404 route', () => {
  it('lands unknown paths on the not-found view', async () => {
    // A local router instance so the initial location can be an unknown path
    // (the app router is a module singleton bound to the test URL).
    const { createRootRoute, createRoute, createRouter } = await import('@tanstack/react-router');
    const { NotFoundRoute } = await import('@/routes/NotFoundRoute');
    window.history.replaceState({}, '', '/no-such-page');
    const root = createRootRoute();
    const testRouter = createRouter({
      routeTree: root.addChildren([
        createRoute({ getParentRoute: () => root, path: '/operations/reference-data', component: () => null }),
        // The splat segment is `$` in TanStack Router 1.171 (not `*`).
        createRoute({ getParentRoute: () => root, path: '$', component: NotFoundRoute }),
      ]),
    });
    render(<RouterProvider router={testRouter} />);
    expect(await screen.findByTestId('not-found')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /go to reference data/i })).toBeInTheDocument();
  });
});

describe('roles — legacy group alias', () => {
  it('maps the hyphenated legacy group to the canonical role', () => {
    expect(rolesOfGroups(['order-operations'])).toContain('orderOperations');
    expect(rolesOfGroups(['orderOperations', 'admin'])).toEqual(expect.arrayContaining(['orderOperations', 'admin']));
    expect(rolesOfGroups(['customerProjectManager'])).toEqual([]);
  });
});
