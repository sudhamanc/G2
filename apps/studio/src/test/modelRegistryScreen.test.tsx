/**
 * Task 2.3 — Model registry screen (`/admin/model-registry`): role gate, the two
 * list sections with per-list state and error isolation, profile and binding
 * dialogs wired to the screen, confirmed activate/deactivate with keyboard
 * operation, the connectivity test result region, server refusal/error
 * rendering and axe on every state (design › UI › Model registry screen, ›
 * Shared admin screen state machine, › Command idempotency lifecycle, › Forms
 * and validation, › Rendering conventions, › Test design hooks; studio spec
 * "Model registry screen lists profiles and agent bindings without credentials",
 * "Model registry screen creates and edits model profiles", "Model registry
 * screen activates and deactivates profiles with confirmation", "Model registry
 * screen tests a profile's connectivity", "Model registry screen binds and
 * rebinds agents to profiles", "Admin screens are usable only by platform
 * admins", "Admin screens show loading, empty and retryable failure states",
 * "Admin commands carry an idempotency key and apply once"; threat-model S1,
 * T4, T5, T6, R3, E1, E3, E5, I1, I3, I7, I8, V-1, V-4, V-6, V-11).
 *
 * Server strings (reason, message, correlation id) are asserted from the
 * rendered output against the values the fake server returned (VS-5), never
 * frozen scenario literals in the component.
 */
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import axe from 'axe-core';
import { describe, expect, it } from 'vitest';
import type { components as ModelRegistryComponents } from '@galaxy/api-clients/generated/model-registry';
import { ModelRegistryScreen } from '@/features/model-registry/ModelRegistryScreen';
import {
  agentModelBindingFixture,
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
type AgentModelBinding = ModelRegistryComponents['schemas']['AgentModelBinding'];
type AgentModelBindingCreate = ModelRegistryComponents['schemas']['AgentModelBindingCreate'];
type AgentModelBindingUpdate = ModelRegistryComponents['schemas']['AgentModelBindingUpdate'];

type FakeResult = { data?: unknown; error?: unknown };

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const SCREEN_DESCRIPTION =
  'Manage bring-your-own-model profiles and the agent-to-profile bindings that resolve them at runtime. Secret references only — no credential value is shown or accepted.';

const ADMIN_USER: StudioUser = { sub: 'admin-1', groups: ['admin'], email: 'admin@galaxy.test' };
const CATALOG_MANAGER: StudioUser = {
  sub: 'cat-1',
  groups: ['catalogManager'],
  email: 'catalog@galaxy.test',
};

/* -------------------------------------------------------------------------- */
/* Fixtures and fake handlers                                                 */
/* -------------------------------------------------------------------------- */

const REASONING_ID = 'p-reasoning';
const FAST_ID = 'p-fast';
const SLOWPOKE_ID = 'p-slowpoke';
const ORDER_INTAKE_BINDING_ID = 'binding-order-intake';

function reasoningProfile(): ModelProfile {
  return modelProfileFixture({ id: REASONING_ID, name: 'reasoning' });
}

function fastProfile(): ModelProfile {
  return modelProfileFixture({ id: FAST_ID, name: 'fast' });
}

function slowpokeProfile(): ModelProfile {
  return modelProfileFixture({ id: SLOWPOKE_ID, name: 'slowpoke' });
}

function baseProfiles(): ModelProfile[] {
  return [reasoningProfile(), fastProfile(), slowpokeProfile()];
}

function activeProfiles(): ModelProfile[] {
  return [reasoningProfile(), fastProfile()];
}

function orderIntakeBinding(): AgentModelBinding {
  return agentModelBindingFixture({
    id: ORDER_INTAKE_BINDING_ID,
    agent: 'order-intake',
    profileName: 'reasoning',
  });
}

interface RegistryState {
  profiles: ModelProfile[];
  bindings: AgentModelBinding[];
}

/** Fake model-registry handlers: GET/POST/PATCH dispatch by path and persist
 *  to the shared state so a created/edited/activated profile or binding appears
 *  on re-open. */
function createHandlers(state: RegistryState): FakeClientOptions {
  return {
    GET: async (path) => {
      if (path === '/modelProfile') return { data: [...state.profiles] };
      if (path === '/agentModelBinding') return { data: [...state.bindings] };
      return { data: [] };
    },
    POST: async (path, body, _headers, pathParams) => {
      if (path === '/modelProfile') {
        const create = body as ModelProfileCreate;
        const created = modelProfileFixture({
          id: `p-${create.name}`,
          name: create.name,
          provider: create.provider,
          baseUrl: create.baseUrl,
          modelId: create.modelId,
          authType: create.authType,
          secretReference: create.secretReference,
          timeoutSeconds: create.timeoutSeconds ?? 30,
          maxTokens: create.maxTokens ?? 1024,
          fallbackProfileName: create.fallbackProfileName ?? null,
          state: 'active',
        });
        state.profiles = [...state.profiles, created];
        return { data: created };
      }
      if (path === '/modelProfile/{id}/activate' || path === '/modelProfile/{id}/deactivate') {
        const id = String(pathParams?.id ?? '');
        const existing = state.profiles.find((profile) => profile.id === id);
        if (!existing) return tmfError(404, 'NotFound', 'Model profile not found.', 'corr-404');
        const nextState = path.endsWith('/activate') ? 'active' : 'inactive';
        const updated: ModelProfile = { ...existing, state: nextState };
        state.profiles = state.profiles.map((profile) => (profile.id === id ? updated : profile));
        return { data: updated };
      }
      if (path === '/modelProfile/{id}/test') {
        const id = String(pathParams?.id ?? '');
        return { data: profileTestResultFixture({ profileId: id }) };
      }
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
      if (path === '/modelProfile/{id}') {
        const id = String(pathParams?.id ?? '');
        const existing = state.profiles.find((profile) => profile.id === id);
        if (!existing) return tmfError(404, 'NotFound', 'Model profile not found.', 'corr-404');
        const patch = body as ModelProfileUpdate;
        const updated: ModelProfile = { ...existing, ...patch };
        state.profiles = state.profiles.map((profile) => (profile.id === id ? updated : profile));
        return { data: updated };
      }
      if (path === '/agentModelBinding/{id}') {
        const id = String(pathParams?.id ?? '');
        const existing = state.bindings.find((binding) => binding.id === id);
        if (!existing) return tmfError(404, 'NotFound', 'Agent model binding not found.', 'corr-404');
        const patch = body as AgentModelBindingUpdate;
        const updated: AgentModelBinding = { ...existing, ...patch };
        state.bindings = state.bindings.map((binding) => (binding.id === id ? updated : binding));
        return { data: updated };
      }
      return { data: {} };
    },
  };
}

function renderRegistry(opts: { user?: StudioUser; clients?: FakeClientOptions } = {}) {
  return renderStudioProviders(<ModelRegistryScreen />, {
    user: opts.user ?? ADMIN_USER,
    clients: opts.clients ?? createHandlers({ profiles: baseProfiles(), bindings: [orderIntakeBinding()] }),
    endpoint: null,
  });
}

function callsOf(calls: FakeCall[], method: FakeCall['method'], path: string): FakeCall[] {
  return calls.filter((call) => call.method === method && call.path === path);
}

function callAt(calls: FakeCall[], method: FakeCall['method'], path: string, index = 0): FakeCall {
  const call = callsOf(calls, method, path)[index];
  if (!call) throw new Error(`No ${method} ${path} call recorded at index ${index}`);
  return call;
}

function optionLabels(select: HTMLElement): string[] {
  return Array.from(select.querySelectorAll('option')).map((option) => option.textContent ?? '');
}

function optionValues(select: HTMLElement): string[] {
  return Array.from(select.querySelectorAll('option')).map((option) => option.value);
}

async function expectNoViolations(container: HTMLElement = document.body) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((violation) => `${violation.id}: ${violation.description}`)).toEqual([]);
}

/* -------------------------------------------------------------------------- */
/* Screen states                                                              */
/* -------------------------------------------------------------------------- */

