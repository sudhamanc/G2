/**
 * Studio foundation tests (task 2.1): build env, orchestration client wiring,
 * order-operations role vocabulary, RoleGate, and the shared test fixtures for
 * the order-operations screens.
 */
import { useEffect } from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { AuthContext, type AuthContextValue } from '@/lib/auth/AuthProvider';
import { readStudioEnv } from '@/lib/auth/config';
import { ClientsProvider, createGalaxyStudioClients, useApi } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import { hasAnyRole, ORDER_OPERATIONS_VIEW_ROLES, rolesOfGroups, ROLES } from '@/lib/roles';
import { RoleGate } from '@/components/RoleGate';
import {
  fakeOrchestrationClient,
  fakeStudioClients,
  falloutTaskFixture,
  jobFixture,
  liveEventFixture,
  orderStatusFixture,
  processFlowFixture,
} from './helpers';

interface RecordedRequest {
  method: string;
  url: string;
  headers: Record<string, string>;
  body: string;
}

/** Records the outgoing Request through openapi-fetch + the auth wrapper. */
function recordingFetch(
  status = 200,
  body: unknown = [],
  extraHeaders: Record<string, string> = {},
): { fetchImpl: typeof fetch; seen: RecordedRequest[] } {
  const seen: RecordedRequest[] = [];
  const fetchImpl = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const request = new Request(input, init);
    const text = request.method === 'GET' ? '' : await request.clone().text();
    seen.push({
      method: request.method,
      url: request.url,
      headers: Object.fromEntries(request.headers.entries()),
      body: text,
    });
    return new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json', ...extraHeaders },
    });
  };
  return { fetchImpl: fetchImpl as typeof fetch, seen };
}

function studioClients(fetchImpl: typeof fetch, orchestrationApiBaseUrl = 'https://orch.example.test/') {
  return createGalaxyStudioClients({
    productCatalogApiBaseUrl: '',
    serviceCatalogApiBaseUrl: '',
    orchestrationApiBaseUrl,
    getAccessToken: () => 'ops-access-token',
    fetchImpl,
  });
}

describe('studio__foundation__readStudioEnv_defaults_and_values', () => {
  it('defaults the orchestration base to same-origin and the live endpoint to null', () => {
    const env = readStudioEnv({});
    expect(env.orchestrationApiBaseUrl).toBe('');
    expect(env.appsyncEventsUrl).toBeNull();
    expect(env.productCatalogApiBaseUrl).toBe('');
    expect(env.serviceCatalogApiBaseUrl).toBe('');
    expect(env.identityAccessApiBaseUrl).toBe('');
    expect(env.cognito).toBeNull();
  });

  it('reads VITE_ORCHESTRATION_API_BASE_URL and VITE_APPSYNC_EVENTS_URL while keeping the existing fields', () => {
    const env = readStudioEnv({
      VITE_ORCHESTRATION_API_BASE_URL: 'https://orchestration-api.example.test',
      VITE_APPSYNC_EVENTS_URL: 'wss://events.example.test/event/realtime',
      VITE_PRODUCT_CATALOG_API_BASE_URL: 'https://catalog.example.test',
      VITE_SERVICE_CATALOG_API_BASE_URL: 'https://service.example.test',
      VITE_IDENTITY_ACCESS_API_BASE_URL: 'https://identity-api.example.test',
      VITE_COGNITO_DOMAIN: 'galaxy.auth.example.test',
      VITE_COGNITO_CLIENT_ID: 'client-1',
      VITE_COGNITO_REDIRECT_URI: 'https://studio.example.test/callback',
      VITE_COGNITO_SCOPES: 'openid email',
    });
    expect(env.orchestrationApiBaseUrl).toBe('https://orchestration-api.example.test');
    expect(env.appsyncEventsUrl).toBe('wss://events.example.test/event/realtime');
    expect(env.productCatalogApiBaseUrl).toBe('https://catalog.example.test');
    expect(env.serviceCatalogApiBaseUrl).toBe('https://service.example.test');
    expect(env.identityAccessApiBaseUrl).toBe('https://identity-api.example.test');
    expect(env.cognito).toEqual({
      domain: 'galaxy.auth.example.test',
      clientId: 'client-1',
      redirectUri: 'https://studio.example.test/callback',
      scopes: ['openid', 'email'],
    });
  });

  it('treats an empty live endpoint as not configured', () => {
    expect(readStudioEnv({ VITE_APPSYNC_EVENTS_URL: '' }).appsyncEventsUrl).toBeNull();
  });
});

