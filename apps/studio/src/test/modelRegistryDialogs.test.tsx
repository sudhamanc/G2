/**
 * Task 2.2 — Model registry unit tests (design › UI › Model registry screen,
 * › Service and query layer, › Forms and validation, › Command idempotency
 * lifecycle, › Rendering conventions; studio spec "Model registry screen lists
 * profiles and agent bindings without credentials", "Model registry screen
 * creates and edits model profiles", "Model registry screen activates and
 * deactivates profiles with confirmation", "Model registry screen tests a
 * profile's connectivity", "Model registry screen binds and rebinds agents to
 * profiles", "Admin commands carry an idempotency key and apply once";
 * threat-model T4, T5, T6, I1, I7, V-4, V-5, V-9, V-11).
 *
 * Covers `modelRegistryFormat.ts`, `modelRegistryQueries.ts`,
 * `ModelProfileFormDialog.tsx` and `AgentBindingDialog.tsx`.
 */
import { useState, type ReactNode } from 'react';
import { act, renderHook, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { components as ModelRegistryComponents } from '@galaxy/api-clients/generated/model-registry';
import { adminQueryKeys } from '@/features/admin-common/adminQueryKeys';
import * as modelRegistryFormat from '@/features/model-registry/modelRegistryFormat';
import * as modelRegistryQueries from '@/features/model-registry/modelRegistryQueries';
import { AgentBindingDialog } from '@/features/model-registry/AgentBindingDialog';
import { ModelProfileFormDialog } from '@/features/model-registry/ModelProfileFormDialog';
import { AuthContext, type AuthContextValue } from '@/lib/auth/AuthProvider';
import { ClientsProvider } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import { rolesOfGroups } from '@/lib/roles';
import {
  agentModelBindingFixture,
  fakeStudioClients,
  modelProfileFixture,
  profileTestResultFixture,
  type FakeCall,
  type FakeClientOptions,
  tmfError,
} from './helpers';
import { renderStudioProviders, type StudioUser } from './studioRender';

type ModelProfile = ModelRegistryComponents['schemas']['ModelProfile'];
type ModelProfileCreate = ModelRegistryComponents['schemas']['ModelProfileCreate'];
type ModelProfileUpdate = ModelRegistryComponents['schemas']['ModelProfileUpdate'];
type ModelProfileTestResult = ModelRegistryComponents['schemas']['ModelProfileTestResult'];
type AgentModelBinding = ModelRegistryComponents['schemas']['AgentModelBinding'];
type AgentModelBindingCreate = ModelRegistryComponents['schemas']['AgentModelBindingCreate'];
type AgentModelBindingUpdate = ModelRegistryComponents['schemas']['AgentModelBindingUpdate'];

const ADMIN_USER: StudioUser = { sub: 'admin-1', groups: ['admin'], email: 'admin@galaxy.test' };

/* -------------------------------------------------------------------------- */
/* Format                                                                     */
/* -------------------------------------------------------------------------- */

describe('studio__model_registry__format', () => {
  const {
    formatValue,
    formatChangedField,
    formatTimestamp,
    formatList,
    profileStateTone,
    connectivityStatusTone,
    auditOutcomeTone,
    profileStateTriggerTestId,
    profileNameForId,
  } = modelRegistryFormat;

  it('formatValue renders null and undefined as an em dash and booleans and numbers as strings', () => {
    expect(formatValue(null)).toBe('—');
    expect(formatValue(undefined)).toBe('—');
    expect(formatValue(true)).toBe('true');
    expect(formatValue(false)).toBe('false');
    expect(formatValue(42)).toBe('42');
    expect(formatValue(0)).toBe('0');
    expect(formatValue('openai')).toBe('openai');
  });

  it('formatChangedField renders "field: old → new" using formatValue for both sides', () => {
    expect(
      formatChangedField({ field: 'profileName', oldValue: 'reasoning', newValue: 'fast' }),
    ).toBe('profileName: reasoning → fast');
    expect(
      formatChangedField({ field: 'fallbackProfileName', oldValue: null, newValue: 'fast' }),
    ).toBe('fallbackProfileName: — → fast');
    expect(formatChangedField({ field: 'maxTokens', oldValue: 2048, newValue: undefined })).toBe(
      'maxTokens: 2048 → —',
    );
  });

  it('formatTimestamp renders the ISO string verbatim and an em dash when absent', () => {
    expect(formatTimestamp('2026-12-08T10:20:00Z')).toBe('2026-12-08T10:20:00Z');
    expect(formatTimestamp(null)).toBe('—');
    expect(formatTimestamp(undefined)).toBe('—');
    expect(formatTimestamp('')).toBe('—');
  });

  it('formatList renders an em dash for an empty or absent list and joins values otherwise', () => {
    expect(formatList([])).toBe('—');
    expect(formatList(null)).toBe('—');
    expect(formatList(undefined)).toBe('—');
    expect(formatList(['a', 'b'])).toBe('a, b');
  });

  it('maps profile state, connectivity status and audit outcome to StatusBadge tones', () => {
    expect(profileStateTone('active')).toBe('success');
    expect(profileStateTone('inactive')).toBe('cancelled');
    expect(connectivityStatusTone('healthy')).toBe('success');
    expect(connectivityStatusTone('unhealthy')).toBe('danger');
    expect(auditOutcomeTone('success')).toBe('success');
    expect(auditOutcomeTone('denied')).toBe('danger');
    expect(auditOutcomeTone('failed')).toBe('danger');
  });

  it('profileStateTriggerTestId picks activate for an inactive profile and deactivate for an active one', () => {
    expect(profileStateTriggerTestId({ id: 'p-fast', state: 'active' })).toBe(
      'model-profile-deactivate-p-fast',
    );
    expect(profileStateTriggerTestId({ id: 'p-slow', state: 'inactive' })).toBe(
      'model-profile-activate-p-slow',
    );
  });

  it('profileNameForId looks a profile name up by id and returns null when unknown', () => {
    const profiles = [
      { id: 'p-1', name: 'reasoning' },
      { id: 'p-2', name: 'fast' },
    ];
    expect(profileNameForId(profiles, 'p-2')).toBe('fast');
    expect(profileNameForId(profiles, 'p-missing')).toBeNull();
  });
});

/* -------------------------------------------------------------------------- */
/* Query hooks                                                                 */
/* -------------------------------------------------------------------------- */

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Provider stack for hook tests (auth context, TanStack Query, fake clients). */
function hookHarness(clients: FakeClientOptions = {}) {
  const fake = fakeStudioClients(clients);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const authValue: AuthContextValue = {
    status: 'signedIn',
    user: {
      sub: ADMIN_USER.sub,
      groups: ADMIN_USER.groups,
      roles: rolesOfGroups(ADMIN_USER.groups),
      email: ADMIN_USER.email,
    },
    getAccessToken: () => 'fake-token',
    signIn: vi.fn(async () => undefined),
    signOut: vi.fn(),
  };
  const wrapper = ({ children }: { children: ReactNode }) => (
    <AuthContext.Provider value={authValue}>
      <QueryClientProvider client={queryClient}>
        <ClientsProvider clients={fake.clients}>{children}</ClientsProvider>
      </QueryClientProvider>
    </AuthContext.Provider>
  );
  return { fake, queryClient, wrapper };
}

function callsOf(calls: FakeCall[], method: FakeCall['method'], path: string): FakeCall[] {
  return calls.filter((call) => call.method === method && call.path === path);
}

/** The options the mounted observer registered on the cached query. */
interface ObservedQueryOptions {
  readonly staleTime?: number | 'static';
  readonly refetchOnMount?: boolean | 'always';
  readonly refetchInterval?: unknown;
}

function observedOptions(queryClient: QueryClient, queryKey: readonly unknown[]): ObservedQueryOptions {
  const query = queryClient.getQueryCache().find({ queryKey });
  return (query?.options ?? {}) as unknown as ObservedQueryOptions;
}

describe('studio__model_registry__queries', () => {
  const {
    useModelProfiles,
    useAgentBindings,
    useCreateModelProfile,
    useUpdateModelProfile,
    useActivateModelProfile,
    useDeactivateModelProfile,
    useTestModelProfile,
    useCreateAgentBinding,
    useRebindAgent,
  } = modelRegistryQueries;

  it('useModelProfiles reads GET /modelProfile?limit=200 and keeps the query uncached on mount with no polling', async () => {
    const { fake, queryClient, wrapper } = hookHarness({
      GET: async (path) =>
        path === '/modelProfile'
          ? { data: [modelProfileFixture({ name: 'reasoning' }), modelProfileFixture({ name: 'fast' })] }
          : { data: [] },
    });
    const { result } = renderHook(() => useModelProfiles(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.map((profile) => profile.name)).toEqual(['reasoning', 'fast']);
    expect(fake.calls).toHaveLength(1);
    expect(fake.calls[0]).toMatchObject({
      method: 'GET',
      path: '/modelProfile',
      query: { limit: 200 },
    });
    const options = observedOptions(queryClient, adminQueryKeys.modelProfiles);
    expect(options.staleTime).toBe(0);
    expect(options.refetchOnMount).toBe('always');
    expect(options.refetchInterval).toBeUndefined();
  });

  it('useModelProfiles rejects a non-JSON 200 SPA fallback through the expectList guard', async () => {
    const { wrapper } = hookHarness({
      GET: async () => ({ data: '<!doctype html><html><body>SPA fallback</body></html>' }),
    });
    const { result } = renderHook(() => useModelProfiles(), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error?.message).toContain('unexpected response (not a JSON array)');
  });

  it('useAgentBindings reads GET /agentModelBinding?limit=200 and keeps the query uncached on mount', async () => {
    const { fake, queryClient, wrapper } = hookHarness({
      GET: async (path) =>
        path === '/agentModelBinding'
          ? { data: [agentModelBindingFixture({ agent: 'order-intake' })] }
          : { data: [] },
    });
    const { result } = renderHook(() => useAgentBindings(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.map((binding) => binding.agent)).toEqual(['order-intake']);
    expect(fake.calls[0]).toMatchObject({
      method: 'GET',
      path: '/agentModelBinding',
      query: { limit: 200 },
    });
    const options = observedOptions(queryClient, adminQueryKeys.agentBindings);
    expect(options.staleTime).toBe(0);
    expect(options.refetchOnMount).toBe('always');
    expect(options.refetchInterval).toBeUndefined();
  });

  it('useCreateModelProfile posts the body with the caller Idempotency-Key and invalidates modelProfiles on settle', async () => {
    const createBody: ModelProfileCreate = {
      name: 'slowpoke',
      provider: 'vllm',
      baseUrl: 'https://vllm.example.test/v1',
      modelId: 'llama-3',
      authType: 'apiKey',
      secretReference: 'galaxy-model-slowpoke',
      timeoutSeconds: 90,
      maxTokens: 2048,
    };
    const { fake, queryClient, wrapper } = hookHarness({
      POST: async () => ({ data: modelProfileFixture({ name: 'slowpoke' }) }),
    });
    queryClient.setQueryData(adminQueryKeys.modelProfiles, [modelProfileFixture({ name: 'reasoning' })]);
    const { result } = renderHook(() => useCreateModelProfile(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ body: createBody, idempotencyKey: 'key-create' });
    });
    const call = fake.calls[0];
    expect(call).toMatchObject({ method: 'POST', path: '/modelProfile' });
    expect(call.body).toEqual(createBody);
    expect(call.headers?.['Idempotency-Key']).toBe('key-create');
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(true);
  });

  it('useCreateModelProfile mints a fresh Idempotency-Key only when the caller omits it', async () => {
    const createBody: ModelProfileCreate = {
      name: 'fast',
      provider: 'anthropic',
      baseUrl: 'https://api.anthropic.com',
      modelId: 'claude-3-5-haiku-20241022',
      authType: 'apiKey',
      secretReference: 'galaxy-model-anthropic-fast',
      timeoutSeconds: 30,
      maxTokens: 2048,
    };
    const { fake, wrapper } = hookHarness({ POST: async () => ({ data: modelProfileFixture({ name: 'fast' }) }) });
    const { result } = renderHook(() => useCreateModelProfile(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ body: createBody });
    });
    expect(fake.calls[0].headers?.['Idempotency-Key']).toMatch(UUID_RE);
  });

  it('useUpdateModelProfile patches with application/merge-patch+json, the caller key and invalidates modelProfiles', async () => {
    const patch: ModelProfileUpdate = {
      modelId: 'claude-3-5-sonnet-20241022',
      secretReference: 'galaxy-model-sec-new',
    };
    const { fake, queryClient, wrapper } = hookHarness({
      PATCH: async () => ({ data: modelProfileFixture({ name: 'fast' }) }),
    });
    queryClient.setQueryData(adminQueryKeys.modelProfiles, [modelProfileFixture({ name: 'fast' })]);
    const { result } = renderHook(() => useUpdateModelProfile(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ id: 'p-fast', patch, idempotencyKey: 'key-patch' });
    });
    const call = callsOf(fake.calls, 'PATCH', '/modelProfile/{id}')[0];
    expect(call.pathParams).toEqual({ id: 'p-fast' });
    expect(call.body).toEqual(patch);
    expect(call.headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(call.headers?.['Idempotency-Key']).toBe('key-patch');
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(true);
  });

  it('useActivateModelProfile and useDeactivateModelProfile post the state command with the caller key and invalidate modelProfiles', async () => {
    const { fake, queryClient, wrapper } = hookHarness({
      POST: async () => ({ data: modelProfileFixture({ name: 'fast' }) }),
    });
    queryClient.setQueryData(adminQueryKeys.modelProfiles, [modelProfileFixture({ name: 'fast' })]);
    const activate = renderHook(() => useActivateModelProfile(), { wrapper });
    await act(async () => {
      await activate.result.current.mutateAsync({ id: 'p-fast', idempotencyKey: 'key-activate' });
    });
    const activateCall = callsOf(fake.calls, 'POST', '/modelProfile/{id}/activate')[0];
    expect(activateCall.pathParams).toEqual({ id: 'p-fast' });
    expect(activateCall.headers?.['Idempotency-Key']).toBe('key-activate');
    expect(activateCall.body).toBeUndefined();
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(true);

    queryClient.setQueryData(adminQueryKeys.modelProfiles, [modelProfileFixture({ name: 'fast' })]);
    const deactivate = renderHook(() => useDeactivateModelProfile(), { wrapper });
    await act(async () => {
      await deactivate.result.current.mutateAsync({ id: 'p-fast', idempotencyKey: 'key-deactivate' });
    });
    const deactivateCall = callsOf(fake.calls, 'POST', '/modelProfile/{id}/deactivate')[0];
    expect(deactivateCall.pathParams).toEqual({ id: 'p-fast' });
    expect(deactivateCall.headers?.['Idempotency-Key']).toBe('key-deactivate');
    expect(deactivateCall.body).toBeUndefined();
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(true);
  });

  it('useTestModelProfile posts the connectivity test with no Idempotency-Key, no body and no invalidation', async () => {
    const resultFixture: ModelProfileTestResult = profileTestResultFixture();
    const { fake, queryClient, wrapper } = hookHarness({
      POST: async (path) =>
        path === '/modelProfile/{id}/test' ? { data: resultFixture } : { data: {} },
    });
    queryClient.setQueryData(adminQueryKeys.modelProfiles, [modelProfileFixture({ name: 'fast' })]);
    const { result } = renderHook(() => useTestModelProfile(), { wrapper });
    let returned: ModelProfileTestResult | undefined;
    await act(async () => {
      returned = await result.current.mutateAsync({ id: 'p-fast' });
    });
    expect(returned?.status).toBe('healthy');
    const call = callsOf(fake.calls, 'POST', '/modelProfile/{id}/test')[0];
    expect(call.pathParams).toEqual({ id: 'p-fast' });
    expect(call.headers ?? {}).not.toHaveProperty('Idempotency-Key');
    expect(call.body).toBeUndefined();
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(false);
  });

  it('useCreateAgentBinding posts the binding with the caller key and invalidates agentBindings', async () => {
    const body: AgentModelBindingCreate = { agent: 'catalog-design', profileName: 'reasoning' };
    const { fake, queryClient, wrapper } = hookHarness({
      POST: async () => ({ data: agentModelBindingFixture({ agent: 'catalog-design' }) }),
    });
    queryClient.setQueryData(adminQueryKeys.agentBindings, [agentModelBindingFixture()]);
    const { result } = renderHook(() => useCreateAgentBinding(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ body, idempotencyKey: 'key-bind' });
    });
    const call = callsOf(fake.calls, 'POST', '/agentModelBinding')[0];
    expect(call.body).toEqual(body);
    expect(call.headers?.['Idempotency-Key']).toBe('key-bind');
    expect(queryClient.getQueryState(adminQueryKeys.agentBindings)?.isInvalidated).toBe(true);
  });

  it('useRebindAgent patches the binding with { profileName }, merge-patch Content-Type, the caller key and invalidates agentBindings', async () => {
    const patch: AgentModelBindingUpdate = { profileName: 'fast' };
    const { fake, queryClient, wrapper } = hookHarness({
      PATCH: async () => ({ data: agentModelBindingFixture({ profileName: 'fast' }) }),
    });
    queryClient.setQueryData(adminQueryKeys.agentBindings, [agentModelBindingFixture()]);
    const { result } = renderHook(() => useRebindAgent(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ id: 'binding-order-intake', patch, idempotencyKey: 'key-rebind' });
    });
    const call = callsOf(fake.calls, 'PATCH', '/agentModelBinding/{id}')[0];
    expect(call.pathParams).toEqual({ id: 'binding-order-intake' });
    expect(call.body).toEqual({ profileName: 'fast' });
    expect(call.headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(call.headers?.['Idempotency-Key']).toBe('key-rebind');
    expect(queryClient.getQueryState(adminQueryKeys.agentBindings)?.isInvalidated).toBe(true);
  });

  it('invalidates the affected list in onSettled even when the command is refused with 409', async () => {
    const createBody: ModelProfileCreate = {
      name: 'reasoning',
      provider: 'openai',
      baseUrl: 'https://api.openai.com/v1',
      modelId: 'gpt-4o',
      authType: 'apiKey',
      secretReference: 'galaxy-model-openai-primary',
      timeoutSeconds: 60,
      maxTokens: 4096,
    };
    const { queryClient, wrapper } = hookHarness({
      POST: async () =>
        tmfError(409, 'Conflict', "Model profile 'reasoning' already exists", 'corr-2'),
    });
    queryClient.setQueryData(adminQueryKeys.modelProfiles, [modelProfileFixture({ name: 'reasoning' })]);
    const { result } = renderHook(() => useCreateModelProfile(), { wrapper });
    await act(async () => {
      await expect(
        result.current.mutateAsync({ body: createBody, idempotencyKey: 'key-conflict' }),
      ).rejects.toThrow();
    });
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(true);
  });
});