describe('studio__model_registry__screen_states', () => {
  it('shows the loading state in each section while its read is pending and no row', async () => {
    let resolveProfiles: ((result: FakeResult) => void) | undefined;
    const clients: FakeClientOptions = {
      GET: (path) => {
        if (path === '/modelProfile') {
          return new Promise<FakeResult>((resolve) => {
            resolveProfiles = resolve;
          });
        }
        if (path === '/agentModelBinding') {
          return new Promise<FakeResult>(() => {});
        }
        return Promise.resolve({ data: [] });
      },
    };
    const rendered = renderRegistry({ clients });
    expect(screen.getByTestId('model-registry-screen')).toBeInTheDocument();
    const profilesSection = screen.getByTestId('model-registry-profiles');
    const bindingsSection = screen.getByTestId('model-registry-bindings');
    expect(within(profilesSection).getByTestId('table-loading')).toBeInTheDocument();
    expect(within(bindingsSection).getByTestId('table-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('model-profile-row-p-reasoning')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-registry-profiles-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-registry-bindings-empty')).not.toBeInTheDocument();
    await expectNoViolations();

    resolveProfiles?.({ data: baseProfiles() });
    await screen.findByTestId('model-profile-row-p-reasoning');
    expect(within(profilesSection).queryByTestId('table-loading')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('shows the profile and binding empty states with their next actions', async () => {
    renderRegistry({ clients: createHandlers({ profiles: [], bindings: [] }) });
    const profilesEmpty = await screen.findByTestId('model-registry-profiles-empty');
    expect(within(profilesEmpty).getByText('No model profiles yet')).toBeInTheDocument();
    expect(
      within(profilesEmpty).getByText(
        'Create a profile to name the runtime configuration of a language model.',
      ),
    ).toBeInTheDocument();
    expect(within(profilesEmpty).getByTestId('model-registry-new-profile')).toBeInTheDocument();

    const bindingsEmpty = await screen.findByTestId('model-registry-bindings-empty');
    expect(within(bindingsEmpty).getByText('No agent bindings yet')).toBeInTheDocument();
    expect(within(bindingsEmpty).getByText('Bind an agent to an active profile.')).toBeInTheDocument();
    expect(within(bindingsEmpty).getByTestId('model-registry-bind-agent')).toBeInTheDocument();

    expect(screen.queryByTestId('model-profile-row-p-reasoning')).not.toBeInTheDocument();
    expect(screen.queryByTestId('agent-binding-row-binding-order-intake')).not.toBeInTheDocument();
    await expectNoViolations();
  });

  it('refuses a non-admin caller naming admin and issues zero requests', async () => {
    const rendered = renderRegistry({ user: CATALOG_MANAGER });
    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-message')).toHaveTextContent(
      'This screen requires one of these roles: admin.',
    );
    expect(screen.queryByTestId('model-registry-screen')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-profile-row-p-reasoning')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);
    await expectNoViolations();
  });

  it('renders access refused with the server reason and correlation id on a 403 profile read and clears the admin cache', async () => {
    const server = {
      reason: 'Forbidden',
      message: 'The policy denies the model-profile read.',
      correlationId: 'corr-profile-read-403',
    };
    const base = createHandlers({ profiles: baseProfiles(), bindings: [orderIntakeBinding()] });
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) =>
        path === '/modelProfile'
          ? tmfError(403, server.reason, server.message, server.correlationId)
          : base.GET!(path),
    };
    const rendered = renderRegistry({ clients });
    const refused = await screen.findByTestId('model-registry-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('model-profile-row-p-reasoning')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-registry-profiles-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('agent-binding-row-binding-order-intake')).not.toBeInTheDocument();
    expect(screen.queryByTestId('table-empty')).not.toBeInTheDocument();
    await waitFor(() => {
      const adminQueries = rendered.queryClient
        .getQueryCache()
        .getAll()
        .filter((query) => query.queryKey[0] === 'admin');
      expect(adminQueries).toHaveLength(0);
    });
    await expectNoViolations();
  });

  it('renders the screen-level access refused when the bindings read is refused with 403', async () => {
    const server = {
      reason: 'Forbidden',
      message: 'The policy denies the binding read.',
      correlationId: 'corr-binding-read-403',
    };
    const base = createHandlers({ profiles: baseProfiles(), bindings: [orderIntakeBinding()] });
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) =>
        path === '/agentModelBinding'
          ? tmfError(403, server.reason, server.message, server.correlationId)
          : base.GET!(path),
    };
    const rendered = renderRegistry({ clients });
    const refused = await screen.findByTestId('model-registry-access-refused');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('model-profile-row-p-reasoning')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-registry-bindings-empty')).not.toBeInTheDocument();
    await waitFor(() => {
      const adminQueries = rendered.queryClient
        .getQueryCache()
        .getAll()
        .filter((query) => query.queryKey[0] === 'admin');
      expect(adminQueries).toHaveLength(0);
    });
    await expectNoViolations();
  });

  it('renders a retryable error and never the HTML fallback or an empty state on a non-JSON 200', async () => {
    const user = userEvent.setup();
    let profileGets = 0;
    const clients: FakeClientOptions = {
      GET: async (path) => {
        if (path === '/modelProfile') {
          profileGets += 1;
          if (profileGets === 1) {
            return { data: '<!doctype html><html><body>SPA fallback</body></html>' };
          }
          return { data: baseProfiles() };
        }
        if (path === '/agentModelBinding') return { data: [orderIntakeBinding()] };
        return { data: [] };
      },
    };
    renderRegistry({ clients });
    const profilesSection = screen.getByTestId('model-registry-profiles');
    const errorState = await within(profilesSection).findByTestId('error-state');
    expect(within(errorState).getByText(/unexpected response \(not a JSON array\)/)).toBeInTheDocument();
    expect(within(errorState).getByText(/API path is not forwarded/)).toBeInTheDocument();
    expect(within(errorState).getByText(/dev proxy/)).toBeInTheDocument();
    expect(within(errorState).queryByTestId('error-correlation-id')).not.toBeInTheDocument();
    expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
    expect(within(profilesSection).queryByTestId('model-registry-profiles-empty')).not.toBeInTheDocument();
    expect(within(profilesSection).queryByTestId('table-empty')).not.toBeInTheDocument();
    expect(screen.queryByText(/<!doctype html/i)).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-profile-row-p-reasoning')).not.toBeInTheDocument();
    await expectNoViolations();

    await user.click(within(errorState).getByTestId('error-retry'));
    await screen.findByTestId('model-profile-row-p-reasoning');
    expect(within(profilesSection).queryByTestId('error-state')).not.toBeInTheDocument();
    expect(profileGets).toBe(2);
    await expectNoViolations();
  });

  it('keeps bindings rows and retries only the failed profile read on a 503', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: baseProfiles(), bindings: [orderIntakeBinding()] };
    const base = createHandlers(state);
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The profile list is temporarily unavailable.',
      correlationId: 'corr-profile-read-503',
    };
    let profileGets = 0;
    let bindingGets = 0;
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) => {
        if (path === '/modelProfile') {
          profileGets += 1;
          if (profileGets === 1) return tmfError(503, server.reason, server.message, server.correlationId);
          return { data: [...state.profiles] };
        }
        if (path === '/agentModelBinding') {
          bindingGets += 1;
          return { data: [...state.bindings] };
        }
        return { data: [] };
      },
    };
    renderRegistry({ clients });
    const profilesSection = screen.getByTestId('model-registry-profiles');
    const errorState = await within(profilesSection).findByTestId('error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(errorState).getByText(server.message)).toBeInTheDocument();
    expect(within(profilesSection).queryByTestId('model-registry-profiles-empty')).not.toBeInTheDocument();

    const bindingsSection = screen.getByTestId('model-registry-bindings');
    expect(
      within(bindingsSection).getByTestId('agent-binding-row-binding-order-intake'),
    ).toBeInTheDocument();
    const profileGetsBeforeRetry = profileGets;
    const bindingGetsBeforeRetry = bindingGets;

    await user.click(within(errorState).getByTestId('error-retry'));
    await screen.findByTestId('model-profile-row-p-reasoning');
    expect(profileGets).toBe(profileGetsBeforeRetry + 1);
    expect(bindingGets).toBe(bindingGetsBeforeRetry);
    expect(within(profilesSection).queryByTestId('error-state')).not.toBeInTheDocument();
    await expectNoViolations();
  });

  it('keeps profile rows and retries only the failed binding read on a 503', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: baseProfiles(), bindings: [orderIntakeBinding()] };
    const base = createHandlers(state);
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The binding list is temporarily unavailable.',
      correlationId: 'corr-binding-read-503',
    };
    let bindingGets = 0;
    let profileGets = 0;
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) => {
        if (path === '/agentModelBinding') {
          bindingGets += 1;
          if (bindingGets === 1) return tmfError(503, server.reason, server.message, server.correlationId);
          return { data: [...state.bindings] };
        }
        if (path === '/modelProfile') {
          profileGets += 1;
          return { data: [...state.profiles] };
        }
        return { data: [] };
      },
    };
    renderRegistry({ clients });
    const bindingsSection = screen.getByTestId('model-registry-bindings');
    const errorState = await within(bindingsSection).findByTestId('error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(errorState).getByText(server.message)).toBeInTheDocument();
    expect(within(bindingsSection).queryByTestId('model-registry-bindings-empty')).not.toBeInTheDocument();

    const profilesSection = screen.getByTestId('model-registry-profiles');
    await within(profilesSection).findByTestId('model-profile-row-p-reasoning');
    const profileGetsBeforeRetry = profileGets;

    await user.click(within(errorState).getByTestId('error-retry'));
    await within(bindingsSection).findByTestId('agent-binding-row-binding-order-intake');
    expect(bindingGets).toBe(2);
    expect(profileGets).toBe(profileGetsBeforeRetry);
    await expectNoViolations();
  });
});

/* -------------------------------------------------------------------------- */
/* Profile and binding lists, profile create/edit                             */
/* -------------------------------------------------------------------------- */