describe('studio__foundation__orchestration_client', () => {
  it('sends the Bearer token and a generated X-Correlation-Id to the orchestration TMF base', async () => {
    const { fetchImpl, seen } = recordingFetch(200, [{ id: 'plan-po-1' }]);
    const clients = studioClients(fetchImpl);
    expect(clients.orchestration).toBeDefined();
    const result = await clients.orchestration.GET('/processFlow', { params: { query: { limit: 100 } } });
    expect(result.data).toEqual([{ id: 'plan-po-1' }]);
    expect(seen).toHaveLength(1);
    expect(seen[0].url).toBe('https://orch.example.test/tmf-api/processFlowManagement/v4/processFlow?limit=100');
    expect(seen[0].headers.authorization).toBe('Bearer ops-access-token');
    expect(seen[0].headers['x-correlation-id']).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i,
    );
  });

  it('keeps the command Idempotency-Key header and body on POST', async () => {
    const { fetchImpl, seen } = recordingFetch(200, { id: 'ft-2', state: 'open' });
    const clients = studioClients(fetchImpl);
    expect(clients.orchestration).toBeDefined();
    const result = await clients.orchestration.POST('/falloutTask/{id}/actions', {
      params: { path: { id: 'ft-2' }, header: { 'Idempotency-Key': 'key-1' } },
      body: { action: 'retry' },
    });
    expect(result.data).toEqual({ id: 'ft-2', state: 'open' });
    expect(seen[0].method).toBe('POST');
    expect(seen[0].url).toBe('https://orch.example.test/tmf-api/processFlowManagement/v4/falloutTask/ft-2/actions');
    expect(seen[0].headers['idempotency-key']).toBe('key-1');
    expect(JSON.parse(seen[0].body)).toEqual({ action: 'retry' });
  });

  it('throws ApiError carrying the TMF error and correlation id on a non-2xx response', async () => {
    const { fetchImpl } = recordingFetch(
      503,
      { code: 'ServiceUnavailable', reason: 'ServiceUnavailable', message: 'Projection read failed' },
      { 'X-Correlation-Id': 'corr-9' },
    );
    const clients = studioClients(fetchImpl);
    expect(clients.orchestration).toBeDefined();
    let caught: unknown;
    try {
      await clients.orchestration.GET('/orderStatus/{orderId}', { params: { path: { orderId: 'po-1' } } });
    } catch (error) {
      caught = error;
    }
    expect(caught).toBeInstanceOf(ApiError);
    const apiError = caught as ApiError;
    expect(apiError.status).toBe(503);
    expect(apiError.parsed.code).toBe('ServiceUnavailable');
    expect(apiError.parsed.reason).toBe('ServiceUnavailable');
    expect(apiError.parsed.message).toBe('Projection read failed');
    expect(apiError.parsed.correlationId).toBe('corr-9');
  });
});

