import { createElement, useEffect } from 'react';
import { render, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { AppProviders } from '@/App';
import { readStudioEnv } from '@/lib/auth/config';
import { EVENT_OPERATOR_ROLES, hasAnyRole, ROLES, rolesOfGroups } from '@/lib/roles';
import { createGalaxyStudioClients, EVENT_HUB_TMF_BASE, useApi } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import {
  deadLetterFixture,
  fakeEventHubClient,
  fakeStudioClients,
  redriveResultFixture,
  tmfError,
} from './helpers';

afterEach(() => {
  delete window.__GALAXY_CONFIG__;
});

interface RecordedRequest {
  method: string;
  url: string;
  headers: Record<string, string>;
  body: string;
}

/** Records the Request openapi-fetch and the auth wrapper build. */
function recordingFetch(
  status = 200,
  body: unknown = [],
  extraHeaders: Record<string, string> = {},
): { fetchImpl: typeof fetch; seen: RecordedRequest[] } {
  const seen: RecordedRequest[] = [];
  const fetchImpl = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const request = new Request(input, init);
    seen.push({
      method: request.method,
      url: request.url,
      headers: Object.fromEntries(request.headers.entries()),
      body: request.method === 'GET' ? '' : await request.clone().text(),
    });
    return new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json', ...extraHeaders },
    });
  };
  return { fetchImpl: fetchImpl as typeof fetch, seen };
}

function eventHubClients(eventHubApiBaseUrl: string | undefined, fetchImpl: typeof fetch) {
  return createGalaxyStudioClients({
    productCatalogApiBaseUrl: '',
    serviceCatalogApiBaseUrl: '',
    eventHubApiBaseUrl,
    getAccessToken: () => 'operator-access-token',
    fetchImpl,
  });
}

/** jsdom/Node `Request` rejects a relative URL; a browser resolves it against the origin. */
function withRelativeRequestResolution<T>(fn: () => Promise<T>): Promise<T> {
  const NativeRequest = globalThis.Request;
  class ResolvingRequest extends NativeRequest {
    constructor(input: RequestInfo | URL, init?: RequestInit) {
      const resolved =
        typeof input === 'string' && input.startsWith('/')
          ? new URL(input, window.location.origin).toString()
          : input;
      super(resolved, init);
    }
  }
  globalThis.Request = ResolvingRequest as unknown as typeof Request;
  return fn().finally(() => {
    globalThis.Request = NativeRequest;
  });
}

it('takes its sign-in settings from the hosting stack and returns people to its own address', () => {
  expect(readStudioEnv({}).cognito).toBeNull();
  window.__GALAXY_CONFIG__ = { VITE_COGNITO_DOMAIN: 'https://sign-in.example', VITE_COGNITO_CLIENT_ID: 'web' };
  expect(readStudioEnv().cognito).toMatchObject({
    domain: 'https://sign-in.example',
    clientId: 'web',
    redirectUri: `${window.location.origin}/`,
  });
});

it('defaults the identity-access API base to same-origin and reads the runtime-config override', () => {
  expect(readStudioEnv({}).identityAccessApiBaseUrl).toBe('');
  expect(readStudioEnv({ VITE_IDENTITY_ACCESS_API_BASE_URL: 'https://identity.example.test' }).identityAccessApiBaseUrl).toBe(
    'https://identity.example.test',
  );
  window.__GALAXY_CONFIG__ = { VITE_IDENTITY_ACCESS_API_BASE_URL: '/' };
  expect(readStudioEnv().identityAccessApiBaseUrl).toBe('/');
});