describe('studio__model_registry__profiles_and_bindings', () => {
  it('lists every profile field and binding with the secret reference as text and no credential control', async () => {
    const rendered = renderRegistry({
      clients: createHandlers({ profiles: baseProfiles(), bindings: [orderIntakeBinding()] }),
    });
    await screen.findByTestId('model-profile-row-p-reasoning');

    expect(screen.getByRole('heading', { name: 'Model registry' })).toBeInTheDocument();
    expect(screen.getByText(SCREEN_DESCRIPTION)).toBeInTheDocument();

    const profilesSection = screen.getByTestId('model-registry-profiles');
    expect(within(profilesSection).getByRole('heading', { name: 'Model profiles' })).toBeInTheDocument();

    const reasoningRow = within(profilesSection).getByTestId('model-profile-row-p-reasoning');
    expect(within(reasoningRow).getByTestId('model-profile-name-p-reasoning')).toHaveTextContent('reasoning');
    expect(within(reasoningRow).getByTestId('model-profile-provider-p-reasoning')).toHaveTextContent('openai');
    expect(within(reasoningRow).getByTestId('model-profile-base-url-p-reasoning')).toHaveTextContent(
      'https://api.openai.com/v1',
    );
    expect(within(reasoningRow).getByTestId('model-profile-model-id-p-reasoning')).toHaveTextContent('gpt-4o');
    expect(within(reasoningRow).getByTestId('model-profile-auth-type-p-reasoning')).toHaveTextContent('apiKey');
    expect(within(reasoningRow).getByTestId('model-profile-secret-reference-p-reasoning')).toHaveTextContent(
      'galaxy-model-openai-primary',
    );
    expect(within(reasoningRow).getByTestId('model-profile-timeout-p-reasoning')).toHaveTextContent('60');
    expect(within(reasoningRow).getByTestId('model-profile-max-tokens-p-reasoning')).toHaveTextContent('4096');
    expect(within(reasoningRow).getByTestId('model-profile-fallback-p-reasoning')).toHaveTextContent('fast');
    const reasoningState = within(reasoningRow).getByTestId('model-profile-state-p-reasoning');
    expect(reasoningState).toHaveTextContent('active');
    expect(reasoningState).toHaveAttribute('data-tone', 'success');
    expect(within(reasoningRow).getByTestId('model-profile-edit-p-reasoning')).toHaveAttribute(
      'aria-label',
      'Edit model profile reasoning',
    );
    expect(within(reasoningRow).getByTestId('model-profile-test-p-reasoning')).toBeInTheDocument();
    expect(within(reasoningRow).getByTestId('model-profile-deactivate-p-reasoning')).toBeInTheDocument();
    expect(within(reasoningRow).queryByTestId('model-profile-activate-p-reasoning')).not.toBeInTheDocument();
    // The base URL is rendered as text, never as a link built from server data.
    expect(within(reasoningRow).queryByRole('link')).not.toBeInTheDocument();

    const fastRow = within(profilesSection).getByTestId('model-profile-row-p-fast');
    expect(within(fastRow).getByTestId('model-profile-name-p-fast')).toHaveTextContent('fast');
    expect(within(fastRow).getByTestId('model-profile-provider-p-fast')).toHaveTextContent('anthropic');
    expect(within(fastRow).getByTestId('model-profile-model-id-p-fast')).toHaveTextContent(
      'claude-3-5-haiku-20241022',
    );
    expect(within(fastRow).getByTestId('model-profile-secret-reference-p-fast')).toHaveTextContent(
      'galaxy-model-anthropic-fast',
    );
    expect(within(fastRow).getByTestId('model-profile-fallback-p-fast')).toHaveTextContent('—');

    const slowpokeRow = within(profilesSection).getByTestId('model-profile-row-p-slowpoke');
    const slowState = within(slowpokeRow).getByTestId('model-profile-state-p-slowpoke');
    expect(slowState).toHaveTextContent('inactive');
    expect(slowState).toHaveAttribute('data-tone', 'cancelled');
    expect(within(slowpokeRow).getByTestId('model-profile-activate-p-slowpoke')).toBeInTheDocument();
    expect(within(slowpokeRow).queryByTestId('model-profile-deactivate-p-slowpoke')).not.toBeInTheDocument();

    const bindingsSection = screen.getByTestId('model-registry-bindings');
    expect(
      within(bindingsSection).getByRole('heading', { name: 'Agent model bindings' }),
    ).toBeInTheDocument();
    const bindingRow = within(bindingsSection).getByTestId('agent-binding-row-binding-order-intake');
    expect(within(bindingRow).getByTestId('agent-binding-agent-binding-order-intake')).toHaveTextContent(
      'order-intake',
    );
    expect(within(bindingRow).getByTestId('agent-binding-profile-binding-order-intake')).toHaveTextContent(
      'reasoning',
    );
    expect(within(bindingRow).getByTestId('agent-binding-rebind-binding-order-intake')).toHaveAttribute(
      'aria-label',
      'Rebind order-intake',
    );

    expect(screen.getByTestId('model-registry-new-profile')).toHaveTextContent('New profile');
    expect(screen.getByTestId('model-registry-bind-agent')).toHaveTextContent('Bind agent');

    // No credential control and no credential-like value anywhere on the screen.
    expect(document.querySelector('input[type="password"]')).toBeNull();
    expect(document.body.textContent ?? '').not.toMatch(/sk-[A-Za-z0-9]/);

    expect(callAt(rendered.calls, 'GET', '/modelProfile').query).toEqual({ limit: 200 });
    expect(callAt(rendered.calls, 'GET', '/agentModelBinding').query).toEqual({ limit: 200 });
    await expectNoViolations();
  });

  it('creates a profile through the dialog, persists it and shows it on re-open', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [] };
    const rendered = renderRegistry({ clients: createHandlers(state) });
    await screen.findByTestId('model-profile-row-p-reasoning');

    await user.click(screen.getByTestId('model-registry-new-profile'));
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await user.type(within(dialog).getByTestId('model-profile-form-name'), 'slowpoke');
    await user.type(within(dialog).getByTestId('model-profile-form-provider'), 'vllm');
    await user.type(within(dialog).getByTestId('model-profile-form-base-url'), 'https://vllm.example.test/v1');
    await user.type(within(dialog).getByTestId('model-profile-form-model-id'), 'llama-3');
    await user.type(within(dialog).getByTestId('model-profile-form-secret-reference'), 'galaxy-model-slowpoke');
    await user.type(within(dialog).getByTestId('model-profile-form-timeout'), '90');
    await user.type(within(dialog).getByTestId('model-profile-form-max-tokens'), '2048');
    expect(within(dialog).getByTestId('model-profile-form-secret-help')).toHaveTextContent(
      'A Secrets Manager ARN or name under the galaxy-model- prefix — never a credential value.',
    );
    expect(dialog.querySelector('input[type="password"]')).toBeNull();
    await expectNoViolations();

    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(1));
    const post = callAt(rendered.calls, 'POST', '/modelProfile');
    expect(post.body).toEqual({
      name: 'slowpoke',
      provider: 'vllm',
      baseUrl: 'https://vllm.example.test/v1',
      modelId: 'llama-3',
      authType: 'apiKey',
      secretReference: 'galaxy-model-slowpoke',
      timeoutSeconds: 90,
      maxTokens: 2048,
    });
    expect(post.body).not.toHaveProperty('fallbackProfileName');
    expect(post.body).not.toHaveProperty('state');
    expect(post.headers?.['Idempotency-Key']).toMatch(UUID_RE);

    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());
    const row = await screen.findByTestId('model-profile-row-p-slowpoke');
    expect(within(row).getByTestId('model-profile-name-p-slowpoke')).toHaveTextContent('slowpoke');
    expect(within(row).getByTestId('model-profile-provider-p-slowpoke')).toHaveTextContent('vllm');
    expect(within(row).getByTestId('model-profile-base-url-p-slowpoke')).toHaveTextContent(
      'https://vllm.example.test/v1',
    );
    expect(within(row).getByTestId('model-profile-model-id-p-slowpoke')).toHaveTextContent('llama-3');
    expect(within(row).getByTestId('model-profile-auth-type-p-slowpoke')).toHaveTextContent('apiKey');
    expect(within(row).getByTestId('model-profile-secret-reference-p-slowpoke')).toHaveTextContent(
      'galaxy-model-slowpoke',
    );
    expect(within(row).getByTestId('model-profile-timeout-p-slowpoke')).toHaveTextContent('90');
    expect(within(row).getByTestId('model-profile-max-tokens-p-slowpoke')).toHaveTextContent('2048');
    expect(within(row).getByTestId('model-profile-fallback-p-slowpoke')).toHaveTextContent('—');
    expect(within(row).getByTestId('model-profile-state-p-slowpoke')).toHaveTextContent('active');
    expect(within(row).getByTestId('model-profile-state-p-slowpoke')).toHaveAttribute('data-tone', 'success');

    rendered.unmount();
    const reopened = renderRegistry({ clients: createHandlers(state) });
    const reopenedRow = await screen.findByTestId('model-profile-row-p-slowpoke');
    expect(within(reopenedRow).getByTestId('model-profile-name-p-slowpoke')).toHaveTextContent('slowpoke');
    expect(within(reopenedRow).getByTestId('model-profile-secret-reference-p-slowpoke')).toHaveTextContent(
      'galaxy-model-slowpoke',
    );
    expect(reopened.calls.some((call) => call.method === 'POST')).toBe(false);
  });

  it('offers existing profiles plus No fallback and sets the chosen fallback with no typing', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [] };
    renderRegistry({ clients: createHandlers(state) });
    await screen.findByTestId('model-profile-row-p-reasoning');

    await user.click(screen.getByTestId('model-registry-new-profile'));
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    const fallback = within(dialog).getByTestId('model-profile-form-fallback');
    expect(optionLabels(fallback)).toEqual(['No fallback', 'reasoning', 'fast']);
    await user.selectOptions(fallback, 'fast');
    expect(fallback).toHaveValue('fast');
    await user.click(within(dialog).getByTestId('model-profile-form-cancel'));
    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());

    // The edited profile is excluded from its own fallback choices.
    await user.click(screen.getByTestId('model-profile-edit-p-reasoning'));
    const editDialog = await screen.findByTestId('model-profile-form-dialog');
    const editFallback = within(editDialog).getByTestId('model-profile-form-fallback');
    expect(optionLabels(editFallback)).toEqual(['No fallback', 'fast']);
    await expectNoViolations();
  });

  it('edits a profile model identifier and secret reference with a minimal merge-patch and leaves other fields unchanged', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [] };
    const rendered = renderRegistry({ clients: createHandlers(state) });
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-profile-edit-p-fast'));
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    expect(within(dialog).getByTestId('model-profile-form-name-readonly')).toHaveTextContent('fast');
    expect(within(dialog).queryByTestId('model-profile-form-name')).not.toBeInTheDocument();
    expect(within(dialog).getByText('Profile name (immutable)')).toBeInTheDocument();
    expect(within(dialog).queryByRole('textbox', { name: /profile name/i })).not.toBeInTheDocument();
    expect(dialog.querySelector('input[type="password"]')).toBeNull();
    // No field in the form sets the state.
    const fieldIds = Array.from(dialog.querySelectorAll('input, select, textarea')).map(
      (element) => element.getAttribute('data-testid') ?? '',
    );
    expect(fieldIds.some((id) => /^model-profile-form-state/.test(id))).toBe(false);

    const modelIdInput = within(dialog).getByTestId('model-profile-form-model-id');
    expect(modelIdInput).toHaveValue('claude-3-5-haiku-20241022');
    await user.clear(modelIdInput);
    await user.type(modelIdInput, 'claude-3-5-sonnet-20241022');
    const secretInput = within(dialog).getByTestId('model-profile-form-secret-reference');
    expect(secretInput).toHaveValue('galaxy-model-anthropic-fast');
    await user.clear(secretInput);
    await user.type(secretInput, 'galaxy-model-sec-new');
    await expectNoViolations();
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}')).toHaveLength(1));
    const patch = callAt(rendered.calls, 'PATCH', '/modelProfile/{id}');
    expect(patch.pathParams).toEqual({ id: FAST_ID });
    expect(patch.body).toEqual({
      modelId: 'claude-3-5-sonnet-20241022',
      secretReference: 'galaxy-model-sec-new',
    });
    expect(patch.body).not.toHaveProperty('name');
    expect(patch.body).not.toHaveProperty('state');
    expect(patch.headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(patch.headers?.['Idempotency-Key']).toMatch(UUID_RE);

    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());
    const row = screen.getByTestId('model-profile-row-p-fast');
    expect(within(row).getByTestId('model-profile-model-id-p-fast')).toHaveTextContent(
      'claude-3-5-sonnet-20241022',
    );
    expect(within(row).getByTestId('model-profile-secret-reference-p-fast')).toHaveTextContent(
      'galaxy-model-sec-new',
    );
    expect(within(row).getByTestId('model-profile-provider-p-fast')).toHaveTextContent('anthropic');
    expect(within(row).getByTestId('model-profile-base-url-p-fast')).toHaveTextContent(
      'https://api.anthropic.com',
    );
    expect(within(row).getByTestId('model-profile-timeout-p-fast')).toHaveTextContent('30');
    expect(within(row).getByTestId('model-profile-max-tokens-p-fast')).toHaveTextContent('2048');
    expect(within(row).getByTestId('model-profile-fallback-p-fast')).toHaveTextContent('—');
    expect(within(row).getByTestId('model-profile-state-p-fast')).toHaveTextContent('active');

    rendered.unmount();
    const reopened = renderRegistry({ clients: createHandlers(state) });
    const reopenedRow = await screen.findByTestId('model-profile-row-p-fast');
    expect(within(reopenedRow).getByTestId('model-profile-model-id-p-fast')).toHaveTextContent(
      'claude-3-5-sonnet-20241022',
    );
    expect(within(reopenedRow).getByTestId('model-profile-secret-reference-p-fast')).toHaveTextContent(
      'galaxy-model-sec-new',
    );
    expect(within(reopenedRow).getByTestId('model-profile-provider-p-fast')).toHaveTextContent('anthropic');
    expect(reopened.calls.some((call) => call.method === 'PATCH')).toBe(false);
  });

  it('renders a 400 naming baseUrl verbatim and leaves the profiles list unchanged', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [] };
    const base = createHandlers(state);
    const server = {
      reason: 'InvalidInput',
      message: 'baseUrl is required',
      correlationId: 'corr-baseurl-400',
    };
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path) =>
        path === '/modelProfile'
          ? tmfError(400, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-reasoning');
    await user.click(screen.getByTestId('model-registry-new-profile'));
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await user.type(within(dialog).getByTestId('model-profile-form-name'), 'slowpoke');
    await user.type(within(dialog).getByTestId('model-profile-form-provider'), 'vllm');
    await user.type(within(dialog).getByTestId('model-profile-form-model-id'), 'llama-3');
    await user.type(within(dialog).getByTestId('model-profile-form-secret-reference'), 'galaxy-model-slowpoke');
    await user.type(within(dialog).getByTestId('model-profile-form-timeout'), '90');
    await user.type(within(dialog).getByTestId('model-profile-form-max-tokens'), '2048');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    const banner = await within(dialog).findByTestId('model-profile-form-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('model-profile-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('model-profile-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('model-profile-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(dialog).getByTestId('model-profile-form-name')).toHaveValue('slowpoke');
    expect(screen.getByTestId('model-profile-form-dialog')).toBeInTheDocument();
    expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(1);

    await waitFor(() => expect(callsOf(rendered.calls, 'GET', '/modelProfile').length).toBeGreaterThanOrEqual(2));
    expect(screen.queryByTestId('model-profile-row-p-slowpoke')).not.toBeInTheDocument();
    expect(screen.getAllByTestId(/^model-profile-row-/)).toHaveLength(2);
    await expectNoViolations();
  });

  it('shows a 409 duplicate-name refusal verbatim and leaves exactly one profile with that name', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [] };
    const base = createHandlers(state);
    const server = {
      reason: 'Conflict',
      message: "Model profile 'reasoning' already exists",
      correlationId: 'corr-duplicate-409',
    };
    let profileGets = 0;
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) => {
        if (path === '/modelProfile') {
          profileGets += 1;
          return { data: [...state.profiles] };
        }
        if (path === '/agentModelBinding') return { data: [] };
        return { data: [] };
      },
      POST: async (path) =>
        path === '/modelProfile'
          ? tmfError(409, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-reasoning');
    const initialGets = profileGets;

    await user.click(screen.getByTestId('model-registry-new-profile'));
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await user.type(within(dialog).getByTestId('model-profile-form-name'), 'reasoning');
    await user.type(within(dialog).getByTestId('model-profile-form-provider'), 'openai');
    await user.type(within(dialog).getByTestId('model-profile-form-base-url'), 'https://api.openai.com/v1');
    await user.type(within(dialog).getByTestId('model-profile-form-model-id'), 'gpt-4o');
    await user.type(within(dialog).getByTestId('model-profile-form-secret-reference'), 'galaxy-model-openai-primary');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    const banner = await within(dialog).findByTestId('model-profile-form-error');
    expect(within(banner).getByTestId('model-profile-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('model-profile-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('model-profile-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.getByTestId('model-profile-form-dialog')).toBeInTheDocument();
    expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(1);

    await waitFor(() => expect(profileGets).toBeGreaterThan(initialGets));
    const names = screen
      .getAllByTestId(/^model-profile-name-/)
      .map((cell) => cell.textContent);
    expect(names.filter((name) => name === 'reasoning')).toHaveLength(1);
    expect(screen.getAllByTestId(/^model-profile-row-/)).toHaveLength(2);
    await expectNoViolations();
  });

  it('renders the platform fallback-cycle 400 verbatim and leaves the profile fallback unchanged', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [] };
    const base = createHandlers(state);
    const server = {
      reason: 'InvalidInput',
      message: 'fallbackProfileName would create a cycle: fast → reasoning → fast',
      correlationId: 'corr-cycle-400',
    };
    let profileGets = 0;
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) => {
        if (path === '/modelProfile') {
          profileGets += 1;
          return { data: [...state.profiles] };
        }
        if (path === '/agentModelBinding') return { data: [] };
        return { data: [] };
      },
      PATCH: async (path) =>
        path === '/modelProfile/{id}'
          ? tmfError(400, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-fast');
    const initialGets = profileGets;

    await user.click(screen.getByTestId('model-profile-edit-p-fast'));
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('model-profile-form-fallback'), 'reasoning');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    const banner = await within(dialog).findByTestId('model-profile-form-error');
    expect(within(banner).getByTestId('model-profile-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('model-profile-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('model-profile-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.getByTestId('model-profile-form-dialog')).toBeInTheDocument();
    expect(callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}')).toHaveLength(1);

    await waitFor(() => expect(profileGets).toBeGreaterThan(initialGets));
    const fastRow = screen.getByTestId('model-profile-row-p-fast');
    expect(within(fastRow).getByTestId('model-profile-fallback-p-fast')).toHaveTextContent('—');
    await expectNoViolations();
  });

  it('keeps the entered values on a 503 profile save and retries with the same Idempotency-Key', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [] };
    const base = createHandlers(state);
    const server = {
      reason: 'ServiceUnavailable',
      message: 'Model profile creation is temporarily unavailable.',
      correlationId: 'corr-profile-save-503',
    };
    let postCount = 0;
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path, body) => {
        if (path !== '/modelProfile') return { data: {} };
        postCount += 1;
        if (postCount === 1) return tmfError(503, server.reason, server.message, server.correlationId);
        const create = body as ModelProfileCreate;
        const created = modelProfileFixture({
          id: `p-${create.name}`,
          name: create.name,
          provider: create.provider,
          baseUrl: create.baseUrl,
          modelId: create.modelId,
          authType: create.authType,
          secretReference: create.secretReference,
          timeoutSeconds: create.timeoutSeconds ?? 30,
          maxTokens: create.maxTokens ?? 1024,
          fallbackProfileName: create.fallbackProfileName ?? null,
          state: 'active',
        });
        state.profiles = [...state.profiles, created];
        return { data: created };
      },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-reasoning');
    await user.click(screen.getByTestId('model-registry-new-profile'));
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
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(server.correlationId);
    expect(within(errorState).getByText(server.message)).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-name')).toHaveValue('slowpoke');
    expect(within(dialog).getByTestId('model-profile-form-provider')).toHaveValue('vllm');
    await expectNoViolations();

    await user.click(within(errorState).getByTestId('error-retry'));
    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(2));
    const attempts = callsOf(rendered.calls, 'POST', '/modelProfile');
    expect(attempts[0].headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(
      attempts.every(
        (call) => call.headers?.['Idempotency-Key'] === attempts[0].headers?.['Idempotency-Key'],
      ),
    ).toBe(true);
    expect(attempts[1].body).toEqual(attempts[0].body);

    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());
    const row = await screen.findByTestId('model-profile-row-p-slowpoke');
    expect(within(row).getByTestId('model-profile-name-p-slowpoke')).toHaveTextContent('slowpoke');
    expect(within(row).getByTestId('model-profile-state-p-slowpoke')).toHaveTextContent('active');
    expect(screen.getAllByTestId(/^model-profile-row-/)).toHaveLength(3);
  });
});