describe('studio__foundation__identity_access_client', () => {
  function studyIdentityClients(fetchImpl: typeof fetch, identityAccessApiBaseUrl?: string) {
    return createGalaxyStudioClients({
      productCatalogApiBaseUrl: '',
      serviceCatalogApiBaseUrl: '',
      identityAccessApiBaseUrl,
      getAccessToken: () => 'identity-access-token',
      fetchImpl,
    });
  }

  it('sends the Bearer token and a generated X-Correlation-Id to the identity-access TMF base', async () => {
    const { fetchImpl, seen } = recordingFetch(200, { id: 'authority', platformAdmin: false, groupAdmin: false });
    const clients = studyIdentityClients(fetchImpl, 'https://identity.example.test/');
    expect(clients.identityAccess).toBeDefined();
    const result = await clients.identityAccess.GET('/userGroupAuthority');
    expect(result.data).toEqual({ id: 'authority', platformAdmin: false, groupAdmin: false });
    expect(seen).toHaveLength(1);
    expect(seen[0].url).toBe('https://identity.example.test/tmf-api/identityAccessManagement/v1/userGroupAuthority');
    expect(seen[0].headers.authorization).toBe('Bearer identity-access-token');
    expect(seen[0].headers['x-correlation-id']).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i,
    );
  });

  it('defaults the identity-access client base to same-origin', () => {
    const clients = studyIdentityClients(async () => new Response('{}', { status: 200 }));
    expect(clients.identityAccess).toBeDefined();
  });

  it('keeps the command Idempotency-Key header and body on POST', async () => {
    const { fetchImpl, seen } = recordingFetch(201, { id: 'g-1', name: 'Connectivity PMs' });
    const clients = studyIdentityClients(fetchImpl, 'https://identity.example.test');
    expect(clients.identityAccess).toBeDefined();
    const result = await clients.identityAccess.POST('/userGroup', {
      params: { header: { 'Idempotency-Key': 'key-1' } },
      body: { name: 'Connectivity PMs', administrators: [{ id: 'pm-1' }] },
    });
    expect(result.data).toEqual({ id: 'g-1', name: 'Connectivity PMs' });
    expect(seen[0].method).toBe('POST');
    expect(seen[0].url).toBe('https://identity.example.test/tmf-api/identityAccessManagement/v1/userGroup');
    expect(seen[0].headers['idempotency-key']).toBe('key-1');
    expect(seen[0].headers.authorization).toBe('Bearer identity-access-token');
    expect(seen[0].headers['x-correlation-id']).toBeTruthy();
    expect(JSON.parse(seen[0].body)).toEqual({ name: 'Connectivity PMs', administrators: [{ id: 'pm-1' }] });
  });

  it('throws ApiError carrying the TMF reason and correlation id on a non-2xx response', async () => {
    const { fetchImpl } = recordingFetch(
      503,
      { code: 'PolicyServiceUnavailable', reason: 'PolicyServiceUnavailable', message: 'Policy service unavailable' },
      { 'X-Correlation-Id': 'corr-9' },
    );
    const clients = studyIdentityClients(fetchImpl, 'https://identity.example.test');
    expect(clients.identityAccess).toBeDefined();
    let caught: unknown;
    try {
      await clients.identityAccess.GET('/userGroupAuthority');
    } catch (error) {
      caught = error;
    }
    expect(caught).toBeInstanceOf(ApiError);
    const apiError = caught as ApiError;
    expect(apiError.status).toBe(503);
    expect(apiError.parsed.reason).toBe('PolicyServiceUnavailable');
    expect(apiError.parsed.correlationId).toBe('corr-9');
  });
});

describe('studio__foundation__order_operations_view_roles', () => {
  it('accepts orderOperations, admin and the legacy order-operations alias', () => {
    expect(ORDER_OPERATIONS_VIEW_ROLES).toEqual([ROLES.orderOperations, ROLES.admin]);
    expect(hasAnyRole(['orderOperations'], ORDER_OPERATIONS_VIEW_ROLES)).toBe(true);
    expect(hasAnyRole(['admin'], ORDER_OPERATIONS_VIEW_ROLES)).toBe(true);
    expect(hasAnyRole(['order-operations'], ORDER_OPERATIONS_VIEW_ROLES)).toBe(true);
    expect(rolesOfGroups(['order-operations'])).toEqual(['orderOperations']);
  });

  it('refuses catalogManager, customerProjectManager and integrationEngineer', () => {
    for (const group of ['catalogManager', 'customerProjectManager', 'integrationEngineer']) {
      expect(hasAnyRole([group], ORDER_OPERATIONS_VIEW_ROLES)).toBe(false);
    }
    expect(hasAnyRole([], ORDER_OPERATIONS_VIEW_ROLES)).toBe(false);
  });
});

