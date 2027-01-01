/**
 * Task 1.2 — model-registry client wiring (design › Integration › Client wiring
 * and › Sign-out cache reset, Decision D6).
 *
 * Verifies:
 * - `readStudioEnv` yields `modelRegistryApiBaseUrl` from
 *   `VITE_MODEL_REGISTRY_API_BASE_URL` (empty default, build value,
 *   runtime-config override);
 * - `MODEL_REGISTRY_TMF_BASE` is `/tmf-api/modelRegistryManagement/v1` and the
 *   factory builds the client at the host base or same-origin for `''`/`'/'`;
 * - requests carry the in-memory Bearer token and a generated `X-Correlation-Id`
 *   UUID; commands preserve `Idempotency-Key` and the merge-patch `Content-Type`;
 * - the connectivity test call sends no `Idempotency-Key` and no body;
 * - `AppProviders` passes `modelRegistryApiBaseUrl` into the client;
 * - `fakeStudioClients` wires a modelRegistry fake sharing the call log and the
 *   admin fixtures carry the design's seed values.
 */
import { createElement, useEffect } from 'react';
import { render, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { AppProviders } from '@/App';
import { readStudioEnv } from '@/lib/auth/config';
import { createGalaxyStudioClients, MODEL_REGISTRY_TMF_BASE, useApi } from '@/lib/api/clients';
import {
  agentModelBindingFixture,
  auditEntryFixture,
  fakeStudioClients,
  modelProfileFixture,
  profileTestResultFixture,
  registryAuditEntryFixture,
  roleFixture,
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

function modelRegistryClients(
  modelRegistryApiBaseUrl: string | undefined,
  fetchImpl: typeof fetch,
) {
  return createGalaxyStudioClients({
    productCatalogApiBaseUrl: '',
    serviceCatalogApiBaseUrl: '',
    modelRegistryApiBaseUrl,
    getAccessToken: () => 'admin-access-token',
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

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

it('defaults the model-registry API base to same-origin and reads the build value and runtime-config override', () => {
  expect(readStudioEnv({}).modelRegistryApiBaseUrl).toBe('');
  expect(
    readStudioEnv({ VITE_MODEL_REGISTRY_API_BASE_URL: 'https://model-registry.example.test' })
      .modelRegistryApiBaseUrl,
  ).toBe('https://model-registry.example.test');
  window.__GALAXY_CONFIG__ = { VITE_MODEL_REGISTRY_API_BASE_URL: '/' };
  expect(readStudioEnv().modelRegistryApiBaseUrl).toBe('/');
});

it('exports the model-registry TMF base and builds the client at the host base with Bearer and correlation headers', async () => {
  expect(MODEL_REGISTRY_TMF_BASE).toBe('/tmf-api/modelRegistryManagement/v1');
  const { fetchImpl, seen } = recordingFetch(200, []);
  const clients = modelRegistryClients('https://model-registry.example.test/', fetchImpl);
  expect(clients.modelRegistry).toBeDefined();
  const result = await clients.modelRegistry.GET('/modelProfile', {
    params: { query: { limit: 200 } },
  });
  expect(result.error).toBeUndefined();
  expect(seen).toHaveLength(1);
  expect(seen[0].method).toBe('GET');
  expect(seen[0].url).toBe(
    'https://model-registry.example.test/tmf-api/modelRegistryManagement/v1/modelProfile?limit=200',
  );
  expect(seen[0].headers.authorization).toBe('Bearer admin-access-token');
  expect(seen[0].headers['x-correlation-id']).toMatch(UUID_RE);
});

it('builds the same-origin model-registry client at /tmf-api/modelRegistryManagement/v1 for "" and "/"', async () => {
  for (const base of ['', '/']) {
    const { fetchImpl, seen } = recordingFetch(200, []);
    await withRelativeRequestResolution(async () => {
      const clients = modelRegistryClients(base, fetchImpl);
      expect(clients.modelRegistry).toBeDefined();
      await clients.modelRegistry.GET('/modelProfile', { params: { query: { limit: 200 } } });
    });
    expect(seen).toHaveLength(1);
    const url = new URL(seen[0].url);
    expect(url.origin).toBe(window.location.origin);
    expect(url.pathname).toBe('/tmf-api/modelRegistryManagement/v1/modelProfile');
    expect(url.searchParams.get('limit')).toBe('200');
    expect(seen[0].headers.authorization).toBe('Bearer admin-access-token');
  }
});

it('preserves a command Idempotency-Key and the merge-patch Content-Type', async () => {
  const create = recordingFetch(201, { id: 'p-slowpoke', name: 'slowpoke' });
  const createClients = modelRegistryClients(
    'https://model-registry.example.test',
    create.fetchImpl,
  );
  await createClients.modelRegistry.POST('/modelProfile', {
    params: { header: { 'Idempotency-Key': 'key-create' } },
    body: {
      name: 'slowpoke',
      provider: 'vllm',
      baseUrl: 'https://vllm.example.test/v1',
      modelId: 'llama-3',
      authType: 'apiKey',
      secretReference: 'galaxy-model-slowpoke',
      timeoutSeconds: 90,
      maxTokens: 2048,
    },
  });
  expect(create.seen[0].method).toBe('POST');
  expect(create.seen[0].url).toBe(
    'https://model-registry.example.test/tmf-api/modelRegistryManagement/v1/modelProfile',
  );
  expect(create.seen[0].headers['idempotency-key']).toBe('key-create');
  expect(JSON.parse(create.seen[0].body)).toMatchObject({ name: 'slowpoke' });

  const patch = recordingFetch(200, { id: 'p-fast', name: 'fast' });
  const patchClients = modelRegistryClients(
    'https://model-registry.example.test',
    patch.fetchImpl,
  );
  await patchClients.modelRegistry.PATCH('/modelProfile/{id}', {
    params: { path: { id: 'p-fast' }, header: { 'Idempotency-Key': 'key-patch' } },
    headers: { 'Content-Type': 'application/merge-patch+json' },
    body: { modelId: 'claude-3-5-sonnet-20241022' },
  });
  expect(patch.seen[0].method).toBe('PATCH');
  expect(patch.seen[0].url).toBe(
    'https://model-registry.example.test/tmf-api/modelRegistryManagement/v1/modelProfile/p-fast',
  );
  expect(patch.seen[0].headers['idempotency-key']).toBe('key-patch');
  expect(patch.seen[0].headers['content-type']).toBe('application/merge-patch+json');
  expect(JSON.parse(patch.seen[0].body)).toEqual({ modelId: 'claude-3-5-sonnet-20241022' });
});

it('sends the connectivity test with no Idempotency-Key and no body', async () => {
  const { fetchImpl, seen } = recordingFetch(200, {
    id: 'p-fast-test',
    href: '/tmf-api/modelRegistryManagement/v1/modelProfile/p-fast/testResult',
    '@type': 'ModelProfileTestResult',
    profile: { id: 'p-fast' },
    status: 'healthy',
    reason: null,
    testedAt: '2026-12-08T10:05:00Z',
  });
  const clients = modelRegistryClients('https://model-registry.example.test', fetchImpl);
  const result = await clients.modelRegistry.POST('/modelProfile/{id}/test', {
    params: { path: { id: 'p-fast' } },
  });
  expect(result.data).toMatchObject({ status: 'healthy' });
  expect(seen[0].method).toBe('POST');
  expect(seen[0].url).toBe(
    'https://model-registry.example.test/tmf-api/modelRegistryManagement/v1/modelProfile/p-fast/test',
  );
  expect(Object.keys(seen[0].headers).map((key) => key.toLowerCase())).not.toContain(
    'idempotency-key',
  );
  expect(seen[0].body).toBe('');
});

it('fakeStudioClients wires a modelRegistry client sharing the call log', async () => {
  const fake = fakeStudioClients({
    GET: async () => ({ data: [modelProfileFixture({ name: 'fast' })] }),
  });
  expect(fake.clients.modelRegistry).toEqual(expect.anything());
  const list = await fake.clients.modelRegistry.GET('/modelProfile', {
    params: { query: { limit: 200 } },
  });
  expect(list.data).toEqual([modelProfileFixture({ name: 'fast' })]);
  expect(fake.calls).toHaveLength(1);
  expect(fake.calls[0]).toMatchObject({
    method: 'GET',
    path: '/modelProfile',
    query: { limit: 200 },
  });
});

function ModelRegistryProbe() {
  const api = useApi();
  useEffect(() => {
    void api.modelRegistry.GET('/modelProfile', { params: { query: { limit: 200 } } });
  }, [api]);
  return createElement('div', { 'data-testid': 'model-registry-probe' });
}

it('wires modelRegistryApiBaseUrl from AppProviders into the model-registry client', async () => {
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
            modelRegistryApiBaseUrl: 'https://model-registry.example.test',
            eventHubApiBaseUrl: '',
            appsyncEventsUrl: null,
          },
        },
        createElement(ModelRegistryProbe),
      ),
    );
    await waitFor(() => expect(seen.length).toBeGreaterThan(0));
  } finally {
    vi.unstubAllGlobals();
  }
  expect(seen[0]).toBe(
    'https://model-registry.example.test/tmf-api/modelRegistryManagement/v1/modelProfile?limit=200',
  );
});