it('treats an unset or empty event-hub address as not configured and reads the env and runtime-config override', () => {
  expect(readStudioEnv({}).eventHubApiBaseUrl).toBe('');
  expect(readStudioEnv({ VITE_EVENT_HUB_API_BASE_URL: '' }).eventHubApiBaseUrl).toBe('');
  expect(
    readStudioEnv({ VITE_EVENT_HUB_API_BASE_URL: 'https://abc123.execute-api.us-east-2.amazonaws.com' })
      .eventHubApiBaseUrl,
  ).toBe('https://abc123.execute-api.us-east-2.amazonaws.com');
  window.__GALAXY_CONFIG__ = { VITE_EVENT_HUB_API_BASE_URL: '/' };
  expect(readStudioEnv().eventHubApiBaseUrl).toBe('/');
});

it('adds the eventOperator role and gates the dead-letter view on eventOperator or admin', () => {
  expect(ROLES.eventOperator).toBe('eventOperator');
  expect(ROLES.orderOperations).toBe('orderOperations');
  expect(ROLES.admin).toBe('admin');
  expect(EVENT_OPERATOR_ROLES).toEqual(['eventOperator', 'admin']);
  expect(hasAnyRole(['eventOperator'], EVENT_OPERATOR_ROLES)).toBe(true);
  expect(hasAnyRole(['admin'], EVENT_OPERATOR_ROLES)).toBe(true);
  expect(hasAnyRole(['orderOperations'], EVENT_OPERATOR_ROLES)).toBe(false);
  expect(rolesOfGroups(['eventOperator'])).toEqual(['eventOperator']);
});

it('exports the event-hub TMF base and returns a null eventHub client when the address is empty or omitted', () => {
  expect(EVENT_HUB_TMF_BASE).toBe('/tmf-api/event/v4');
  const fetchImpl = async () => new Response('[]', { status: 200 });
  expect(eventHubClients(undefined, fetchImpl).eventHub).toBeNull();
  expect(eventHubClients('', fetchImpl).eventHub).toBeNull();
});

it('builds the event-hub client at the host base and sends the Bearer token and a correlation id', async () => {
  const { fetchImpl, seen } = recordingFetch(200, []);
  const clients = eventHubClients('https://abc123.execute-api.us-east-2.amazonaws.com/', fetchImpl);
  expect(clients.eventHub).toBeTruthy();
  const eventHub = clients.eventHub;
  if (!eventHub) throw new Error('eventHub client missing');
  const result = await eventHub.GET('/deadLetter', { params: { query: { limit: 100 } } });
  expect(result.error).toBeUndefined();
  expect(seen).toHaveLength(1);
  expect(seen[0].method).toBe('GET');
  expect(seen[0].url).toBe(
    'https://abc123.execute-api.us-east-2.amazonaws.com/tmf-api/event/v4/deadLetter?limit=100',
  );
  expect(seen[0].headers.authorization).toBe('Bearer operator-access-token');
  expect(seen[0].headers['x-correlation-id']).toMatch(
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i,
  );
});

it('builds the same-origin event-hub client at /tmf-api/event/v4 for "/"', async () => {
  const { fetchImpl, seen } = recordingFetch(200, []);
  await withRelativeRequestResolution(async () => {
    const clients = eventHubClients('/', fetchImpl);
    expect(clients.eventHub).toBeTruthy();
    const eventHub = clients.eventHub;
    if (!eventHub) throw new Error('eventHub client missing');
    await eventHub.GET('/deadLetter', { params: { query: { limit: 100 } } });
  });
  expect(seen).toHaveLength(1);
  const url = new URL(seen[0].url);
  expect(url.origin).toBe(window.location.origin);
  expect(url.pathname).toBe('/tmf-api/event/v4/deadLetter');
  expect(url.searchParams.get('limit')).toBe('100');
  expect(seen[0].headers.authorization).toBe('Bearer operator-access-token');
});

