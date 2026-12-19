/**
 * App providers — wires auth (in-memory Cognito PKCE), the generated API
 * clients, live events (AppSync Events via the Lambda authorizer — never a
 * shared API key, TM-1) and the router.
 */
import { useMemo, type ReactNode } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RouterProvider } from '@tanstack/react-router';
import { AuthProvider, useAuth } from '@/lib/auth/AuthProvider';
import { ClientsProvider, createGalaxyClients } from '@/lib/api/clients';
import { LiveEventsProvider } from '@/lib/events/LiveEventsProvider';
import { readPortalEnv, type PortalEnv } from '@/lib/auth/config';
import { router } from './router';

export function AppProviders({ children, env }: { children?: ReactNode; env?: PortalEnv }) {
  const resolvedEnv = useMemo(() => env ?? readPortalEnv(), [env]);
  const queryClient = useMemo(
    () =>
      new QueryClient({
        defaultOptions: {
          queries: { retry: false, staleTime: 5_000 },
          mutations: { retry: false },
        },
      }),
    [],
  );
  return (
    <AuthProvider env={resolvedEnv}>
      <QueryClientProvider client={queryClient}>
        <AppInner env={resolvedEnv}>{children}</AppInner>
      </QueryClientProvider>
    </AuthProvider>
  );
}

function AppInner({ env, children }: { env: PortalEnv; children?: ReactNode }) {
  const { user, getAccessToken } = useAuth();
  const clients = useMemo(
    () => createGalaxyClients({ apiBaseUrl: env.apiBaseUrl, getAccessToken }),
    [env.apiBaseUrl, getAccessToken],
  );
  return (
    <ClientsProvider clients={clients}>
      <LiveEventsProvider
        userId={user?.sub ?? null}
        endpoint={env.appsyncEventsUrl}
        getAccessToken={getAccessToken}
      >
        {children ?? <RouterProvider router={router} />}
      </LiveEventsProvider>
    </ClientsProvider>
  );
}