/* -------------------------------------------------------------------------- */
/* Activate / deactivate confirmation                                         */
/* -------------------------------------------------------------------------- */

describe('studio__model_registry__state_change', () => {
  it('deactivates a profile after confirmation, shows inactive and offers activation only, and re-open shows inactive', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [] };
    const rendered = renderRegistry({ clients: createHandlers(state) });
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-profile-deactivate-p-fast'));
    const dialog = await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    expect(within(dialog).getByText('Deactivate profile "fast"?')).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        'A deactivated profile cannot be resolved for new agent runs. Agents bound to it fail to resolve until it is activated or rebound.',
      ),
    ).toBeInTheDocument();
    await expectNoViolations();
    await user.click(within(dialog).getByTestId('model-profile-deactivate-confirm-p-fast'));

    await waitFor(() =>
      expect(callsOf(rendered.calls, 'POST', '/modelProfile/{id}/deactivate')).toHaveLength(1),
    );
    const command = callAt(rendered.calls, 'POST', '/modelProfile/{id}/deactivate');
    expect(command.pathParams).toEqual({ id: FAST_ID });
    expect(command.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(command.body).toBeUndefined();

    await waitFor(() =>
      expect(screen.queryByTestId('model-profile-deactivate-dialog-p-fast')).not.toBeInTheDocument(),
    );
    await waitFor(() => {
      const row = screen.getByTestId('model-profile-row-p-fast');
      expect(within(row).getByTestId('model-profile-state-p-fast')).toHaveTextContent('inactive');
    });
    const row = screen.getByTestId('model-profile-row-p-fast');
    expect(within(row).getByTestId('model-profile-state-p-fast')).toHaveAttribute('data-tone', 'cancelled');
    expect(within(row).getByTestId('model-profile-activate-p-fast')).toBeInTheDocument();
    expect(within(row).queryByTestId('model-profile-deactivate-p-fast')).not.toBeInTheDocument();
    await expectNoViolations();

    rendered.unmount();
    const reopened = renderRegistry({ clients: createHandlers(state) });
    const reopenedRow = await screen.findByTestId('model-profile-row-p-fast');
    expect(within(reopenedRow).getByTestId('model-profile-state-p-fast')).toHaveTextContent('inactive');
    expect(within(reopenedRow).getByTestId('model-profile-activate-p-fast')).toBeInTheDocument();
    expect(reopened.calls.some((call) => call.method === 'POST')).toBe(false);
  });

  it('sends no state change when the confirmation is dismissed by Cancel or Escape', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [] };
    const rendered = renderRegistry({ clients: createHandlers(state) });
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-profile-deactivate-p-fast'));
    const dialog = await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    await expectNoViolations();
    await user.click(within(dialog).getByTestId('model-profile-deactivate-dialog-p-fast-cancel'));
    await waitFor(() =>
      expect(screen.queryByTestId('model-profile-deactivate-dialog-p-fast')).not.toBeInTheDocument(),
    );

    await user.click(screen.getByTestId('model-profile-deactivate-p-fast'));
    await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    await user.keyboard('{Escape}');
    await waitFor(() =>
      expect(screen.queryByTestId('model-profile-deactivate-dialog-p-fast')).not.toBeInTheDocument(),
    );

    expect(callsOf(rendered.calls, 'POST', '/modelProfile/{id}/deactivate')).toHaveLength(0);
    expect(callsOf(rendered.calls, 'POST', '/modelProfile/{id}/activate')).toHaveLength(0);
    const row = screen.getByTestId('model-profile-row-p-fast');
    expect(within(row).getByTestId('model-profile-state-p-fast')).toHaveTextContent('active');
  });

  it('operates the confirmation by keyboard and dismisses a later confirmation with Escape', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: [fastProfile()], bindings: [] };
    const rendered = renderRegistry({ clients: createHandlers(state) });
    await screen.findByTestId('model-profile-row-p-fast');

    const trigger = screen.getByTestId('model-profile-deactivate-p-fast');
    let tabs = 0;
    while (document.activeElement !== trigger && tabs < 30) {
      await user.tab();
      tabs += 1;
    }
    expect(document.activeElement).toBe(trigger);
    await user.keyboard('{Enter}');
    const dialog = await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    const confirm = within(dialog).getByTestId('model-profile-deactivate-confirm-p-fast');
    let dialogTabs = 0;
    while (document.activeElement !== confirm && dialogTabs < 10) {
      await user.tab();
      dialogTabs += 1;
    }
    expect(document.activeElement).toBe(confirm);
    await user.keyboard('{Enter}');

    await waitFor(() =>
      expect(callsOf(rendered.calls, 'POST', '/modelProfile/{id}/deactivate')).toHaveLength(1),
    );
    await waitFor(() =>
      expect(screen.queryByTestId('model-profile-deactivate-dialog-p-fast')).not.toBeInTheDocument(),
    );
    const row = screen.getByTestId('model-profile-row-p-fast');
    await waitFor(() =>
      expect(within(row).getByTestId('model-profile-state-p-fast')).toHaveTextContent('inactive'),
    );

    const activateTrigger = screen.getByTestId('model-profile-activate-p-fast');
    let activateTabs = 0;
    while (document.activeElement !== activateTrigger && activateTabs < 30) {
      await user.tab();
      activateTabs += 1;
    }
    expect(document.activeElement).toBe(activateTrigger);
    await user.keyboard('{Enter}');
    await screen.findByTestId('model-profile-activate-dialog-p-fast');
    await user.keyboard('{Escape}');
    await waitFor(() =>
      expect(screen.queryByTestId('model-profile-activate-dialog-p-fast')).not.toBeInTheDocument(),
    );
    expect(callsOf(rendered.calls, 'POST', '/modelProfile/{id}/activate')).toHaveLength(0);
  });

  it('reports an already-inactive conflict with the server reason and correlation id and refreshes the profile to inactive', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: [fastProfile()], bindings: [] };
    const base = createHandlers(state);
    const server = {
      reason: 'Conflict',
      message: 'Model profile is already inactive.',
      correlationId: 'corr-state-409',
    };
    let profileGets = 0;
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) => {
        if (path === '/modelProfile') {
          profileGets += 1;
          if (profileGets === 1) return { data: state.profiles.map((profile) => ({ ...profile })) };
          return {
            data: state.profiles.map((profile) =>
              profile.id === FAST_ID ? { ...profile, state: 'inactive' } : profile,
            ),
          };
        }
        if (path === '/agentModelBinding') return { data: [] };
        return { data: [] };
      },
      POST: async (path) =>
        path === '/modelProfile/{id}/deactivate'
          ? tmfError(409, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-fast');
    const initialGets = profileGets;

    await user.click(screen.getByTestId('model-profile-deactivate-p-fast'));
    const dialog = await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    await user.click(within(dialog).getByTestId('model-profile-deactivate-confirm-p-fast'));

    const banner = await screen.findByTestId('model-registry-state-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('model-registry-state-error-reason')).toHaveTextContent(
      server.reason,
    );
    expect(within(banner).getByTestId('model-registry-state-error-message')).toHaveTextContent(
      server.message,
    );
    expect(within(banner).getByTestId('model-registry-state-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(callsOf(rendered.calls, 'POST', '/modelProfile/{id}/deactivate')).toHaveLength(1);
    expect(screen.queryByTestId('model-profile-deactivate-dialog-p-fast')).not.toBeInTheDocument();

    await waitFor(() => expect(profileGets).toBeGreaterThan(initialGets));
    const row = screen.getByTestId('model-profile-row-p-fast');
    expect(within(row).getByTestId('model-profile-state-p-fast')).toHaveTextContent('inactive');
    expect(within(row).getByTestId('model-profile-activate-p-fast')).toBeInTheDocument();
    await expectNoViolations();
  });

  it('reports a forbidden state change as access refused with reason and correlation id and leaves the profile active', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: [fastProfile()], bindings: [] };
    const base = createHandlers(state);
    const server = {
      reason: 'Forbidden',
      message: 'The policy refuses the state change.',
      correlationId: 'corr-state-403',
    };
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path) =>
        path === '/modelProfile/{id}/deactivate'
          ? tmfError(403, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-profile-deactivate-p-fast'));
    const dialog = await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    await user.click(within(dialog).getByTestId('model-profile-deactivate-confirm-p-fast'));

    const refused = await screen.findByTestId('model-registry-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('model-profile-row-p-fast')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-profile-deactivate-dialog-p-fast')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-registry-profiles-empty')).not.toBeInTheDocument();
    expect(callsOf(rendered.calls, 'POST', '/modelProfile/{id}/deactivate')).toHaveLength(1);
    await waitFor(() => {
      const adminQueries = rendered.queryClient
        .getQueryCache()
        .getAll()
        .filter((query) => query.queryKey[0] === 'admin');
      expect(adminQueries).toHaveLength(0);
    });
    await expectNoViolations();

    // The platform left the profile active; re-opening confirms it.
    expect(state.profiles.find((profile) => profile.id === FAST_ID)?.state).toBe('active');
    rendered.unmount();
    const reopened = renderRegistry({ clients: createHandlers(state) });
    const reopenedRow = await screen.findByTestId('model-profile-row-p-fast');
    expect(within(reopenedRow).getByTestId('model-profile-state-p-fast')).toHaveTextContent('active');
    expect(reopened.calls.some((call) => call.method === 'POST')).toBe(false);
  });

  it('keeps the state-change key on a 503, shows a retryable error state with its correlation id and retries with the same key', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: [fastProfile()], bindings: [] };
    const base = createHandlers(state);
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The profile state change is temporarily unavailable.',
      correlationId: 'corr-state-503',
    };
    let deactivatePosts = 0;
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path, _body, _headers, pathParams) => {
        if (path !== '/modelProfile/{id}/deactivate') return { data: {} };
        deactivatePosts += 1;
        if (deactivatePosts === 1) {
          return tmfError(503, server.reason, server.message, server.correlationId);
        }
        const id = String(pathParams?.id ?? '');
        const existing = state.profiles.find((profile) => profile.id === id);
        const updated: ModelProfile = { ...(existing as ModelProfile), state: 'inactive' };
        state.profiles = state.profiles.map((profile) => (profile.id === id ? updated : profile));
        return { data: updated };
      },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-fast');
    await user.click(screen.getByTestId('model-profile-deactivate-p-fast'));
    const dialog = await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    await user.click(within(dialog).getByTestId('model-profile-deactivate-confirm-p-fast'));

    const commandError = await screen.findByTestId('model-registry-command-error');
    expect(within(commandError).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(commandError).getByText(server.message)).toBeInTheDocument();
    expect(within(commandError).getByTestId('error-retry')).toBeInTheDocument();
    expect(callsOf(rendered.calls, 'POST', '/modelProfile/{id}/deactivate')).toHaveLength(1);
    expect(screen.queryByTestId('model-profile-deactivate-dialog-p-fast')).not.toBeInTheDocument();
    await expectNoViolations();

    await user.click(within(commandError).getByTestId('error-retry'));
    await waitFor(() =>
      expect(callsOf(rendered.calls, 'POST', '/modelProfile/{id}/deactivate')).toHaveLength(2),
    );
    const attempts = callsOf(rendered.calls, 'POST', '/modelProfile/{id}/deactivate');
    expect(attempts[0].headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(
      attempts.every(
        (call) => call.headers?.['Idempotency-Key'] === attempts[0].headers?.['Idempotency-Key'],
      ),
    ).toBe(true);
    await waitFor(() => expect(screen.queryByTestId('model-registry-command-error')).not.toBeInTheDocument());
    const row = screen.getByTestId('model-profile-row-p-fast');
    await waitFor(() =>
      expect(within(row).getByTestId('model-profile-state-p-fast')).toHaveTextContent('inactive'),
    );
    expect(within(row).getByTestId('model-profile-activate-p-fast')).toBeInTheDocument();
  });

  it('renders the command error state with no correlation id on a network failure and retries with the same key', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: [fastProfile()], bindings: [] };
    const base = createHandlers(state);
    let deactivatePosts = 0;
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path, _body, _headers, pathParams) => {
        if (path !== '/modelProfile/{id}/deactivate') return { data: {} };
        deactivatePosts += 1;
        if (deactivatePosts === 1) throw new TypeError('Failed to fetch');
        const id = String(pathParams?.id ?? '');
        const existing = state.profiles.find((profile) => profile.id === id);
        const updated: ModelProfile = { ...(existing as ModelProfile), state: 'inactive' };
        state.profiles = state.profiles.map((profile) => (profile.id === id ? updated : profile));
        return { data: updated };
      },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-fast');
    await user.click(screen.getByTestId('model-profile-deactivate-p-fast'));
    const dialog = await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    await user.click(within(dialog).getByTestId('model-profile-deactivate-confirm-p-fast'));

    const commandError = await screen.findByTestId('model-registry-command-error');
    expect(within(commandError).queryByTestId('error-correlation-id')).not.toBeInTheDocument();
    expect(within(commandError).getByTestId('error-retry')).toBeInTheDocument();

    await user.click(within(commandError).getByTestId('error-retry'));
    await waitFor(() =>
      expect(callsOf(rendered.calls, 'POST', '/modelProfile/{id}/deactivate')).toHaveLength(2),
    );
    const attempts = callsOf(rendered.calls, 'POST', '/modelProfile/{id}/deactivate');
    expect(attempts[0].headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(
      attempts.every(
        (call) => call.headers?.['Idempotency-Key'] === attempts[0].headers?.['Idempotency-Key'],
      ),
    ).toBe(true);
    await waitFor(() => expect(screen.queryByTestId('model-registry-command-error')).not.toBeInTheDocument());
    const row = screen.getByTestId('model-profile-row-p-fast');
    await waitFor(() =>
      expect(within(row).getByTestId('model-profile-state-p-fast')).toHaveTextContent('inactive'),
    );
  });
});