it('keeps the redrive Idempotency-Key header and no request body on POST', async () => {
  const { fetchImpl, seen } = recordingFetch(200, {
    messageId: 'dl-1',
    consumerId: 'walking-skeleton-demo',
    eventId: 'evt-1',
    redrivenAt: '2026-12-18T10:05:00Z',
  });
  const clients = eventHubClients('https://abc123.execute-api.us-east-2.amazonaws.com', fetchImpl);
  expect(clients.eventHub).toBeTruthy();
  const eventHub = clients.eventHub;
  if (!eventHub) throw new Error('eventHub client missing');
  const result = await eventHub.POST('/deadLetter/{id}/redrive', {
    params: { path: { id: 'dl-1' }, header: { 'Idempotency-Key': 'key-1' } },
  });
  expect(result.data).toEqual({
    messageId: 'dl-1',
    consumerId: 'walking-skeleton-demo',
    eventId: 'evt-1',
    redrivenAt: '2026-12-18T10:05:00Z',
  });
  expect(seen[0].method).toBe('POST');
  expect(seen[0].url).toBe(
    'https://abc123.execute-api.us-east-2.amazonaws.com/tmf-api/event/v4/deadLetter/dl-1/redrive',
  );
  expect(seen[0].headers['idempotency-key']).toBe('key-1');
  expect(seen[0].body).toBe('');
});

it('throws ApiError carrying the TMF error and correlation id through the shared auth fetch', async () => {
  const { fetchImpl } = recordingFetch(
    503,
    { code: 'ServiceUnavailable', reason: 'ServiceUnavailable', message: 'Dead-letter listing failed' },
    { 'X-Correlation-Id': 'corr-9' },
  );
  const clients = eventHubClients('https://abc123.execute-api.us-east-2.amazonaws.com', fetchImpl);
  expect(clients.eventHub).toBeTruthy();
  const eventHub = clients.eventHub;
  if (!eventHub) throw new Error('eventHub client missing');
  let caught: unknown;
  try {
    await eventHub.GET('/deadLetter');
  } catch (error) {
    caught = error;
  }
  expect(caught).toBeInstanceOf(ApiError);
  const apiError = caught as ApiError;
  expect(apiError.status).toBe(503);
  expect(apiError.parsed.reason).toBe('ServiceUnavailable');
  expect(apiError.parsed.correlationId).toBe('corr-9');
});

it('fakeEventHubClient dispatches GET/POST by path, records calls and throws ApiError from error results', async () => {
  const { client, calls } = fakeEventHubClient({
    GET: async (path, query) =>
      path === '/deadLetter' && query?.limit === 100
        ? { data: [deadLetterFixture({ id: 'dl-1' })] }
        : tmfError(404, 'NotFound', 'Dead-lettered message not found', 'corr-4'),
    POST: async (path, body, headers) =>
      path === '/deadLetter/{id}/redrive' && body === undefined && headers?.['Idempotency-Key'] === 'key-1'
        ? { data: redriveResultFixture() }
        : tmfError(403, 'Forbidden', 'Denied', 'corr-5'),
  });
  const list = await client.GET('/deadLetter', { params: { query: { limit: 100 } } });
  expect(list.data).toEqual([deadLetterFixture({ id: 'dl-1' })]);
  expect(calls[0]).toMatchObject({ method: 'GET', path: '/deadLetter', query: { limit: 100 } });

  let caught: unknown;
  try {
    await client.GET('/deadLetter/{id}', { params: { path: { id: 'dl-2' } } });
  } catch (error) {
    caught = error;
  }
  expect(caught).toBeInstanceOf(ApiError);
  expect((caught as ApiError).parsed.status).toBe(404);
  expect((caught as ApiError).parsed.correlationId).toBe('corr-4');
  expect(calls[1]).toMatchObject({ method: 'GET', path: '/deadLetter/{id}', pathParams: { id: 'dl-2' } });

  const redriven = await client.POST('/deadLetter/{id}/redrive', {
    params: { path: { id: 'dl-1' }, header: { 'Idempotency-Key': 'key-1' } },
  });
  expect(redriven.data).toEqual(redriveResultFixture());
  expect(calls[2]).toMatchObject({
    method: 'POST',
    path: '/deadLetter/{id}/redrive',
    pathParams: { id: 'dl-1' },
    headers: { 'Idempotency-Key': 'key-1' },
  });
  expect(calls[2].body).toBeUndefined();
});

