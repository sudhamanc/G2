/**
 * App providers — wires auth (in-memory Cognito PKCE), TanStack Query, the
 * generated API clients (product-catalog, service-catalog, orchestration,
 * identity-access and event-hub) and the Studio live-events provider
 * (design › UI › Studio client wiring).
 * The provider sits above the auth guard/router so the root layout can render
 * the live indicator and stale banner.
 */
import { useMemo, type ReactNode } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AuthProvider, useAuth } from '@/lib/auth/AuthProvider';
import { SessionCacheReset } from '@/lib/auth/SessionCacheReset';
import { ClientsProvider, createGalaxyStudioClients } from '@/lib/api/clients';
import { LiveEventsProvider } from '@/lib/events/LiveEventsProvider';
import { readStudioEnv, type StudioEnv } from '@/lib/auth/config';

export function AppProviders({ children, env }: { children?: ReactNode; env?: StudioEnv }) {
  const resolvedEnv = useMemo(() => env ?? readStudioEnv(), [env]);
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

function AppInner({ env, children }: { env: StudioEnv; children?: ReactNode }) {
  const { user, getAccessToken } = useAuth();
  const clients = useMemo(
    () =>
      createGalaxyStudioClients({
        productCatalogApiBaseUrl: env.productCatalogApiBaseUrl,
        serviceCatalogApiBaseUrl: env.serviceCatalogApiBaseUrl,
        orchestrationApiBaseUrl: env.orchestrationApiBaseUrl,
        identityAccessApiBaseUrl: env.identityAccessApiBaseUrl,
        modelRegistryApiBaseUrl: env.modelRegistryApiBaseUrl ?? '',
        eventHubApiBaseUrl: env.eventHubApiBaseUrl,
        getAccessToken,
      }),
    [
      env.productCatalogApiBaseUrl,
      env.serviceCatalogApiBaseUrl,
      env.orchestrationApiBaseUrl,
      env.identityAccessApiBaseUrl,
      env.modelRegistryApiBaseUrl,
      env.eventHubApiBaseUrl,
      getAccessToken,
    ],
  );
  return (
    <ClientsProvider clients={clients}>
      <SessionCacheReset />
      <LiveEventsProvider
        userId={user?.sub ?? null}
        endpoint={env.appsyncEventsUrl}
        getAccessToken={getAccessToken}
      >
        {children}
      </LiveEventsProvider>
    </ClientsProvider>
  );
}