/* -------------------------------------------------------------------------- */
/* Connectivity test                                                          */
/* -------------------------------------------------------------------------- */

describe('studio__model_registry__connectivity', () => {
  it('runs the connectivity test with no Idempotency-Key and shows healthy with the test time', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [] };
    const base = createHandlers(state);
    const testedAt = '2026-12-10T11:25:00Z';
    const result = profileTestResultFixture({
      profileId: FAST_ID,
      status: 'healthy',
      reason: null,
      testedAt,
    });
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path) =>
        path === '/modelProfile/{id}/test' ? { data: result } : { data: {} },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-profile-test-p-fast'));
    const resultSection = await screen.findByTestId('model-registry-connectivity');
    expect(resultSection.tagName).toBe('SECTION');
    expect(resultSection).toHaveAttribute('aria-live', 'polite');
    expect(resultSection).toHaveAttribute('aria-label', 'Connectivity test results');

    const entry = within(resultSection).getByTestId(`model-registry-connectivity-${FAST_ID}`);
    expect(within(entry).getByTestId('model-registry-connectivity-profile')).toHaveTextContent('fast');
    const status = within(entry).getByTestId('model-registry-connectivity-status');
    expect(status).toHaveTextContent('healthy');
    expect(status).toHaveAttribute('data-tone', 'success');
    expect(within(entry).getByTestId('model-registry-connectivity-reason')).toHaveTextContent('—');
    expect(within(entry).getByTestId('model-registry-connectivity-time')).toHaveTextContent(testedAt);
    expect(resultSection.textContent ?? '').not.toMatch(/galaxy-model-|sk-/);

    const tests = callsOf(rendered.calls, 'POST', '/modelProfile/{id}/test');
    expect(tests).toHaveLength(1);
    expect(tests[0].pathParams).toEqual({ id: FAST_ID });
    expect(tests[0].headers ?? {}).not.toHaveProperty('Idempotency-Key');
    expect(tests[0].body).toBeUndefined();

    // Stored configuration is unchanged by the read-only probe.
    const row = screen.getByTestId('model-profile-row-p-fast');
    expect(within(row).getByTestId('model-profile-secret-reference-p-fast')).toHaveTextContent(
      'galaxy-model-anthropic-fast',
    );
    expect(within(row).getByTestId('model-profile-state-p-fast')).toHaveTextContent('active');
    await expectNoViolations();
  });

  it('shows an unhealthy connectivity result with the platform reason and keeps the configuration unchanged', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: [reasoningProfile(), slowpokeProfile()], bindings: [] };
    const base = createHandlers(state);
    const testedAt = '2026-12-10T11:30:00Z';
    const result = profileTestResultFixture({
      profileId: SLOWPOKE_ID,
      status: 'unhealthy',
      reason: 'timeout',
      testedAt,
    });
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path) =>
        path === '/modelProfile/{id}/test' ? { data: result } : { data: {} },
    };
    renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-slowpoke');

    await user.click(screen.getByTestId('model-profile-test-p-slowpoke'));
    const resultSection = await screen.findByTestId('model-registry-connectivity');
    const entry = within(resultSection).getByTestId(`model-registry-connectivity-${SLOWPOKE_ID}`);
    expect(within(entry).getByTestId('model-registry-connectivity-profile')).toHaveTextContent('slowpoke');
    const status = within(entry).getByTestId('model-registry-connectivity-status');
    expect(status).toHaveTextContent('unhealthy');
    expect(status).toHaveAttribute('data-tone', 'danger');
    expect(within(entry).getByTestId('model-registry-connectivity-reason')).toHaveTextContent('timeout');
    expect(within(entry).getByTestId('model-registry-connectivity-time')).toHaveTextContent(testedAt);

    const row = screen.getByTestId('model-profile-row-p-slowpoke');
    expect(within(row).getByTestId('model-profile-model-id-p-slowpoke')).toHaveTextContent('llama-3');
    expect(within(row).getByTestId('model-profile-secret-reference-p-slowpoke')).toHaveTextContent(
      'galaxy-model-slowpoke',
    );
    expect(within(row).getByTestId('model-profile-timeout-p-slowpoke')).toHaveTextContent('90');
    expect(within(row).getByTestId('model-profile-max-tokens-p-slowpoke')).toHaveTextContent('2048');
    expect(within(row).getByTestId('model-profile-state-p-slowpoke')).toHaveTextContent('inactive');
    await expectNoViolations();
  });

  it('shows access refused with reason and correlation id and no result status when the connectivity test is refused', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: [fastProfile()], bindings: [] };
    const base = createHandlers(state);
    const server = {
      reason: 'Forbidden',
      message: 'The policy refuses the connectivity probe.',
      correlationId: 'corr-test-403',
    };
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path) =>
        path === '/modelProfile/{id}/test'
          ? tmfError(403, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-profile-test-p-fast'));
    const refused = await screen.findByTestId('model-registry-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('model-registry-connectivity')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-registry-connectivity-status')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-profile-row-p-fast')).not.toBeInTheDocument();
    const tests = callsOf(rendered.calls, 'POST', '/modelProfile/{id}/test');
    expect(tests).toHaveLength(1);
    expect(tests[0].headers ?? {}).not.toHaveProperty('Idempotency-Key');
    await waitFor(() => {
      const adminQueries = rendered.queryClient
        .getQueryCache()
        .getAll()
        .filter((query) => query.queryKey[0] === 'admin');
      expect(adminQueries).toHaveLength(0);
    });
    await expectNoViolations();
  });

  it('renders a 400 connectivity refusal with its reason and correlation id and no result status', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: [fastProfile()], bindings: [] };
    const base = createHandlers(state);
    const server = {
      reason: 'InvalidInput',
      message: 'The profile base URL is not reachable.',
      correlationId: 'corr-test-400',
    };
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path) =>
        path === '/modelProfile/{id}/test'
          ? tmfError(400, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-profile-test-p-fast'));
    const banner = await screen.findByTestId('model-registry-test-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('model-registry-test-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('model-registry-test-error-message')).toHaveTextContent(
      server.message,
    );
    expect(within(banner).getByTestId('model-registry-test-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('model-registry-connectivity')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-registry-connectivity-status')).not.toBeInTheDocument();
    const row = screen.getByTestId('model-profile-row-p-fast');
    expect(within(row).getByTestId('model-profile-state-p-fast')).toHaveTextContent('active');
    await expectNoViolations();
  });

  it('shows a retryable connectivity error with its correlation id and retries the same test without an idempotency key', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: [fastProfile()], bindings: [] };
    const base = createHandlers(state);
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The connectivity probe is temporarily unavailable.',
      correlationId: 'corr-test-503',
    };
    let testPosts = 0;
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path, _body, _headers, pathParams) => {
        if (path !== '/modelProfile/{id}/test') return { data: {} };
        testPosts += 1;
        if (testPosts === 1) return tmfError(503, server.reason, server.message, server.correlationId);
        return {
          data: profileTestResultFixture({ profileId: String(pathParams?.id ?? FAST_ID) }),
        };
      },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-profile-test-p-fast'));
    const errorState = await screen.findByTestId('model-registry-test-error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(errorState).getByText(server.message)).toBeInTheDocument();
    expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
    expect(screen.queryByTestId('model-registry-connectivity')).not.toBeInTheDocument();
    await expectNoViolations();

    await user.click(within(errorState).getByTestId('error-retry'));
    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/modelProfile/{id}/test')).toHaveLength(2));
    const tests = callsOf(rendered.calls, 'POST', '/modelProfile/{id}/test');
    expect(tests.every((call) => !(call.headers && 'Idempotency-Key' in call.headers))).toBe(true);
    expect(tests.every((call) => call.body === undefined)).toBe(true);

    const resultSection = await screen.findByTestId('model-registry-connectivity');
    expect(screen.queryByTestId('model-registry-test-error-state')).not.toBeInTheDocument();
    const entry = within(resultSection).getByTestId(`model-registry-connectivity-${FAST_ID}`);
    expect(within(entry).getByTestId('model-registry-connectivity-status')).toHaveTextContent('healthy');
  });

  it('clears a previous connectivity result for a profile when a new test starts', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: [fastProfile()], bindings: [] };
    const base = createHandlers(state);
    let testPosts = 0;
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path, _body, _headers, pathParams) => {
        if (path !== '/modelProfile/{id}/test') return { data: {} };
        testPosts += 1;
        const id = String(pathParams?.id ?? FAST_ID);
        if (testPosts === 1) {
          return {
            data: profileTestResultFixture({ profileId: id, status: 'healthy', testedAt: '2026-12-10T12:00:00Z' }),
          };
        }
        return {
          data: profileTestResultFixture({
            profileId: id,
            status: 'unhealthy',
            reason: 'timeout',
            testedAt: '2026-12-10T12:05:00Z',
          }),
        };
      },
    };
    renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-profile-test-p-fast'));
    let entry = await screen.findByTestId(`model-registry-connectivity-${FAST_ID}`);
    expect(within(entry).getByTestId('model-registry-connectivity-status')).toHaveTextContent('healthy');

    await user.click(screen.getByTestId('model-profile-test-p-fast'));
    await waitFor(() => {
      entry = screen.getByTestId(`model-registry-connectivity-${FAST_ID}`);
      expect(within(entry).getByTestId('model-registry-connectivity-status')).toHaveTextContent(
        'unhealthy',
      );
    });
    expect(within(entry).getByTestId('model-registry-connectivity-reason')).toHaveTextContent('timeout');
    expect(within(entry).getByTestId('model-registry-connectivity-time')).toHaveTextContent(
      '2026-12-10T12:05:00Z',
    );
    expect(screen.getAllByTestId(/^model-registry-connectivity-p-fast$/)).toHaveLength(1);
  });
});