describe('studio__foundation__test_helpers', () => {
  it('gives fakeStudioClients an orchestration member sharing the call log', async () => {
    const fake = fakeStudioClients({ GET: async () => ({ data: [] }) });
    expect(fake.clients.orchestration).toBeDefined();
    await fake.clients.orchestration.GET('/processFlow', { params: { query: { limit: 100 } } });
    expect(fake.calls).toHaveLength(1);
    expect(fake.calls[0]).toMatchObject({ method: 'GET', path: '/processFlow', query: { limit: 100 } });
  });

  it('dispatches fakeOrchestrationClient by path, records the call and throws ApiError from an error result', async () => {
    const { client, calls } = fakeOrchestrationClient({
      GET: async (path, query) => {
        if (path === '/processFlow' && query?.limit === 100) return { data: [{ id: 'plan-po-1' }] };
        if (path === '/orderStatus/{orderId}') {
          return {
            error: { status: 403, code: 'Forbidden', reason: 'Forbidden', message: 'Denied', correlationId: 'corr-3' },
          };
        }
        return { data: [] };
      },
      POST: async (path, body) =>
        path === '/falloutTask/{id}/actions' && body ? { data: { id: 'ft-2', state: 'open' } } : { data: {} },
    });
    const list = await client.GET('/processFlow', { params: { query: { limit: 100 } } });
    expect(list.data).toEqual([{ id: 'plan-po-1' }]);
    expect(calls[0]).toMatchObject({ method: 'GET', path: '/processFlow', query: { limit: 100 } });

    let caught: unknown;
    try {
      await client.GET('/orderStatus/{orderId}', { params: { path: { orderId: 'po-1' } } });
    } catch (error) {
      caught = error;
    }
    expect(caught).toBeInstanceOf(ApiError);
    expect((caught as ApiError).parsed.correlationId).toBe('corr-3');
    expect(calls[1]).toMatchObject({
      method: 'GET',
      path: '/orderStatus/{orderId}',
      pathParams: { orderId: 'po-1' },
    });

    const action = await client.POST('/falloutTask/{id}/actions', {
      params: { path: { id: 'ft-2' }, header: { 'Idempotency-Key': 'key-1' } },
      body: { action: 'retry' },
    });
    expect(action.data).toEqual({ id: 'ft-2', state: 'open' });
    expect(calls[2]).toMatchObject({
      method: 'POST',
      path: '/falloutTask/{id}/actions',
      pathParams: { id: 'ft-2' },
      body: { action: 'retry' },
      headers: { 'Idempotency-Key': 'key-1' },
    });
  });

  it('defaults fakeStudioClients orchestration reads to an empty collection', async () => {
    const fake = fakeStudioClients({});
    expect(fake.clients.orchestration).toBeDefined();
    const result = await fake.clients.orchestration.GET('/processFlow');
    expect(result.data).toEqual([]);
  });

  it('seeds the order-operations fixtures from the spec GIVENs', () => {
    const plan = processFlowFixture();
    expect(plan).toMatchObject({ id: 'plan-po-1', productOrderId: 'po-1', state: 'active', generation: 2 });
    expect(plan.job?.map((job) => [job.id, job.state])).toEqual([
      ['pi-1', 'completed'],
      ['pi-2', 'waiting'],
      ['pi-3', 'pending'],
    ]);

    const po2Plan = processFlowFixture({ id: 'plan-po-2', productOrderId: 'po-2' });
    expect(po2Plan).toMatchObject({ id: 'plan-po-2', productOrderId: 'po-2', state: 'active', jeopardy: true });
    expect(po2Plan.job?.map((job) => job.id)).toEqual(['pi-4', 'pi-5', 'pi-6']);

    expect(jobFixture({ id: 'pi-2' })).toMatchObject({
      state: 'waiting',
      ponr: true,
      pastPONR: false,
      jeopardy: true,
      stepName: 'Activate security',
    });
    expect(jobFixture({ id: 'pi-3' }).dependsOn).toEqual(['pi-2']);
    expect(jobFixture({ id: 'pi-6' }).pastPONR).toBe(true);
    expect(jobFixture({ id: 'pi-4' }).stepName).toBe('Design connectivity');
    expect(jobFixture({ id: 'pi-5' })).toMatchObject({ state: 'pending', dependsOn: ['pi-4'] });
    expect(jobFixture({ id: 'pi-7' }).state).toBe('pending');

    expect(orderStatusFixture()).toMatchObject({
      productOrderId: 'po-1',
      planId: 'plan-po-1',
      state: 'active',
      jeopardy: true,
      itemsTotal: 3,
      itemsCompleted: 1,
      itemsFailed: 0,
    });
    expect(falloutTaskFixture({ id: 'ft-2' })).toMatchObject({
      state: 'open',
      productOrderId: 'po-1',
      itemId: 'pi-2',
      failureReason: 'adapter-timeout',
      attempts: 3,
    });
    expect(falloutTaskFixture({ id: 'ft-4' })).toMatchObject({
      state: 'open',
      productOrderId: 'po-2',
      itemId: 'pi-4',
      failureReason: 'callback-timeout',
      attempts: 1,
    });
    expect(falloutTaskFixture({ id: 'ft-1' }).state).toBe('resolved');

    const event = liveEventFixture({
      id: 'evt-1',
      type: 'galaxy.orchestration.PlanItemStateChangeEvent',
      subject: 'pi-2',
      orderId: 'po-1',
      correlationId: 'corr-1',
      data: { planItem: { id: 'pi-2', state: 'completed' } },
    });
    expect(event).toEqual({
      id: 'evt-1',
      type: 'galaxy.orchestration.PlanItemStateChangeEvent',
      subject: 'pi-2',
      orderId: 'po-1',
      correlationId: 'corr-1',
      data: { planItem: { id: 'pi-2', state: 'completed' } },
    });
  });
});