/* -------------------------------------------------------------------------- */
/* Dialogs                                                                    */
/* -------------------------------------------------------------------------- */

function seedProfiles(): ModelProfile[] {
  return [
    modelProfileFixture({ name: 'reasoning' }),
    modelProfileFixture({ name: 'fast' }),
    modelProfileFixture({ name: 'slowpoke' }),
  ];
}

interface ProfileState {
  profiles: ModelProfile[];
}

function profileHandlers(state: ProfileState): FakeClientOptions {
  return {
    GET: async (path) => (path === '/modelProfile' ? { data: [...state.profiles] } : { data: [] }),
    POST: async (path, body) => {
      if (path === '/modelProfile') {
        const create = body as ModelProfileCreate;
        const created = modelProfileFixture({
          id: 'p-created',
          name: create.name,
          provider: create.provider,
          baseUrl: create.baseUrl,
          modelId: create.modelId,
          authType: create.authType,
          secretReference: create.secretReference,
          timeoutSeconds: create.timeoutSeconds,
          maxTokens: create.maxTokens,
          fallbackProfileName: create.fallbackProfileName ?? null,
          state: 'active',
        });
        state.profiles = [...state.profiles, created];
        return { data: created };
      }
      return { data: {} };
    },
    PATCH: async (path, body, pathParams) => {
      if (path === '/modelProfile/{id}') {
        const id = String(pathParams?.id ?? '');
        const existing = state.profiles.find((profile) => profile.id === id);
        if (!existing) return tmfError(404, 'NotFound', 'Model profile not found.', 'corr-404');
        const patch = body as ModelProfileUpdate;
        const updated: ModelProfile = {
          ...existing,
          ...patch,
          fallbackProfileName:
            patch.fallbackProfileName === undefined
              ? existing.fallbackProfileName
              : patch.fallbackProfileName,
        };
        state.profiles = state.profiles.map((profile) => (profile.id === id ? updated : profile));
        return { data: updated };
      }
      return { data: {} };
    },
  };
}

