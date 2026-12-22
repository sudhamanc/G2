/**
 * App providers — wires auth (in-memory Cognito PKCE), TanStack Query and the
 * generated API clients (product-catalog + service-catalog). No AppSync
 * Events channel is needed for the reference-data screen (design › UI:
 * mutations invalidate the list query; the events exist for external
 * consumers).
 */
import { useMemo, type ReactNode } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AuthProvider, useAuth } from '@/lib/auth/AuthProvider';
import { ClientsProvider, createGalaxyStudioClients } from '@/lib/api/clients';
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
  const { getAccessToken } = useAuth();
  const clients = useMemo(
    () =>
      createGalaxyStudioClients({
        productCatalogApiBaseUrl: env.productCatalogApiBaseUrl,
        serviceCatalogApiBaseUrl: env.serviceCatalogApiBaseUrl,
        getAccessToken,
      }),
    [env.productCatalogApiBaseUrl, env.serviceCatalogApiBaseUrl, getAccessToken],
  );
  return <ClientsProvider clients={clients}>{children}</ClientsProvider>;
}