function authForGroups(groups: string[]): AuthContextValue {
  return {
    status: 'signedIn',
    user: { sub: 'ops-1', groups, roles: rolesOfGroups(groups), email: 'ops@galaxy.test' },
    getAccessToken: () => 'fake-token',
    signIn: vi.fn(async () => undefined),
    signOut: vi.fn(),
  };
}

/** Gated content that issues an orchestration read when it mounts. */
function GateProbe() {
  const api = useApi();
  useEffect(() => {
    void api.orchestration.GET('/processFlow', { params: { query: { limit: 100 } } });
  }, [api]);
  return <div data-testid="gated-content">order operations content</div>;
}

function renderGate(groups: string[], fake = fakeStudioClients({})) {
  return render(
    <AuthContext.Provider value={authForGroups(groups)}>
      <ClientsProvider clients={fake.clients}>
        <RoleGate roles={ORDER_OPERATIONS_VIEW_ROLES}>
          <GateProbe />
        </RoleGate>
      </ClientsProvider>
    </AuthContext.Provider>,
  );
}

describe('studio__foundation__role_gate', () => {
  it('shows access-refused naming the required roles and issues zero client calls on a miss', () => {
    const fake = fakeStudioClients({});
    renderGate(['catalogManager'], fake);
    expect(screen.getByTestId('access-refused')).toBeInTheDocument();
    const message = screen.getByTestId('access-refused-message');
    expect(message).toHaveTextContent(/orderOperations/);
    expect(message).toHaveTextContent(/admin/);
    expect(screen.queryByTestId('gated-content')).not.toBeInTheDocument();
    expect(fake.calls).toHaveLength(0);
  });

  it('renders the gated content for orderOperations, admin and the legacy order-operations group', async () => {
    for (const groups of [['orderOperations'], ['admin'], ['order-operations']]) {
      const fake = fakeStudioClients({});
      const rendered = renderGate(groups, fake);
      expect(await screen.findByTestId('gated-content')).toBeInTheDocument();
      await waitFor(() => expect(fake.calls.length).toBeGreaterThan(0));
      rendered.unmount();
    }
  });

  it('renders a caller-provided fallback on a miss with zero client calls', () => {
    const fake = fakeStudioClients({});
    render(
      <AuthContext.Provider value={authForGroups(['integrationEngineer'])}>
        <ClientsProvider clients={fake.clients}>
          <RoleGate roles={ORDER_OPERATIONS_VIEW_ROLES} fallback={<p data-testid="custom-fallback">No access</p>}>
            <GateProbe />
          </RoleGate>
        </ClientsProvider>
      </AuthContext.Provider>,
    );
    expect(screen.getByTestId('custom-fallback')).toBeInTheDocument();
    expect(screen.queryByTestId('access-refused')).not.toBeInTheDocument();
    expect(fake.calls).toHaveLength(0);
  });
});