it('provides the admin seed fixtures for roles, profiles, bindings, audit entries and connectivity', () => {
  const admin = roleFixture({ id: 'r-admin', name: 'admin' });
  expect(admin).toMatchObject({
    id: 'r-admin',
    name: 'admin',
    isSystem: true,
    description: 'Platform administrator — sees all customers and all admin APIs.',
  });
  expect(roleFixture({ id: 'r-billing', name: 'billingClerk' })).toMatchObject({
    name: 'billingClerk',
    isSystem: false,
    description: 'Can read billing-bridge records.',
  });

  expect(modelProfileFixture({ name: 'reasoning' })).toMatchObject({
    id: '9c1f4a2e-0000-4000-8000-000000000001',
    name: 'reasoning',
    provider: 'openai',
    modelId: 'gpt-4o',
    baseUrl: 'https://api.openai.com/v1',
    authType: 'apiKey',
    secretReference: 'galaxy-model-openai-primary',
    timeoutSeconds: 60,
    maxTokens: 4096,
    fallbackProfileName: 'fast',
    state: 'active',
  });
  expect(modelProfileFixture({ name: 'fast' })).toMatchObject({
    id: '9c1f4a2e-0000-4000-8000-000000000002',
    name: 'fast',
    fallbackProfileName: null,
    state: 'active',
  });
  expect(modelProfileFixture({ name: 'slowpoke' })).toMatchObject({
    name: 'slowpoke',
    state: 'inactive',
  });

  expect(agentModelBindingFixture({ agent: 'order-intake' })).toMatchObject({
    agent: 'order-intake',
    profileName: 'reasoning',
  });

  expect(auditEntryFixture({ id: 'e-2' })).toMatchObject({
    actor: 'admin-demo-sub',
    actorKind: 'user',
    action: 'assignment.create',
    target: '9c4e8a1b-0000-4000-8000-000000000002',
    outcome: 'success',
    correlationId: 'corr-b-2',
    createdAt: '2026-12-04T10:10:00Z',
  });
  expect(auditEntryFixture({ id: 'e-1' })).toMatchObject({
    actor: 'pm-1',
    action: 'request.denied',
    outcome: 'denied',
    correlationId: 'corr-a-1',
    createdAt: '2026-12-04T10:00:00Z',
  });

  expect(registryAuditEntryFixture({ id: 'r-1' })).toMatchObject({
    actor: 'admin-user-sub',
    action: 'binding.rebind',
    targetType: 'agentModelBinding',
    targetName: 'order-intake',
    changedFields: [{ field: 'profileName', oldValue: 'reasoning', newValue: 'fast' }],
    correlationId: 'corr-rebind-123',
    createdAt: '2026-12-08T10:20:00Z',
  });
  expect(registryAuditEntryFixture({ id: 'r-2' })).toMatchObject({
    action: 'profile.update',
    targetType: 'modelProfile',
    targetName: 'reasoning',
    changedFields: [{ field: 'modelId', oldValue: 'model-a', newValue: 'model-b' }],
    correlationId: 'corr-2',
    createdAt: '2026-12-08T10:30:00Z',
  });

  expect(profileTestResultFixture()).toMatchObject({
    status: 'healthy',
    reason: null,
    testedAt: '2026-12-08T10:05:00Z',
  });
  expect(profileTestResultFixture({ status: 'unhealthy', reason: 'timeout' })).toMatchObject({
    status: 'unhealthy',
    reason: 'timeout',
  });
});