interface ProfileDialogHarnessProps {
  profile?: ModelProfile;
  profiles: ModelProfile[];
  onAccessRefused?: (error: ApiError) => void;
}

function ProfileDialogHarness({ profile, profiles, onAccessRefused }: ProfileDialogHarnessProps) {
  const [open, setOpen] = useState(true);
  return (
    <ModelProfileFormDialog
      open={open}
      onOpenChange={setOpen}
      profile={profile}
      profiles={profiles}
      onAccessRefused={onAccessRefused}
    />
  );
}

function renderProfileDialog(opts: {
  profile?: ModelProfile;
  profiles?: ModelProfile[];
  clients?: FakeClientOptions;
  onAccessRefused?: (error: ApiError) => void;
}) {
  const profiles = opts.profiles ?? seedProfiles();
  const clients = opts.clients ?? profileHandlers({ profiles });
  return renderStudioProviders(
    <ProfileDialogHarness
      profile={opts.profile}
      profiles={profiles}
      onAccessRefused={opts.onAccessRefused}
    />,
    { user: ADMIN_USER, clients, endpoint: null },
  );
}

interface BindingState {
  bindings: AgentModelBinding[];
}

function bindingHandlers(state: BindingState): FakeClientOptions {
  return {
    GET: async (path) => (path === '/agentModelBinding' ? { data: [...state.bindings] } : { data: [] }),
    POST: async (path, body) => {
      if (path === '/agentModelBinding') {
        const create = body as AgentModelBindingCreate;
        const created = agentModelBindingFixture({
          id: `binding-${create.agent}`,
          agent: create.agent,
          profileName: create.profileName,
        });
        state.bindings = [...state.bindings, created];
        return { data: created };
      }
      return { data: {} };
    },
    PATCH: async (path, body, pathParams) => {
      if (path === '/agentModelBinding/{id}') {
        const id = String(pathParams?.id ?? '');
        const existing = state.bindings.find((binding) => binding.id === id);
        if (!existing) return tmfError(404, 'NotFound', 'Agent model binding not found.', 'corr-404');
        const patch = body as AgentModelBindingUpdate;
        const updated: AgentModelBinding = {
          ...existing,
          profileName: patch.profileName ?? existing.profileName,
        };
        state.bindings = state.bindings.map((binding) => (binding.id === id ? updated : binding));
        return { data: updated };
      }
      return { data: {} };
    },
  };
}