it('fakeStudioClients wires an eventHub client sharing the call log and seeds the dead-letter fixtures', async () => {
  const fake = fakeStudioClients({
    GET: async () => ({ data: [deadLetterFixture({ id: 'dl-1' })] }),
  });
  expect(fake.clients.eventHub).toEqual(expect.anything());
  const list = await fake.clients.eventHub?.GET('/deadLetter');
  expect(list?.data).toEqual([deadLetterFixture({ id: 'dl-1' })]);
  expect(fake.calls).toHaveLength(1);
  expect(fake.calls[0]).toMatchObject({ method: 'GET', path: '/deadLetter' });

  const dl1 = deadLetterFixture({ id: 'dl-1' });
  expect(dl1).toMatchObject({
    id: 'dl-1',
    messageId: 'dl-1',
    '@type': 'DeadLetterMessage',
    consumerId: 'walking-skeleton-demo',
    approximateReceiveCount: 5,
  });
  expect(dl1.body).toMatchObject({
    'detail-type': 'galaxy.product-ordering.ProductOrderStateChangeEvent',
    detail: { type: 'galaxy.product-ordering.ProductOrderStateChangeEvent' },
  });

  const dl2 = deadLetterFixture({ id: 'dl-2' });
  expect(dl2).toMatchObject({ id: 'dl-2', consumerId: 'project-management' });
  expect(dl2.body).toMatchObject({ detail: { type: 'galaxy.orchestration.PlanItemFalloutEvent' } });

  const dl3 = deadLetterFixture({ id: 'dl-3' });
  expect(dl3.body).toEqual({ raw: 'not-json' });

  expect(redriveResultFixture()).toEqual({
    messageId: 'dl-1',
    consumerId: 'walking-skeleton-demo',
    eventId: 'evt-1',
    redrivenAt: '2026-12-18T10:05:00Z',
  });
  expect(redriveResultFixture({ messageId: 'dl-2', eventId: null })).toMatchObject({
    messageId: 'dl-2',
    consumerId: 'walking-skeleton-demo',
    eventId: null,
  });
  expect(tmfError(404, 'NotFound', 'Dead-lettered message not found', 'corr-4')).toEqual({
    error: {
      status: 404,
      code: '404',
      reason: 'NotFound',
      message: 'Dead-lettered message not found',
      correlationId: 'corr-4',
    },
  });
});

function EventHubProbe() {
  const api = useApi();
  useEffect(() => {
    void api.eventHub?.GET('/deadLetter', { params: { query: { limit: 100 } } });
  }, [api]);
  return createElement('div', { 'data-testid': 'event-hub-probe' });
}

it('wires eventHubApiBaseUrl from AppProviders into the event-hub client', async () => {
  const seen: string[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      seen.push(request.url);
      return new Response(JSON.stringify([]), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }),
  );
  try {
    render(
      createElement(
        AppProviders,
        {
          env: {
            cognito: null,
            productCatalogApiBaseUrl: '',
            serviceCatalogApiBaseUrl: '',
            orchestrationApiBaseUrl: '',
            identityAccessApiBaseUrl: '',
            eventHubApiBaseUrl: 'https://abc123.execute-api.us-east-2.amazonaws.com',
            appsyncEventsUrl: null,
          },
        },
        createElement(EventHubProbe),
      ),
    );
    await waitFor(() => expect(seen.length).toBeGreaterThan(0));
  } finally {
    vi.unstubAllGlobals();
  }
  expect(seen[0]).toBe(
    'https://abc123.execute-api.us-east-2.amazonaws.com/tmf-api/event/v4/deadLetter?limit=100',
  );
});