/* -------------------------------------------------------------------------- */
/* Bind and rebind                                                            */
/* -------------------------------------------------------------------------- */

describe('studio__model_registry__bindings', () => {
  it('rebinds an agent to an active profile with exactly one keyed request and shows the new binding on re-open', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: baseProfiles(), bindings: [orderIntakeBinding()] };
    const rendered = renderRegistry({ clients: createHandlers(state) });
    await screen.findByTestId('agent-binding-row-binding-order-intake');

    await user.click(screen.getByTestId('agent-binding-rebind-binding-order-intake'));
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    expect(within(dialog).getByTestId('agent-binding-form-agent-readonly')).toHaveTextContent(
      'order-intake',
    );
    const select = within(dialog).getByTestId('agent-binding-form-profile');
    // Only the active profiles are offered: slowpoke is inactive.
    expect(optionLabels(select)).toEqual(['Select an active profile', 'reasoning', 'fast']);
    expect(optionValues(select)).not.toContain('slowpoke');
    await user.selectOptions(select, 'fast');
    expect(select).toHaveValue('fast');
    await expectNoViolations();
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(1));
    const patches = callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}');
    expect(patches).toHaveLength(1);
    expect(patches[0].pathParams).toEqual({ id: ORDER_INTAKE_BINDING_ID });
    expect(patches[0].body).toEqual({ profileName: 'fast' });
    expect(patches[0].headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(patches[0].headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(callsOf(rendered.calls, 'POST', '/agentModelBinding')).toHaveLength(0);

    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());
    await waitFor(() => {
      const row = screen.getByTestId('agent-binding-row-binding-order-intake');
      expect(within(row).getByTestId('agent-binding-profile-binding-order-intake')).toHaveTextContent('fast');
    });

    rendered.unmount();
    const reopened = renderRegistry({ clients: createHandlers(state) });
    const reopenedRow = await screen.findByTestId('agent-binding-row-binding-order-intake');
    expect(within(reopenedRow).getByTestId('agent-binding-profile-binding-order-intake')).toHaveTextContent(
      'fast',
    );
    expect(reopened.calls.some((call) => call.method === 'PATCH')).toBe(false);
  });

  it('sends no binding change when the rebind dialog is closed without saving', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: baseProfiles(), bindings: [orderIntakeBinding()] };
    const rendered = renderRegistry({ clients: createHandlers(state) });
    await screen.findByTestId('agent-binding-row-binding-order-intake');

    await user.click(screen.getByTestId('agent-binding-rebind-binding-order-intake'));
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-cancel'));
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());

    expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(0);
    expect(callsOf(rendered.calls, 'POST', '/agentModelBinding')).toHaveLength(0);
    const row = screen.getByTestId('agent-binding-row-binding-order-intake');
    expect(within(row).getByTestId('agent-binding-profile-binding-order-intake')).toHaveTextContent(
      'reasoning',
    );
  });

  it('renders the platform 400 for a missing profile verbatim and keeps the binding unchanged', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [orderIntakeBinding()] };
    const base = createHandlers(state);
    const server = {
      reason: 'InvalidInput',
      message: "profile 'fast' was not found",
      correlationId: 'corr-missing-400',
    };
    let bindingGets = 0;
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) => {
        if (path === '/agentModelBinding') {
          bindingGets += 1;
          return { data: [...state.bindings] };
        }
        return { data: [...state.profiles] };
      },
      PATCH: async (path) =>
        path === '/agentModelBinding/{id}'
          ? tmfError(400, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('agent-binding-row-binding-order-intake');
    const initialGets = bindingGets;

    await user.click(screen.getByTestId('agent-binding-rebind-binding-order-intake'));
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    const banner = await within(dialog).findByTestId('agent-binding-form-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('agent-binding-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('agent-binding-form-error-message')).toHaveTextContent(
      server.message,
    );
    expect(within(banner).getByTestId('agent-binding-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.getByTestId('agent-binding-form-dialog')).toBeInTheDocument();
    expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(1);

    await waitFor(() => expect(bindingGets).toBeGreaterThan(initialGets));
    expect(screen.getAllByTestId(/^agent-binding-row-/)).toHaveLength(1);
    const row = screen.getByTestId('agent-binding-row-binding-order-intake');
    expect(within(row).getByTestId('agent-binding-profile-binding-order-intake')).toHaveTextContent(
      'reasoning',
    );
    await expectNoViolations();
  });

  it('binds an unbound agent to an active profile and shows it on re-open', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: baseProfiles(), bindings: [orderIntakeBinding()] };
    const rendered = renderRegistry({ clients: createHandlers(state) });
    await screen.findByTestId('agent-binding-row-binding-order-intake');

    await user.click(screen.getByTestId('model-registry-bind-agent'));
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    expect(within(dialog).queryByTestId('agent-binding-form-agent-readonly')).not.toBeInTheDocument();
    const agentInput = within(dialog).getByTestId('agent-binding-form-agent');
    const select = within(dialog).getByTestId('agent-binding-form-profile');
    expect(optionLabels(select)).toEqual(['Select an active profile', 'reasoning', 'fast']);
    await user.type(agentInput, ' catalog-design ');
    await user.selectOptions(select, 'reasoning');
    await expectNoViolations();
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/agentModelBinding')).toHaveLength(1));
    const post = callAt(rendered.calls, 'POST', '/agentModelBinding');
    expect(post.body).toEqual({ agent: 'catalog-design', profileName: 'reasoning' });
    expect(post.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(0);

    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());
    const row = await screen.findByTestId('agent-binding-row-binding-catalog-design');
    expect(within(row).getByTestId('agent-binding-agent-binding-catalog-design')).toHaveTextContent(
      'catalog-design',
    );
    expect(within(row).getByTestId('agent-binding-profile-binding-catalog-design')).toHaveTextContent(
      'reasoning',
    );

    rendered.unmount();
    const reopened = renderRegistry({ clients: createHandlers(state) });
    const reopenedRow = await screen.findByTestId('agent-binding-row-binding-catalog-design');
    expect(within(reopenedRow).getByTestId('agent-binding-profile-binding-catalog-design')).toHaveTextContent(
      'reasoning',
    );
    expect(reopened.calls.some((call) => call.method === 'POST')).toBe(false);
  });

  it('shows a 409 already-bound refusal verbatim and keeps one binding for the agent', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [orderIntakeBinding()] };
    const base = createHandlers(state);
    const server = {
      reason: 'Conflict',
      message: 'Agent order-intake already has a binding.',
      correlationId: 'corr-bound-409',
    };
    let bindingGets = 0;
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) => {
        if (path === '/agentModelBinding') {
          bindingGets += 1;
          return { data: [...state.bindings] };
        }
        return { data: [...state.profiles] };
      },
      POST: async (path) =>
        path === '/agentModelBinding'
          ? tmfError(409, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('agent-binding-row-binding-order-intake');
    const initialGets = bindingGets;

    await user.click(screen.getByTestId('model-registry-bind-agent'));
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.type(within(dialog).getByTestId('agent-binding-form-agent'), 'order-intake');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'reasoning');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    const banner = await within(dialog).findByTestId('agent-binding-form-error');
    expect(within(banner).getByTestId('agent-binding-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('agent-binding-form-error-message')).toHaveTextContent(
      server.message,
    );
    expect(within(banner).getByTestId('agent-binding-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.getByTestId('agent-binding-form-dialog')).toBeInTheDocument();
    expect(callsOf(rendered.calls, 'POST', '/agentModelBinding')).toHaveLength(1);

    await waitFor(() => expect(bindingGets).toBeGreaterThan(initialGets));
    expect(screen.getAllByTestId(/^agent-binding-row-/)).toHaveLength(1);
    const row = screen.getByTestId('agent-binding-row-binding-order-intake');
    expect(within(row).getByTestId('agent-binding-profile-binding-order-intake')).toHaveTextContent(
      'reasoning',
    );
    await expectNoViolations();
  });

  it('reports a forbidden rebind as access refused with reason and correlation id and leaves the binding unchanged', async () => {
    const user = userEvent.setup();
    const state: RegistryState = { profiles: activeProfiles(), bindings: [orderIntakeBinding()] };
    const base = createHandlers(state);
    const server = {
      reason: 'Forbidden',
      message: 'The policy refuses the rebind.',
      correlationId: 'corr-rebind-403',
    };
    const clients: FakeClientOptions = {
      ...base,
      PATCH: async (path) =>
        path === '/agentModelBinding/{id}'
          ? tmfError(403, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('agent-binding-row-binding-order-intake');

    await user.click(screen.getByTestId('agent-binding-rebind-binding-order-intake'));
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    const refused = await screen.findByTestId('model-registry-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('agent-binding-row-binding-order-intake')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-registry-bindings-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument();
    expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(1);
    await waitFor(() => {
      const adminQueries = rendered.queryClient
        .getQueryCache()
        .getAll()
        .filter((query) => query.queryKey[0] === 'admin');
      expect(adminQueries).toHaveLength(0);
    });
    await expectNoViolations();

    // The platform binding is unchanged; re-opening confirms it.
    expect(state.bindings[0].profileName).toBe('reasoning');
    rendered.unmount();
    const reopened = renderRegistry({ clients: createHandlers(state) });
    const reopenedRow = await screen.findByTestId('agent-binding-row-binding-order-intake');
    expect(within(reopenedRow).getByTestId('agent-binding-profile-binding-order-intake')).toHaveTextContent(
      'reasoning',
    );
    expect(reopened.calls.some((call) => call.method === 'PATCH')).toBe(false);
  });
});