interface BindingDialogHarnessProps {
  binding?: AgentModelBinding;
  profiles: ModelProfile[];
  onAccessRefused?: (error: ApiError) => void;
}

function BindingDialogHarness({ binding, profiles, onAccessRefused }: BindingDialogHarnessProps) {
  const [open, setOpen] = useState(true);
  return (
    <AgentBindingDialog
      open={open}
      onOpenChange={setOpen}
      binding={binding}
      profiles={profiles}
      onAccessRefused={onAccessRefused}
    />
  );
}

function renderBindingDialog(opts: {
  binding?: AgentModelBinding;
  profiles?: ModelProfile[];
  clients?: FakeClientOptions;
}) {
  const profiles = opts.profiles ?? seedProfiles();
  const clients = opts.clients ?? bindingHandlers({ bindings: [] });
  return renderStudioProviders(
    <BindingDialogHarness binding={opts.binding} profiles={profiles} />,
    { user: ADMIN_USER, clients, endpoint: null },
  );
}

function optionValues(select: HTMLElement): string[] {
  return Array.from(select.querySelectorAll('option')).map((option) => option.value);
}

function optionLabels(select: HTMLElement): string[] {
  return Array.from(select.querySelectorAll('option')).map((option) => option.textContent ?? '');
}

describe('studio__model_registry__dialogs', () => {
  it('create mode shows the name input and every profile field with its pinned test id', async () => {
    renderProfileDialog({});
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    expect(within(dialog).getByTestId('model-profile-form-name')).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-provider')).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-base-url')).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-model-id')).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-auth-type')).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-secret-reference')).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-timeout')).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-max-tokens')).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-fallback')).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-save')).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-cancel')).toBeInTheDocument();
    expect(within(dialog).queryByTestId('model-profile-form-name-readonly')).not.toBeInTheDocument();
  });

  it('edit mode shows the profile name read-only with no input control', async () => {
    const fast = modelProfileFixture({ name: 'fast' });
    renderProfileDialog({ profile: fast });
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    expect(within(dialog).getByTestId('model-profile-form-name-readonly')).toHaveTextContent('fast');
    expect(within(dialog).queryByTestId('model-profile-form-name')).not.toBeInTheDocument();
    expect(within(dialog).getByText('Profile name (immutable)')).toBeInTheDocument();
    expect(within(dialog).queryByRole('textbox', { name: /profile name/i })).not.toBeInTheDocument();
  });

  it('offers no credential or password field and renders the secret reference as a plain text input with help text', async () => {
    renderProfileDialog({});
    const dialog = await screen.findByTestId('model-profile-form-dialog');

    expect(dialog.querySelector('input[type="password"]')).toBeNull();
    const testIds = Array.from(dialog.querySelectorAll('[data-testid]')).map(
      (element) => element.getAttribute('data-testid') ?? '',
    );
    expect(testIds.some((id) => /credential|api-key|apikey|password/i.test(id))).toBe(false);
    expect(within(dialog).queryByLabelText(/credential/i)).not.toBeInTheDocument();

    const secretInput = within(dialog).getByTestId('model-profile-form-secret-reference');
    expect(secretInput.tagName).toBe('INPUT');
    expect(secretInput).toHaveAttribute('type', 'text');
    expect(secretInput).toHaveAttribute('autocomplete', 'off');
    expect(secretInput).toHaveAttribute('aria-describedby', 'model-profile-form-secret-help');
    expect(within(dialog).getByLabelText('Secret reference')).toBe(secretInput);
    expect(within(dialog).getByTestId('model-profile-form-secret-help')).toHaveTextContent(
      'A Secrets Manager ARN or name under the galaxy-model- prefix — never a credential value.',
    );

    const baseUrl = within(dialog).getByTestId('model-profile-form-base-url');
    expect(baseUrl).toHaveAttribute('type', 'text');
    expect(baseUrl).toHaveAttribute('inputmode', 'url');
    expect(baseUrl).toHaveAttribute('autocomplete', 'off');

    const authType = within(dialog).getByTestId('model-profile-form-auth-type');
    expect(optionValues(authType)).toEqual(['apiKey', 'oauth2ClientCredentials']);

    const timeout = within(dialog).getByTestId('model-profile-form-timeout');
    expect(timeout).toHaveAttribute('type', 'text');
    expect(timeout).toHaveAttribute('inputmode', 'numeric');
    const maxTokens = within(dialog).getByTestId('model-profile-form-max-tokens');
    expect(maxTokens).toHaveAttribute('type', 'text');
    expect(maxTokens).toHaveAttribute('inputmode', 'numeric');
  });

  it('fallback select lists existing profiles plus No fallback and excludes the profile being edited', async () => {
    const create = renderProfileDialog({});
    const createDialog = await screen.findByTestId('model-profile-form-dialog');
    const createFallback = within(createDialog).getByTestId('model-profile-form-fallback');
    expect(optionValues(createFallback)).toEqual(['', 'reasoning', 'fast', 'slowpoke']);
    expect(optionLabels(createFallback)[0]).toBe('No fallback');
    expect(optionLabels(createFallback).slice(1)).toEqual(['reasoning', 'fast', 'slowpoke']);
    create.unmount();

    const fast = modelProfileFixture({ name: 'fast' });
    renderProfileDialog({ profile: fast });
    const editDialog = await screen.findByTestId('model-profile-form-dialog');
    const editFallback = within(editDialog).getByTestId('model-profile-form-fallback');
    expect(optionValues(editFallback)).toEqual(['', 'reasoning', 'slowpoke']);
    expect(optionValues(editFallback)).not.toContain('fast');
  });

  it('creates a profile with POST /modelProfile, the submission key and the selected fallback', async () => {
    const user = userEvent.setup();
    const state: ProfileState = { profiles: seedProfiles().filter((profile) => profile.name !== 'slowpoke') };
    const rendered = renderProfileDialog({ clients: profileHandlers(state) });
    const dialog = await screen.findByTestId('model-profile-form-dialog');

    await user.type(within(dialog).getByTestId('model-profile-form-name'), 'slowpoke');
    await user.type(within(dialog).getByTestId('model-profile-form-provider'), 'vllm');
    await user.type(within(dialog).getByTestId('model-profile-form-base-url'), 'https://vllm.example.test/v1');
    await user.type(within(dialog).getByTestId('model-profile-form-model-id'), 'llama-3');
    await user.type(within(dialog).getByTestId('model-profile-form-secret-reference'), 'galaxy-model-slowpoke');
    await user.type(within(dialog).getByTestId('model-profile-form-timeout'), '90');
    await user.type(within(dialog).getByTestId('model-profile-form-max-tokens'), '2048');
    await user.selectOptions(within(dialog).getByTestId('model-profile-form-fallback'), 'fast');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(1));
    const post = callsOf(rendered.calls, 'POST', '/modelProfile')[0];
    expect(post.body).toEqual({
      name: 'slowpoke',
      provider: 'vllm',
      baseUrl: 'https://vllm.example.test/v1',
      modelId: 'llama-3',
      authType: 'apiKey',
      secretReference: 'galaxy-model-slowpoke',
      timeoutSeconds: 90,
      maxTokens: 2048,
      fallbackProfileName: 'fast',
    });
    expect(post.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(post.body).not.toHaveProperty('state');
    expect(callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}')).toHaveLength(0);

    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());
    expect(state.profiles.map((profile) => profile.name)).toContain('slowpoke');
  });

  it('creates a profile with no fallback by omitting fallbackProfileName from the body', async () => {
    const user = userEvent.setup();
    const state: ProfileState = { profiles: seedProfiles().filter((profile) => profile.name !== 'slowpoke') };
    const rendered = renderProfileDialog({ clients: profileHandlers(state) });
    const dialog = await screen.findByTestId('model-profile-form-dialog');

    await user.type(within(dialog).getByTestId('model-profile-form-name'), 'slowpoke');
    await user.type(within(dialog).getByTestId('model-profile-form-provider'), 'vllm');
    await user.type(within(dialog).getByTestId('model-profile-form-base-url'), 'https://vllm.example.test/v1');
    await user.type(within(dialog).getByTestId('model-profile-form-model-id'), 'llama-3');
    await user.type(within(dialog).getByTestId('model-profile-form-secret-reference'), 'galaxy-model-slowpoke');
    await user.type(within(dialog).getByTestId('model-profile-form-timeout'), '90');
    await user.type(within(dialog).getByTestId('model-profile-form-max-tokens'), '2048');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(1));
    const post = callsOf(rendered.calls, 'POST', '/modelProfile')[0];
    expect(post.body).not.toHaveProperty('fallbackProfileName');
  });

  it('edit sends a minimal merge-patch diff and never sends name or state', async () => {
    const user = userEvent.setup();
    const fast = modelProfileFixture({ name: 'fast' });
    const state: ProfileState = { profiles: seedProfiles() };
    const rendered = renderProfileDialog({ profile: fast, clients: profileHandlers(state) });
    const dialog = await screen.findByTestId('model-profile-form-dialog');

    const modelIdInput = within(dialog).getByTestId('model-profile-form-model-id');
    expect(modelIdInput).toHaveValue('claude-3-5-haiku-20241022');
    await user.clear(modelIdInput);
    await user.type(modelIdInput, 'claude-3-5-sonnet-20241022');
    const secretInput = within(dialog).getByTestId('model-profile-form-secret-reference');
    expect(secretInput).toHaveValue('galaxy-model-anthropic-fast');
    await user.clear(secretInput);
    await user.type(secretInput, 'galaxy-model-sec-new');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}')).toHaveLength(1));
    const patch = callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}')[0];
    expect(patch.pathParams).toEqual({ id: '9c1f4a2e-0000-4000-8000-000000000002' });
    expect(patch.body).toEqual({
      modelId: 'claude-3-5-sonnet-20241022',
      secretReference: 'galaxy-model-sec-new',
    });
    expect(patch.body).not.toHaveProperty('name');
    expect(patch.body).not.toHaveProperty('state');
    expect(patch.headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(patch.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());
  });

  it('edit sends fallbackProfileName null when the fallback is cleared', async () => {
    const user = userEvent.setup();
    const reasoning = modelProfileFixture({ name: 'reasoning' });
    const state: ProfileState = { profiles: seedProfiles() };
    const rendered = renderProfileDialog({ profile: reasoning, clients: profileHandlers(state) });
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    const fallback = within(dialog).getByTestId('model-profile-form-fallback');
    expect(fallback).toHaveValue('fast');
    await user.selectOptions(fallback, '');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}')).toHaveLength(1));
    const patch = callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}')[0];
    expect(patch.body).toEqual({ fallbackProfileName: null });
  });

  it('an unchanged edit closes the dialog with no request', async () => {
    const user = userEvent.setup();
    const fast = modelProfileFixture({ name: 'fast' });
    const state: ProfileState = { profiles: seedProfiles() };
    const rendered = renderProfileDialog({ profile: fast, clients: profileHandlers(state) });
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());
    expect(rendered.calls).toHaveLength(0);
  });

  it('a 400 profile refusal renders the server reason, message and correlation id verbatim and keeps the form values', async () => {
    const user = userEvent.setup();
    const state: ProfileState = { profiles: seedProfiles() };
    const base = profileHandlers(state);
    const server = {
      reason: 'InvalidInput',
      message: 'baseUrl is required',
      correlationId: 'corr-3',
    };
    const clients: FakeClientOptions = {
      ...base,
      POST: async () => tmfError(400, server.reason, server.message, server.correlationId),
    };
    const rendered = renderProfileDialog({ clients });
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await user.type(within(dialog).getByTestId('model-profile-form-name'), 'slowpoke');
    await user.type(within(dialog).getByTestId('model-profile-form-provider'), 'vllm');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    const banner = await within(dialog).findByTestId('model-profile-form-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('model-profile-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('model-profile-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('model-profile-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(dialog).getByTestId('model-profile-form-name')).toHaveValue('slowpoke');
    expect(within(dialog).getByTestId('model-profile-form-provider')).toHaveValue('vllm');
    expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(1);
  });

  it('a 503 profile save renders an error state with its correlation id and Retry re-sends the same body with the same key', async () => {
    const user = userEvent.setup();
    const state: ProfileState = { profiles: seedProfiles().filter((profile) => profile.name !== 'slowpoke') };
    const base = profileHandlers(state);
    const correlationId = 'corr-9';
    let attempts = 0;
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path, body) => {
        attempts += 1;
        if (path === '/modelProfile' && attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'The registry is temporarily unavailable.', correlationId);
        }
        return base.POST ? base.POST(path, body) : { data: {} };
      },
    };
    const rendered = renderProfileDialog({ clients });
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await user.type(within(dialog).getByTestId('model-profile-form-name'), 'slowpoke');
    await user.type(within(dialog).getByTestId('model-profile-form-provider'), 'vllm');
    await user.type(within(dialog).getByTestId('model-profile-form-base-url'), 'https://vllm.example.test/v1');
    await user.type(within(dialog).getByTestId('model-profile-form-model-id'), 'llama-3');
    await user.type(within(dialog).getByTestId('model-profile-form-secret-reference'), 'galaxy-model-slowpoke');
    await user.type(within(dialog).getByTestId('model-profile-form-timeout'), '90');
    await user.type(within(dialog).getByTestId('model-profile-form-max-tokens'), '2048');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    const errorState = await within(dialog).findByTestId('model-profile-form-error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(correlationId);
    expect(within(dialog).getByTestId('model-profile-form-name')).toHaveValue('slowpoke');
    expect(within(dialog).getByTestId('model-profile-form-provider')).toHaveValue('vllm');

    await user.click(within(errorState).getByTestId('error-retry'));
    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(2));
    const posts = callsOf(rendered.calls, 'POST', '/modelProfile');
    expect(posts[0].headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(posts[1].headers?.['Idempotency-Key']).toBe(posts[0].headers?.['Idempotency-Key']);
    expect(posts[1].body).toEqual(posts[0].body);
    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());
  });

  it('a 409 duplicate profile refusal renders the server message verbatim and leaves the dialog open', async () => {
    const user = userEvent.setup();
    const state: ProfileState = { profiles: seedProfiles() };
    const base = profileHandlers(state);
    const server = {
      reason: 'Conflict',
      message: "Model profile 'reasoning' already exists",
      correlationId: 'corr-2',
    };
    const clients: FakeClientOptions = {
      ...base,
      POST: async () => tmfError(409, server.reason, server.message, server.correlationId),
    };
    renderProfileDialog({ clients });
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await user.type(within(dialog).getByTestId('model-profile-form-name'), 'reasoning');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    const banner = await within(dialog).findByTestId('model-profile-form-error');
    expect(within(banner).getByTestId('model-profile-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('model-profile-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('model-profile-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.getByTestId('model-profile-form-dialog')).toBeInTheDocument();
  });

  it('rebind shows the agent read-only, lists only active profiles and sends one PATCH { profileName } with a key', async () => {
    const user = userEvent.setup();
    const binding = agentModelBindingFixture({ id: 'binding-order-intake', agent: 'order-intake', profileName: 'reasoning' });
    const state: BindingState = { bindings: [binding] };
    const rendered = renderBindingDialog({ binding, clients: bindingHandlers(state) });
    const dialog = await screen.findByTestId('agent-binding-form-dialog');

    expect(within(dialog).getByTestId('agent-binding-form-agent-readonly')).toHaveTextContent('order-intake');
    expect(within(dialog).queryByTestId('agent-binding-form-agent')).not.toBeInTheDocument();
    expect(within(dialog).getByText('Agent (immutable)')).toBeInTheDocument();

    const select = within(dialog).getByTestId('agent-binding-form-profile');
    expect(optionValues(select)).toEqual(['', 'reasoning', 'fast']);
    expect(optionLabels(select)).toEqual(['Select an active profile', 'reasoning', 'fast']);
    expect(optionValues(select)).not.toContain('slowpoke');
    expect(select).toHaveValue('reasoning');

    await user.selectOptions(select, 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(1));
    const patch = callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')[0];
    expect(patch.pathParams).toEqual({ id: 'binding-order-intake' });
    expect(patch.body).toEqual({ profileName: 'fast' });
    expect(patch.headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(patch.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(callsOf(rendered.calls, 'POST', '/agentModelBinding')).toHaveLength(0);
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());
    expect(state.bindings[0].profileName).toBe('fast');
  });

  it('bind shows an agent input and sends one POST /agentModelBinding with the trimmed agent and profileName', async () => {
    const user = userEvent.setup();
    const state: BindingState = { bindings: [] };
    const rendered = renderBindingDialog({ clients: bindingHandlers(state) });
    const dialog = await screen.findByTestId('agent-binding-form-dialog');

    expect(within(dialog).queryByTestId('agent-binding-form-agent-readonly')).not.toBeInTheDocument();
    const agentInput = within(dialog).getByTestId('agent-binding-form-agent');
    const select = within(dialog).getByTestId('agent-binding-form-profile');
    expect(optionValues(select)).toEqual(['', 'reasoning', 'fast']);

    await user.type(agentInput, ' catalog-design ');
    await user.selectOptions(select, 'reasoning');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/agentModelBinding')).toHaveLength(1));
    const post = callsOf(rendered.calls, 'POST', '/agentModelBinding')[0];
    expect(post.body).toEqual({ agent: 'catalog-design', profileName: 'reasoning' });
    expect(post.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(0);
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());
    expect(state.bindings.map((item) => item.agent)).toContain('catalog-design');
  });

  it('shows the no-active hint and disables save with no request when no active profile exists', async () => {
    const user = userEvent.setup();
    const profiles = [modelProfileFixture({ name: 'slowpoke' })];
    const state: BindingState = { bindings: [] };
    const rendered = renderBindingDialog({ profiles, clients: bindingHandlers(state) });
    const dialog = await screen.findByTestId('agent-binding-form-dialog');

    expect(within(dialog).getByTestId('agent-binding-form-no-active')).toHaveTextContent(
      'No active profiles — activate a profile first.',
    );
    const select = within(dialog).getByTestId('agent-binding-form-profile');
    expect(optionValues(select)).toEqual(['']);
    expect(optionLabels(select)).toEqual(['Select an active profile']);
    const save = within(dialog).getByTestId('agent-binding-form-save');
    expect(save).toBeDisabled();
    await user.click(save);
    expect(rendered.calls).toHaveLength(0);
  });

  it('closing the rebind form without saving sends no binding change', async () => {
    const user = userEvent.setup();
    const binding = agentModelBindingFixture({ id: 'binding-order-intake', agent: 'order-intake', profileName: 'reasoning' });
    const state: BindingState = { bindings: [binding] };
    const rendered = renderBindingDialog({ binding, clients: bindingHandlers(state) });
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-cancel'));

    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());
    expect(rendered.calls).toHaveLength(0);
    expect(state.bindings[0].profileName).toBe('reasoning');
  });

  it('a missing-profile 400 on rebind renders the server refusal verbatim and keeps the dialog open', async () => {
    const user = userEvent.setup();
    const binding = agentModelBindingFixture({ id: 'binding-order-intake', agent: 'order-intake', profileName: 'reasoning' });
    const state: BindingState = { bindings: [binding] };
    const base = bindingHandlers(state);
    const server = {
      reason: 'InvalidInput',
      message: "profile 'fast' was not found",
      correlationId: 'corr-6',
    };
    const clients: FakeClientOptions = {
      ...base,
      PATCH: async () => tmfError(400, server.reason, server.message, server.correlationId),
    };
    const rendered = renderBindingDialog({ binding, clients });
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    const banner = await within(dialog).findByTestId('agent-binding-form-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('agent-binding-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('agent-binding-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('agent-binding-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.getByTestId('agent-binding-form-dialog')).toBeInTheDocument();
    expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(1);
  });

  it('a 503 rebind shows an error state with its correlation id and Retry re-sends the same body with the same key', async () => {
    const user = userEvent.setup();
    const binding = agentModelBindingFixture({ id: 'binding-order-intake', agent: 'order-intake', profileName: 'reasoning' });
    const state: BindingState = { bindings: [binding] };
    const base = bindingHandlers(state);
    const correlationId = 'corr-9';
    let attempts = 0;
    const clients: FakeClientOptions = {
      ...base,
      PATCH: async (path, body, pathParams) => {
        attempts += 1;
        if (path === '/agentModelBinding/{id}' && attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'The registry is temporarily unavailable.', correlationId);
        }
        return base.PATCH ? base.PATCH(path, body, pathParams) : { data: {} };
      },
    };
    const rendered = renderBindingDialog({ binding, clients });
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    const errorState = await within(dialog).findByTestId('agent-binding-form-error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(correlationId);
    await user.click(within(errorState).getByTestId('error-retry'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(2));
    const patches = callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}');
    expect(patches[0].headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(patches[1].headers?.['Idempotency-Key']).toBe(patches[0].headers?.['Idempotency-Key']);
    expect(patches[1].body).toEqual(patches[0].body);
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());
  });
});
