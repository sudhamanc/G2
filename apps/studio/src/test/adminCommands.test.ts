/**
 * Task 2.5 — admin command idempotency lifecycle over the Role definitions and
 * Model registry query-hook modules and their dialogs (design › UI › Command
 * idempotency lifecycle, Decision D5, › Service and query layer, › Test design
 * hooks; studio spec "Admin commands carry an idempotency key and apply once";
 * threat-model T6, D3, V-5).
 *
 * Cases asserted (task 2.5 (a)–(j)):
 * (a) a 503/network failure keeps the key and Retry re-sends the same body with
 *     that key; a duplicate submission with the same key returns the original
 *     result; each submission carries one freshly minted UUID key;
 * (b) editing a field after a failed save clears the pending submission so the
 *     next save mints a new key;
 * (c) success and 400/409 clear the key while 503/network keep it;
 * (d) the activate/deactivate key is keyed by profileId|action and re-used on
 *     retry;
 * (e) POST /modelProfile/{id}/test carries no Idempotency-Key property and no body;
 * (f) exactly one binding-change request is sent per save (closing sends none);
 * (g) the three PATCH operations carry Content-Type application/merge-patch+json;
 * (h) keys are never persisted, rendered or logged;
 * (i) the list hooks apply expectList (a non-JSON 200 throws), the record guard
 *     expectRecord rejects a non-JSON 200, and list queries use staleTime 0 /
 *     refetchOnMount 'always' with no refetchInterval;
 * (j) each mutation invalidates its keys in onSettled so a 400/409 refusal
 *     refreshes the affected list.
 *
 * Key equality is always asserted from the recorded request headers of the
 * shared fake-client `calls` log (never from a private hook field).
 *
 * Note on (d): the activate/deactivate `PendingCommand` key lives in the
 * confirmation state (design › Command idempotency lifecycle table: one key
 * kept per `profileId|action`, re-used across retries, rotated on success or a
 * 400/409 refusal, never minted by a dismissed confirmation). This suite
 * models that confirmation key area and drives the delivered
 * `useActivateModelProfile` / `useDeactivateModelProfile` hooks with it; the
 * hooks themselves must never substitute a key for a caller-supplied one.
 */
import { act, renderHook, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createElement, useState, type ReactNode } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, expect, it, vi } from 'vitest';
import type { components as IdentityComponents } from '@galaxy/api-clients/generated/identity-access';
import type { components as ModelRegistryComponents } from '@galaxy/api-clients/generated/model-registry';
import { adminQueryKeys } from '@/features/admin-common/adminQueryKeys';
import { correlationIdOf } from '@/features/admin-common/adminState';
import { expectRecord } from '@/features/admin-common/adminResponse';
import { RoleFormDialog } from '@/features/role-definitions/RoleFormDialog';
import * as roleQueries from '@/features/role-definitions/roleDefinitionsQueries';
import { AgentBindingDialog } from '@/features/model-registry/AgentBindingDialog';
import { ModelProfileFormDialog } from '@/features/model-registry/ModelProfileFormDialog';
import * as registryQueries from '@/features/model-registry/modelRegistryQueries';
import { AuthContext, type AuthContextValue } from '@/lib/auth/AuthProvider';
import { ClientsProvider, idempotencyKey } from '@/lib/api/clients';
import { rolesOfGroups } from '@/lib/roles';
import {
  agentModelBindingFixture,
  fakeStudioClients,
  modelProfileFixture,
  profileTestResultFixture,
  roleFixture,
  tmfError,
  type FakeCall,
  type FakeClientOptions,
  type FakeClients,
} from './helpers';
import { renderStudioProviders, type StudioUser } from './studioRender';

type Role = IdentityComponents['schemas']['Role'];
type RoleCreate = IdentityComponents['schemas']['RoleCreate'];
type RoleUpdate = IdentityComponents['schemas']['RoleUpdate'];
type ModelProfile = ModelRegistryComponents['schemas']['ModelProfile'];
type ModelProfileCreate = ModelRegistryComponents['schemas']['ModelProfileCreate'];
type ModelProfileUpdate = ModelRegistryComponents['schemas']['ModelProfileUpdate'];
type ModelProfileTestResult = ModelRegistryComponents['schemas']['ModelProfileTestResult'];
type AgentModelBinding = ModelRegistryComponents['schemas']['AgentModelBinding'];
type AgentModelBindingCreate = ModelRegistryComponents['schemas']['AgentModelBindingCreate'];
type AgentModelBindingUpdate = ModelRegistryComponents['schemas']['AgentModelBindingUpdate'];

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const ADMIN_USER: StudioUser = { sub: 'admin-1', groups: ['admin'], email: 'admin@galaxy.test' };

/* -------------------------------------------------------------------------- */
/* Hook harness                                                               */
/* -------------------------------------------------------------------------- */

interface HookHarness {
  fake: FakeClients;
  queryClient: QueryClient;
  wrapper: ({ children }: { children: ReactNode }) => ReactNode;
}

/** Provider stack for hook tests: auth context, TanStack Query, fake clients. */
function hookHarness(clients: FakeClientOptions = {}): HookHarness {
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
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(
      AuthContext.Provider,
      { value: authValue },
      createElement(
        QueryClientProvider,
        { client: queryClient },
        createElement(ClientsProvider, { clients: fake.clients, children }),
      ),
    );
  return { fake, queryClient, wrapper };
}

interface ObservedQueryOptions {
  readonly staleTime?: number | 'static';
  readonly refetchOnMount?: boolean | 'always';
  readonly refetchInterval?: unknown;
}

function observedOptions(queryClient: QueryClient, queryKey: readonly unknown[]): ObservedQueryOptions {
  const query = queryClient.getQueryCache().find({ queryKey });
  return (query?.options ?? {}) as unknown as ObservedQueryOptions;
}

function callsOf(calls: FakeCall[], method: FakeCall['method'], path: string): FakeCall[] {
  return calls.filter((call) => call.method === method && call.path === path);
}

/** The recorded Idempotency-Key header of a call (fails loudly when absent). */
function keyOf(call: FakeCall): string {
  const key = call.headers?.['Idempotency-Key'];
  if (!key) throw new Error(`No Idempotency-Key header recorded on ${call.method} ${call.path}`);
  return key;
}

/* -------------------------------------------------------------------------- */
/* Dialog harnesses (stateful open/reopen, no JSX in a .ts file)              */
/* -------------------------------------------------------------------------- */

interface RoleDialogHarnessProps {
  role?: Role;
}

function RoleDialogHarness({ role }: RoleDialogHarnessProps) {
  const [open, setOpen] = useState(true);
  return createElement(
    'div',
    null,
    createElement(RoleFormDialog, { open, onOpenChange: setOpen, role }),
    createElement(
      'button',
      { type: 'button', 'data-testid': 'harness-reopen', onClick: () => setOpen(true) },
      'Reopen',
    ),
  );
}

interface ProfileDialogHarnessProps {
  profile?: ModelProfile;
  profiles: readonly ModelProfile[];
}

function ProfileDialogHarness({ profile, profiles }: ProfileDialogHarnessProps) {
  const [open, setOpen] = useState(true);
  return createElement(
    'div',
    null,
    createElement(ModelProfileFormDialog, { open, onOpenChange: setOpen, profile, profiles }),
    createElement(
      'button',
      { type: 'button', 'data-testid': 'harness-reopen', onClick: () => setOpen(true) },
      'Reopen',
    ),
  );
}

interface BindingDialogHarnessProps {
  binding?: AgentModelBinding;
  profiles: readonly ModelProfile[];
}

function BindingDialogHarness({ binding, profiles }: BindingDialogHarnessProps) {
  const [open, setOpen] = useState(true);
  return createElement(
    'div',
    null,
    createElement(AgentBindingDialog, { open, onOpenChange: setOpen, binding, profiles }),
    createElement(
      'button',
      { type: 'button', 'data-testid': 'harness-reopen', onClick: () => setOpen(true) },
      'Reopen',
    ),
  );
}

function renderAdminDialog(ui: ReactNode, clients: FakeClientOptions) {
  return renderStudioProviders(ui, { user: ADMIN_USER, clients, endpoint: null });
}

/* -------------------------------------------------------------------------- */
/* Fixtures                                                                   */
/* -------------------------------------------------------------------------- */

const PROFILE_SEED: ModelProfile[] = [
  modelProfileFixture({ name: 'reasoning' }),
  modelProfileFixture({ name: 'fast' }),
  modelProfileFixture({ name: 'slowpoke' }),
];

/** One extra active profile so a rebind can be edited after a failed save. */
const BENCHMARK_PROFILE: ModelProfile = modelProfileFixture({
  id: 'profile-benchmark',
  name: 'benchmark',
  state: 'active',
});

const NEW_PROFILE_BODY: ModelProfileCreate = {
  name: 'slowpoke',
  provider: 'vllm',
  baseUrl: 'https://vllm.example.test/v1',
  modelId: 'llama-3',
  authType: 'apiKey',
  secretReference: 'galaxy-model-slowpoke',
  timeoutSeconds: 90,
  maxTokens: 2048,
};

const ROLE_CREATE_BODY: RoleCreate = {
  name: 'billingClerk',
  description: 'Can read billing-bridge records.',
};

/** Fill the create-mode model profile form with every supplied value. */
async function fillNewProfileForm(
  user: ReturnType<typeof userEvent.setup>,
  dialog: HTMLElement,
  body: ModelProfileCreate,
) {
  await user.type(within(dialog).getByTestId('model-profile-form-name'), body.name);
  await user.type(within(dialog).getByTestId('model-profile-form-provider'), body.provider);
  await user.type(within(dialog).getByTestId('model-profile-form-base-url'), body.baseUrl);
  await user.type(within(dialog).getByTestId('model-profile-form-model-id'), body.modelId);
  await user.type(
    within(dialog).getByTestId('model-profile-form-secret-reference'),
    body.secretReference,
  );
  await user.type(
    within(dialog).getByTestId('model-profile-form-timeout'),
    String(body.timeoutSeconds ?? ''),
  );
  await user.type(
    within(dialog).getByTestId('model-profile-form-max-tokens'),
    String(body.maxTokens ?? ''),
  );
  if (body.fallbackProfileName) {
    await user.selectOptions(within(dialog).getByTestId('model-profile-form-fallback'), body.fallbackProfileName);
  }
}

/** Model-registry audit-style failure fixture used by the dialog tests. */
const CREATED_ROLE = (create: RoleCreate, id: string): Role =>
  roleFixture({
    id,
    name: create.name,
    description: create.description ?? '',
    isSystem: false,
  });

/* -------------------------------------------------------------------------- */
/* (a) 503/network keeps the key; Retry re-sends the same body with that key  */
/* -------------------------------------------------------------------------- */

describe('studio__admin_commands__a_same_key_retry', () => {
  it('(a) role create: a 503 keeps the key and Retry re-sends the same POST /role body with that key; success clears the key', async () => {
    const user = userEvent.setup();
    const correlationId = 'corr-role-create-503';
    let attempts = 0;
    const clients: FakeClientOptions = {
      POST: async (path, body) => {
        if (path !== '/role') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'Role creation is temporarily unavailable.', correlationId);
        }
        return { data: CREATED_ROLE(body as RoleCreate, 'r-billingClerk') };
      },
    };
    const rendered = renderAdminDialog(createElement(RoleDialogHarness, {}), clients);
    const dialog = await screen.findByTestId('role-form-dialog');
    await user.type(within(dialog).getByTestId('role-form-name'), ROLE_CREATE_BODY.name);
    await user.type(
      within(dialog).getByTestId('role-form-description'),
      ROLE_CREATE_BODY.description ?? '',
    );
    await user.click(within(dialog).getByTestId('role-form-save'));

    const errorState = await screen.findByTestId('role-form-error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(correlationId);
    expect(within(errorState).getByText('Role creation is temporarily unavailable.')).toBeInTheDocument();
    expect(within(dialog).getByTestId('role-form-name')).toHaveValue('billingClerk');

    const failed = callsOf(rendered.calls, 'POST', '/role');
    expect(failed).toHaveLength(1);
    expect(keyOf(failed[0])).toMatch(UUID_RE);
    const firstKey = keyOf(failed[0]);

    await user.click(within(errorState).getByTestId('error-retry'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/role')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'POST', '/role');
    expect(keyOf(second)).toBe(firstKey);
    expect(second.body).toEqual(first.body);
    expect(second.body).toEqual(ROLE_CREATE_BODY);
    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());

    // success cleared the pending key: a new submission mints a new key.
    await user.click(screen.getByTestId('harness-reopen'));
    const reopened = await screen.findByTestId('role-form-dialog');
    await user.type(within(reopened).getByTestId('role-form-name'), ROLE_CREATE_BODY.name);
    await user.type(
      within(reopened).getByTestId('role-form-description'),
      ROLE_CREATE_BODY.description ?? '',
    );
    await user.click(within(reopened).getByTestId('role-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/role')).toHaveLength(3));
    const all = callsOf(rendered.calls, 'POST', '/role');
    expect(keyOf(all[2])).toMatch(UUID_RE);
    expect(keyOf(all[2])).not.toBe(firstKey);
  });

  it('(a) role update: a 503 keeps the key and Retry re-sends the same merge-patch PATCH body with that key; success clears the key', async () => {
    const user = userEvent.setup();
    const role = roleFixture({ id: 'r-billing', name: 'billingClerk' });
    const correlationId = 'corr-role-update-503';
    let attempts = 0;
    const clients: FakeClientOptions = {
      PATCH: async (path, body) => {
        if (path !== '/role/{id}') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'Role update is temporarily unavailable.', correlationId);
        }
        return { data: { ...role, ...(body as RoleUpdate) } };
      },
    };
    const rendered = renderAdminDialog(createElement(RoleDialogHarness, { role }), clients);
    const dialog = await screen.findByTestId('role-form-dialog');
    const descriptionInput = within(dialog).getByTestId('role-form-description');
    expect(descriptionInput).toHaveValue(role.description ?? '');
    await user.clear(descriptionInput);
    await user.type(descriptionInput, 'Can read billing-bridge and inventory records.');
    await user.click(within(dialog).getByTestId('role-form-save'));

    const errorState = await screen.findByTestId('role-form-error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(correlationId);
    expect(within(dialog).getByTestId('role-form-description')).toHaveValue(
      'Can read billing-bridge and inventory records.',
    );

    const failed = callsOf(rendered.calls, 'PATCH', '/role/{id}');
    expect(failed).toHaveLength(1);
    expect(keyOf(failed[0])).toMatch(UUID_RE);
    expect(failed[0].pathParams).toEqual({ id: 'r-billing' });
    expect(failed[0].headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(failed[0].body).toEqual({ description: 'Can read billing-bridge and inventory records.' });
    const firstKey = keyOf(failed[0]);

    await user.click(within(errorState).getByTestId('error-retry'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/role/{id}')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'PATCH', '/role/{id}');
    expect(keyOf(second)).toBe(firstKey);
    expect(second.body).toEqual(first.body);
    expect(second.pathParams).toEqual({ id: 'r-billing' });
    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());

    // success cleared the pending key: the next submission mints a new key.
    await user.click(screen.getByTestId('harness-reopen'));
    const reopened = await screen.findByTestId('role-form-dialog');
    const reopenedDescription = within(reopened).getByTestId('role-form-description');
    expect(reopenedDescription).toHaveValue(role.description ?? '');
    await user.clear(reopenedDescription);
    await user.type(reopenedDescription, 'Can read billing-bridge records only.');
    await user.click(within(reopened).getByTestId('role-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/role/{id}')).toHaveLength(3));
    const all = callsOf(rendered.calls, 'PATCH', '/role/{id}');
    expect(keyOf(all[2])).toMatch(UUID_RE);
    expect(keyOf(all[2])).not.toBe(firstKey);
    expect(all[2].body).toEqual({ description: 'Can read billing-bridge records only.' });
  });

  it('(a) role create: a network failure keeps the key and Retry re-sends the same body', async () => {
    const user = userEvent.setup();
    let attempts = 0;
    const clients: FakeClientOptions = {
      POST: async (path, body) => {
        if (path !== '/role') return { data: {} };
        attempts += 1;
        if (attempts === 1) throw new TypeError('Failed to fetch');
        return { data: CREATED_ROLE(body as RoleCreate, 'r-billingClerk') };
      },
    };
    const rendered = renderAdminDialog(createElement(RoleDialogHarness, {}), clients);
    const dialog = await screen.findByTestId('role-form-dialog');
    await user.type(within(dialog).getByTestId('role-form-name'), ROLE_CREATE_BODY.name);
    await user.click(within(dialog).getByTestId('role-form-save'));

    const errorState = await screen.findByTestId('role-form-error-state');
    expect(within(errorState).queryByTestId('error-correlation-id')).not.toBeInTheDocument();
    expect(within(errorState).getByText('Failed to fetch')).toBeInTheDocument();
    const failed = callsOf(rendered.calls, 'POST', '/role');
    expect(failed).toHaveLength(1);
    const firstKey = keyOf(failed[0]);
    expect(firstKey).toMatch(UUID_RE);

    await user.click(within(errorState).getByTestId('error-retry'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/role')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'POST', '/role');
    expect(keyOf(second)).toBe(firstKey);
    expect(second.body).toEqual(first.body);
    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
  });

  it('(a) model profile create: a 503 keeps the key and Retry re-sends the same POST /modelProfile body; success clears the key', async () => {
    const user = userEvent.setup();
    const correlationId = 'corr-profile-create-503';
    let attempts = 0;
    const clients: FakeClientOptions = {
      POST: async (path) => {
        if (path !== '/modelProfile') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'The registry is temporarily unavailable.', correlationId);
        }
        return { data: modelProfileFixture({ id: 'profile-slowpoke', name: 'slowpoke', state: 'active' }) };
      },
    };
    const profiles = PROFILE_SEED.filter((profile) => profile.name !== 'slowpoke');
    const rendered = renderAdminDialog(
      createElement(ProfileDialogHarness, { profiles }),
      clients,
    );
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await fillNewProfileForm(user, dialog, NEW_PROFILE_BODY);
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    const errorState = await screen.findByTestId('model-profile-form-error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(correlationId);
    expect(within(errorState).getByText('The registry is temporarily unavailable.')).toBeInTheDocument();
    expect(within(dialog).getByTestId('model-profile-form-name')).toHaveValue('slowpoke');

    const failed = callsOf(rendered.calls, 'POST', '/modelProfile');
    expect(failed).toHaveLength(1);
    expect(keyOf(failed[0])).toMatch(UUID_RE);
    expect(failed[0].body).toEqual(NEW_PROFILE_BODY);
    const firstKey = keyOf(failed[0]);

    await user.click(within(errorState).getByTestId('error-retry'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'POST', '/modelProfile');
    expect(keyOf(second)).toBe(firstKey);
    expect(second.body).toEqual(first.body);
    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());

    // success cleared the pending key: the next submission mints a new key.
    await user.click(screen.getByTestId('harness-reopen'));
    const reopened = await screen.findByTestId('model-profile-form-dialog');
    await fillNewProfileForm(user, reopened, NEW_PROFILE_BODY);
    await user.click(within(reopened).getByTestId('model-profile-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(3));
    const all = callsOf(rendered.calls, 'POST', '/modelProfile');
    expect(keyOf(all[2])).toMatch(UUID_RE);
    expect(keyOf(all[2])).not.toBe(firstKey);
  });

  it('(a) model profile update: a 503 keeps the key and Retry re-sends the same PATCH /modelProfile/{id} body; success clears the key', async () => {
    const user = userEvent.setup();
    const fast = modelProfileFixture({ name: 'fast' });
    const correlationId = 'corr-profile-update-503';
    let attempts = 0;
    const clients: FakeClientOptions = {
      PATCH: async (path, body) => {
        if (path !== '/modelProfile/{id}') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'The registry is temporarily unavailable.', correlationId);
        }
        return { data: { ...fast, ...(body as ModelProfileUpdate) } };
      },
    };
    const rendered = renderAdminDialog(
      createElement(ProfileDialogHarness, { profile: fast, profiles: PROFILE_SEED }),
      clients,
    );
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    const modelIdInput = within(dialog).getByTestId('model-profile-form-model-id');
    expect(modelIdInput).toHaveValue('claude-3-5-haiku-20241022');
    await user.clear(modelIdInput);
    await user.type(modelIdInput, 'claude-3-5-sonnet-20241022');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    const errorState = await screen.findByTestId('model-profile-form-error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(correlationId);
    expect(within(dialog).getByTestId('model-profile-form-model-id')).toHaveValue(
      'claude-3-5-sonnet-20241022',
    );

    const failed = callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}');
    expect(failed).toHaveLength(1);
    expect(keyOf(failed[0])).toMatch(UUID_RE);
    expect(failed[0].pathParams).toEqual({ id: fast.id });
    expect(failed[0].headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(failed[0].body).toEqual({ modelId: 'claude-3-5-sonnet-20241022' });
    const firstKey = keyOf(failed[0]);

    await user.click(within(errorState).getByTestId('error-retry'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}');
    expect(keyOf(second)).toBe(firstKey);
    expect(second.body).toEqual(first.body);
    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());

    // success cleared the pending key: the next submission mints a new key.
    await user.click(screen.getByTestId('harness-reopen'));
    const reopened = await screen.findByTestId('model-profile-form-dialog');
    const reopenedModelId = within(reopened).getByTestId('model-profile-form-model-id');
    expect(reopenedModelId).toHaveValue('claude-3-5-haiku-20241022');
    await user.clear(reopenedModelId);
    await user.type(reopenedModelId, 'claude-3-5-sonnet-20241022');
    await user.click(within(reopened).getByTestId('model-profile-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}')).toHaveLength(3));
    const all = callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}');
    expect(keyOf(all[2])).toMatch(UUID_RE);
    expect(keyOf(all[2])).not.toBe(firstKey);
  });

  it('(a) agent bind: a 503 keeps the key and Retry re-sends the same POST /agentModelBinding body; success clears the key', async () => {
    const user = userEvent.setup();
    const correlationId = 'corr-bind-503';
    let attempts = 0;
    const clients: FakeClientOptions = {
      POST: async (path, body) => {
        if (path !== '/agentModelBinding') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'The registry is temporarily unavailable.', correlationId);
        }
        const create = body as AgentModelBindingCreate;
        return {
          data: agentModelBindingFixture({
            id: `binding-${create.agent}`,
            agent: create.agent,
            profileName: create.profileName,
          }),
        };
      },
    };
    const rendered = renderAdminDialog(
      createElement(BindingDialogHarness, { profiles: PROFILE_SEED }),
      clients,
    );
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.type(within(dialog).getByTestId('agent-binding-form-agent'), 'catalog-design');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'reasoning');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    const errorState = await screen.findByTestId('agent-binding-form-error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(correlationId);
    expect(within(dialog).getByTestId('agent-binding-form-agent')).toHaveValue('catalog-design');

    const failed = callsOf(rendered.calls, 'POST', '/agentModelBinding');
    expect(failed).toHaveLength(1);
    expect(keyOf(failed[0])).toMatch(UUID_RE);
    expect(failed[0].body).toEqual({ agent: 'catalog-design', profileName: 'reasoning' });
    const firstKey = keyOf(failed[0]);

    await user.click(within(errorState).getByTestId('error-retry'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/agentModelBinding')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'POST', '/agentModelBinding');
    expect(keyOf(second)).toBe(firstKey);
    expect(second.body).toEqual(first.body);
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());

    // success cleared the pending key: the next submission mints a new key.
    await user.click(screen.getByTestId('harness-reopen'));
    const reopened = await screen.findByTestId('agent-binding-form-dialog');
    await user.type(within(reopened).getByTestId('agent-binding-form-agent'), 'catalog-design');
    await user.selectOptions(within(reopened).getByTestId('agent-binding-form-profile'), 'reasoning');
    await user.click(within(reopened).getByTestId('agent-binding-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/agentModelBinding')).toHaveLength(3));
    const all = callsOf(rendered.calls, 'POST', '/agentModelBinding');
    expect(keyOf(all[2])).toMatch(UUID_RE);
    expect(keyOf(all[2])).not.toBe(firstKey);
  });

  it('(a) agent rebind: a 503 keeps the key and Retry re-sends the same PATCH /agentModelBinding/{id} body; success clears the key', async () => {
    const user = userEvent.setup();
    const binding = agentModelBindingFixture({
      id: 'binding-order-intake',
      agent: 'order-intake',
      profileName: 'reasoning',
    });
    const correlationId = 'corr-rebind-503';
    let attempts = 0;
    const clients: FakeClientOptions = {
      PATCH: async (path, body) => {
        if (path !== '/agentModelBinding/{id}') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'The registry is temporarily unavailable.', correlationId);
        }
        return { data: { ...binding, ...(body as AgentModelBindingUpdate) } };
      },
    };
    const rendered = renderAdminDialog(
      createElement(BindingDialogHarness, { binding, profiles: PROFILE_SEED }),
      clients,
    );
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    const errorState = await screen.findByTestId('agent-binding-form-error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(correlationId);

    const failed = callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}');
    expect(failed).toHaveLength(1);
    expect(keyOf(failed[0])).toMatch(UUID_RE);
    expect(failed[0].pathParams).toEqual({ id: 'binding-order-intake' });
    expect(failed[0].headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(failed[0].body).toEqual({ profileName: 'fast' });
    const firstKey = keyOf(failed[0]);

    await user.click(within(errorState).getByTestId('error-retry'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}');
    expect(keyOf(second)).toBe(firstKey);
    expect(second.body).toEqual(first.body);
    expect(second.pathParams).toEqual({ id: 'binding-order-intake' });
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());

    // success cleared the pending key: the next submission mints a new key.
    await user.click(screen.getByTestId('harness-reopen'));
    const reopened = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(reopened).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(reopened).getByTestId('agent-binding-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(3));
    const all = callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}');
    expect(keyOf(all[2])).toMatch(UUID_RE);
    expect(keyOf(all[2])).not.toBe(firstKey);
  });

  it('(a) each command hook sends one request carrying a freshly minted UUID Idempotency-Key per submission', async () => {
    const { fake, wrapper } = hookHarness({
      POST: async () => ({ data: {} }),
      PATCH: async () => ({ data: {} }),
    });
    const { result: createRole } = renderHook(() => roleQueries.useCreateRole(), { wrapper });
    const { result: updateRole } = renderHook(() => roleQueries.useUpdateRole(), { wrapper });
    const { result: createProfile } = renderHook(() => registryQueries.useCreateModelProfile(), { wrapper });
    const { result: updateProfile } = renderHook(() => registryQueries.useUpdateModelProfile(), { wrapper });
    const { result: activate } = renderHook(() => registryQueries.useActivateModelProfile(), { wrapper });
    const { result: deactivate } = renderHook(() => registryQueries.useDeactivateModelProfile(), { wrapper });
    const { result: createBinding } = renderHook(() => registryQueries.useCreateAgentBinding(), { wrapper });
    const { result: rebind } = renderHook(() => registryQueries.useRebindAgent(), { wrapper });

    await act(async () => {
      await createRole.current.mutateAsync({ body: ROLE_CREATE_BODY });
    });
    await act(async () => {
      await updateRole.current.mutateAsync({ id: 'r-billing', patch: { description: 'Updated.' } });
    });
    await act(async () => {
      await createProfile.current.mutateAsync({ body: NEW_PROFILE_BODY });
    });
    await act(async () => {
      await updateProfile.current.mutateAsync({ id: 'p-fast', patch: { modelId: 'new-model' } });
    });
    await act(async () => {
      await activate.current.mutateAsync({ id: 'p-fast' });
    });
    await act(async () => {
      await deactivate.current.mutateAsync({ id: 'p-fast' });
    });
    await act(async () => {
      await createBinding.current.mutateAsync({ body: { agent: 'catalog-design', profileName: 'reasoning' } });
    });
    await act(async () => {
      await rebind.current.mutateAsync({ id: 'binding-order-intake', patch: { profileName: 'fast' } });
    });

    const expectedPaths = [
      '/role',
      '/role/{id}',
      '/modelProfile',
      '/modelProfile/{id}',
      '/modelProfile/{id}/activate',
      '/modelProfile/{id}/deactivate',
      '/agentModelBinding',
      '/agentModelBinding/{id}',
    ];
    expect(fake.calls.map((call) => call.path)).toEqual(expectedPaths);
    const keys = fake.calls.map((call) => keyOf(call));
    expect(keys).toHaveLength(8);
    for (const key of keys) expect(key).toMatch(UUID_RE);
    // one freshly minted key per submission; no two submissions share a key.
    expect(new Set(keys).size).toBe(8);
  });

  it('(a) a duplicate submission with the same key re-sends that key and returns the original result', async () => {
    const stored = new Map<string, AgentModelBinding>();
    const { fake, wrapper } = hookHarness({
      POST: async (path, body, headers) => {
        if (path !== '/agentModelBinding') return { data: {} };
        const key = headers?.['Idempotency-Key'] ?? '';
        const existing = stored.get(key);
        if (existing) return { data: existing };
        const create = body as AgentModelBindingCreate;
        const created = agentModelBindingFixture({
          id: `binding-${create.agent}`,
          agent: create.agent,
          profileName: create.profileName,
        });
        stored.set(key, created);
        return { data: created };
      },
    });
    const { result } = renderHook(() => registryQueries.useCreateAgentBinding(), { wrapper });
    const body: AgentModelBindingCreate = { agent: 'catalog-design', profileName: 'reasoning' };
    let first: AgentModelBinding | undefined;
    let second: AgentModelBinding | undefined;
    await act(async () => {
      first = await result.current.mutateAsync({ body, idempotencyKey: 'key-bind-duplicate' });
    });
    await act(async () => {
      second = await result.current.mutateAsync({ body, idempotencyKey: 'key-bind-duplicate' });
    });

    const calls = callsOf(fake.calls, 'POST', '/agentModelBinding');
    expect(calls).toHaveLength(2);
    expect(calls.every((call) => keyOf(call) === 'key-bind-duplicate')).toBe(true);
    expect(second).toEqual(first);
    expect(second?.agent).toBe('catalog-design');
    expect(second?.profileName).toBe('reasoning');
    // the duplicate submission applied the change once.
    expect(stored.size).toBe(1);
  });
});

/* -------------------------------------------------------------------------- */
/* (b) editing a field after a failed save clears the pending submission      */
/* -------------------------------------------------------------------------- */

describe('studio__admin_commands__b_edit_clears_pending_key', () => {
  it('(b) role create: editing a field after a 503 clears the pending key so the next save mints a new key', async () => {
    const user = userEvent.setup();
    let attempts = 0;
    const clients: FakeClientOptions = {
      POST: async (path, body) => {
        if (path !== '/role') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'Role creation is temporarily unavailable.', 'corr-edit-503');
        }
        return { data: CREATED_ROLE(body as RoleCreate, 'r-billingClerk2') };
      },
    };
    const rendered = renderAdminDialog(createElement(RoleDialogHarness, {}), clients);
    const dialog = await screen.findByTestId('role-form-dialog');
    await user.type(within(dialog).getByTestId('role-form-name'), 'billingClerk');
    await user.type(within(dialog).getByTestId('role-form-description'), 'First description.');
    await user.click(within(dialog).getByTestId('role-form-save'));

    await screen.findByTestId('role-form-error-state');
    const afterFailure = callsOf(rendered.calls, 'POST', '/role');
    expect(afterFailure).toHaveLength(1);
    const firstKey = keyOf(afterFailure[0]);

    // Editing a field clears the pending submission and its feedback.
    await user.type(within(dialog).getByTestId('role-form-name'), '2');
    expect(screen.queryByTestId('role-form-error-state')).not.toBeInTheDocument();
    await user.click(within(dialog).getByTestId('role-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/role')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'POST', '/role');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect(first.body).toEqual({ name: 'billingClerk', description: 'First description.' });
    expect(second.body).toEqual({ name: 'billingClerk2', description: 'First description.' });
    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
  });

  it('(b) role update: editing a field after a 503 clears the pending key so the next save mints a new key', async () => {
    const user = userEvent.setup();
    const role = roleFixture({ id: 'r-billing', name: 'billingClerk' });
    let attempts = 0;
    const clients: FakeClientOptions = {
      PATCH: async (path, body) => {
        if (path !== '/role/{id}') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'Role update is temporarily unavailable.', 'corr-edit-503');
        }
        return { data: { ...role, ...(body as RoleUpdate) } };
      },
    };
    const rendered = renderAdminDialog(createElement(RoleDialogHarness, { role }), clients);
    const dialog = await screen.findByTestId('role-form-dialog');
    const descriptionInput = within(dialog).getByTestId('role-form-description');
    await user.clear(descriptionInput);
    await user.type(descriptionInput, 'First change.');
    await user.click(within(dialog).getByTestId('role-form-save'));

    await screen.findByTestId('role-form-error-state');
    const afterFailure = callsOf(rendered.calls, 'PATCH', '/role/{id}');
    expect(afterFailure).toHaveLength(1);
    const firstKey = keyOf(afterFailure[0]);

    await user.clear(within(dialog).getByTestId('role-form-description'));
    await user.type(within(dialog).getByTestId('role-form-description'), 'Second change.');
    expect(screen.queryByTestId('role-form-error-state')).not.toBeInTheDocument();
    await user.click(within(dialog).getByTestId('role-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/role/{id}')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'PATCH', '/role/{id}');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect(first.body).toEqual({ description: 'First change.' });
    expect(second.body).toEqual({ description: 'Second change.' });
    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
  });

  it('(b) model profile create: editing a field after a 503 clears the pending key so the next save mints a new key', async () => {
    const user = userEvent.setup();
    let attempts = 0;
    const clients: FakeClientOptions = {
      POST: async (path, body) => {
        if (path !== '/modelProfile') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'The registry is temporarily unavailable.', 'corr-edit-503');
        }
        const create = body as ModelProfileCreate;
        return { data: modelProfileFixture({ id: 'profile-slowpoke', name: create.name, state: 'active' }) };
      },
    };
    const profiles = PROFILE_SEED.filter((profile) => profile.name !== 'slowpoke');
    const rendered = renderAdminDialog(createElement(ProfileDialogHarness, { profiles }), clients);
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await fillNewProfileForm(user, dialog, NEW_PROFILE_BODY);
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    await screen.findByTestId('model-profile-form-error-state');
    const afterFailure = callsOf(rendered.calls, 'POST', '/modelProfile');
    expect(afterFailure).toHaveLength(1);
    const firstKey = keyOf(afterFailure[0]);

    await user.type(within(dialog).getByTestId('model-profile-form-provider'), '2');
    expect(screen.queryByTestId('model-profile-form-error-state')).not.toBeInTheDocument();
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'POST', '/modelProfile');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect((first.body as ModelProfileCreate).provider).toBe('vllm');
    expect((second.body as ModelProfileCreate).provider).toBe('vllm2');
    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());
  });

  it('(b) model profile update: editing a field after a 503 clears the pending key so the next save mints a new key', async () => {
    const user = userEvent.setup();
    const fast = modelProfileFixture({ name: 'fast' });
    let attempts = 0;
    const clients: FakeClientOptions = {
      PATCH: async (path, body) => {
        if (path !== '/modelProfile/{id}') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'The registry is temporarily unavailable.', 'corr-edit-503');
        }
        return { data: { ...fast, ...(body as ModelProfileUpdate) } };
      },
    };
    const rendered = renderAdminDialog(
      createElement(ProfileDialogHarness, { profile: fast, profiles: PROFILE_SEED }),
      clients,
    );
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    const modelIdInput = within(dialog).getByTestId('model-profile-form-model-id');
    await user.clear(modelIdInput);
    await user.type(modelIdInput, 'model-first');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    await screen.findByTestId('model-profile-form-error-state');
    const afterFailure = callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}');
    expect(afterFailure).toHaveLength(1);
    const firstKey = keyOf(afterFailure[0]);

    await user.clear(within(dialog).getByTestId('model-profile-form-model-id'));
    await user.type(within(dialog).getByTestId('model-profile-form-model-id'), 'model-second');
    expect(screen.queryByTestId('model-profile-form-error-state')).not.toBeInTheDocument();
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect(first.body).toEqual({ modelId: 'model-first' });
    expect(second.body).toEqual({ modelId: 'model-second' });
    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());
  });

  it('(b) agent bind: editing the agent after a 503 clears the pending key so the next save mints a new key', async () => {
    const user = userEvent.setup();
    let attempts = 0;
    const clients: FakeClientOptions = {
      POST: async (path, body) => {
        if (path !== '/agentModelBinding') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'The registry is temporarily unavailable.', 'corr-edit-503');
        }
        const create = body as AgentModelBindingCreate;
        return {
          data: agentModelBindingFixture({
            id: `binding-${create.agent}`,
            agent: create.agent,
            profileName: create.profileName,
          }),
        };
      },
    };
    const rendered = renderAdminDialog(
      createElement(BindingDialogHarness, { profiles: PROFILE_SEED }),
      clients,
    );
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.type(within(dialog).getByTestId('agent-binding-form-agent'), 'catalog-design');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'reasoning');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    await screen.findByTestId('agent-binding-form-error-state');
    const afterFailure = callsOf(rendered.calls, 'POST', '/agentModelBinding');
    expect(afterFailure).toHaveLength(1);
    const firstKey = keyOf(afterFailure[0]);

    await user.type(within(dialog).getByTestId('agent-binding-form-agent'), '-v2');
    expect(screen.queryByTestId('agent-binding-form-error-state')).not.toBeInTheDocument();
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/agentModelBinding')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'POST', '/agentModelBinding');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect(first.body).toEqual({ agent: 'catalog-design', profileName: 'reasoning' });
    expect(second.body).toEqual({ agent: 'catalog-design-v2', profileName: 'reasoning' });
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());
  });

  it('(b) agent rebind: choosing another profile after a 503 clears the pending key so the next save mints a new key', async () => {
    const user = userEvent.setup();
    const binding = agentModelBindingFixture({
      id: 'binding-order-intake',
      agent: 'order-intake',
      profileName: 'reasoning',
    });
    const profiles = [...PROFILE_SEED, BENCHMARK_PROFILE];
    let attempts = 0;
    const clients: FakeClientOptions = {
      PATCH: async (path, body) => {
        if (path !== '/agentModelBinding/{id}') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'The registry is temporarily unavailable.', 'corr-edit-503');
        }
        return { data: { ...binding, ...(body as AgentModelBindingUpdate) } };
      },
    };
    const rendered = renderAdminDialog(
      createElement(BindingDialogHarness, { binding, profiles }),
      clients,
    );
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    await screen.findByTestId('agent-binding-form-error-state');
    const afterFailure = callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}');
    expect(afterFailure).toHaveLength(1);
    const firstKey = keyOf(afterFailure[0]);

    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'benchmark');
    expect(screen.queryByTestId('agent-binding-form-error-state')).not.toBeInTheDocument();
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect(first.body).toEqual({ profileName: 'fast' });
    expect(second.body).toEqual({ profileName: 'benchmark' });
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());
  });
});

/* -------------------------------------------------------------------------- */
/* (c) success and 400/409 clear the key while 503/network keep it            */
/* -------------------------------------------------------------------------- */

describe('studio__admin_commands__c_success_and_refusal_clear_the_key', () => {
  it('(c) role create: a 409 refusal clears the pending key so the next Save mints a new key and refreshes the list', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'Conflict',
      message: 'A role named billingClerk already exists.',
      correlationId: 'corr-role-409',
    };
    let attempts = 0;
    const clients: FakeClientOptions = {
      POST: async (path, body) => {
        if (path !== '/role') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(409, server.reason, server.message, server.correlationId);
        }
        return { data: CREATED_ROLE(body as RoleCreate, 'r-billingClerk') };
      },
    };
    const rendered = renderAdminDialog(createElement(RoleDialogHarness, {}), clients);
    rendered.queryClient.setQueryData(adminQueryKeys.roles, [roleFixture({ id: 'r-admin', name: 'admin' })]);
    const dialog = await screen.findByTestId('role-form-dialog');
    await user.type(within(dialog).getByTestId('role-form-name'), ROLE_CREATE_BODY.name);
    await user.click(within(dialog).getByTestId('role-form-save'));

    const banner = await screen.findByTestId('role-form-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('role-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('role-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('role-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('role-form-error-state')).not.toBeInTheDocument();
    expect(within(dialog).getByTestId('role-form-name')).toHaveValue('billingClerk');

    const refused = callsOf(rendered.calls, 'POST', '/role');
    expect(refused).toHaveLength(1);
    const firstKey = keyOf(refused[0]);
    // onSettled invalidation refreshed the affected list after the refusal.
    await waitFor(() =>
      expect(rendered.queryClient.getQueryState(adminQueryKeys.roles)?.isInvalidated).toBe(true),
    );

    // the refusal cleared the pending key: Save again (unchanged body) mints a new key.
    await user.click(within(dialog).getByTestId('role-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/role')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'POST', '/role');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect(second.body).toEqual(first.body);
    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
  });

  it('(c) role update: a 400 refusal clears the pending key so the next Save mints a new key', async () => {
    const user = userEvent.setup();
    const role = roleFixture({ id: 'r-billing', name: 'billingClerk' });
    const server = {
      reason: 'InvalidInput',
      message: 'Role name is invalid.',
      correlationId: 'corr-role-400',
    };
    let attempts = 0;
    const clients: FakeClientOptions = {
      PATCH: async (path, body) => {
        if (path !== '/role/{id}') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(400, server.reason, server.message, server.correlationId);
        }
        return { data: { ...role, ...(body as RoleUpdate) } };
      },
    };
    const rendered = renderAdminDialog(createElement(RoleDialogHarness, { role }), clients);
    const dialog = await screen.findByTestId('role-form-dialog');
    const nameInput = within(dialog).getByTestId('role-form-name');
    await user.clear(nameInput);
    await user.type(nameInput, 'billingOfficer');
    await user.click(within(dialog).getByTestId('role-form-save'));

    const banner = await screen.findByTestId('role-form-error');
    expect(within(banner).getByTestId('role-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('role-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('role-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(dialog).getByTestId('role-form-name')).toHaveValue('billingOfficer');

    const refused = callsOf(rendered.calls, 'PATCH', '/role/{id}');
    expect(refused).toHaveLength(1);
    const firstKey = keyOf(refused[0]);

    await user.click(within(dialog).getByTestId('role-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/role/{id}')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'PATCH', '/role/{id}');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect(second.body).toEqual(first.body);
    expect(second.body).toEqual({ name: 'billingOfficer' });
    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
  });

  it('(c) model profile create: a 409 refusal clears the pending key so the next Save mints a new key and refreshes the list', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'Conflict',
      message: "Model profile 'slowpoke' already exists",
      correlationId: 'corr-profile-409',
    };
    let attempts = 0;
    const clients: FakeClientOptions = {
      POST: async (path) => {
        if (path !== '/modelProfile') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(409, server.reason, server.message, server.correlationId);
        }
        return { data: modelProfileFixture({ id: 'profile-slowpoke', name: 'slowpoke', state: 'active' }) };
      },
    };
    const profiles = PROFILE_SEED.filter((profile) => profile.name !== 'slowpoke');
    const rendered = renderAdminDialog(createElement(ProfileDialogHarness, { profiles }), clients);
    rendered.queryClient.setQueryData(adminQueryKeys.modelProfiles, PROFILE_SEED);
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await fillNewProfileForm(user, dialog, NEW_PROFILE_BODY);
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    const banner = await screen.findByTestId('model-profile-form-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('model-profile-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('model-profile-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('model-profile-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('model-profile-form-error-state')).not.toBeInTheDocument();

    const refused = callsOf(rendered.calls, 'POST', '/modelProfile');
    expect(refused).toHaveLength(1);
    const firstKey = keyOf(refused[0]);
    await waitFor(() =>
      expect(rendered.queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(true),
    );

    await user.click(within(dialog).getByTestId('model-profile-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/modelProfile')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'POST', '/modelProfile');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect(second.body).toEqual(first.body);
    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());
  });

  it('(c) model profile update: a 400 refusal clears the pending key so the next Save mints a new key', async () => {
    const user = userEvent.setup();
    const fast = modelProfileFixture({ name: 'fast' });
    const server = {
      reason: 'InvalidInput',
      message: 'modelId is invalid',
      correlationId: 'corr-profile-400',
    };
    let attempts = 0;
    const clients: FakeClientOptions = {
      PATCH: async (path, body) => {
        if (path !== '/modelProfile/{id}') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(400, server.reason, server.message, server.correlationId);
        }
        return { data: { ...fast, ...(body as ModelProfileUpdate) } };
      },
    };
    const rendered = renderAdminDialog(
      createElement(ProfileDialogHarness, { profile: fast, profiles: PROFILE_SEED }),
      clients,
    );
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    const modelIdInput = within(dialog).getByTestId('model-profile-form-model-id');
    await user.clear(modelIdInput);
    await user.type(modelIdInput, 'model-invalid');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    const banner = await screen.findByTestId('model-profile-form-error');
    expect(within(banner).getByTestId('model-profile-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('model-profile-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('model-profile-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(dialog).getByTestId('model-profile-form-model-id')).toHaveValue('model-invalid');

    const refused = callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}');
    expect(refused).toHaveLength(1);
    const firstKey = keyOf(refused[0]);

    await user.click(within(dialog).getByTestId('model-profile-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'PATCH', '/modelProfile/{id}');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect(second.body).toEqual(first.body);
    expect(second.body).toEqual({ modelId: 'model-invalid' });
    await waitFor(() => expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument());
  });

  it('(c) agent bind: a 409 refusal clears the pending key so the next Save mints a new key and refreshes the list', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'Conflict',
      message: 'Agent order-intake is already bound.',
      correlationId: 'corr-binding-409',
    };
    let attempts = 0;
    const clients: FakeClientOptions = {
      POST: async (path, body) => {
        if (path !== '/agentModelBinding') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(409, server.reason, server.message, server.correlationId);
        }
        const create = body as AgentModelBindingCreate;
        return {
          data: agentModelBindingFixture({
            id: `binding-${create.agent}`,
            agent: create.agent,
            profileName: create.profileName,
          }),
        };
      },
    };
    const rendered = renderAdminDialog(
      createElement(BindingDialogHarness, { profiles: PROFILE_SEED }),
      clients,
    );
    rendered.queryClient.setQueryData(adminQueryKeys.agentBindings, [agentModelBindingFixture()]);
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.type(within(dialog).getByTestId('agent-binding-form-agent'), 'order-intake');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'reasoning');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    const banner = await screen.findByTestId('agent-binding-form-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('agent-binding-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('agent-binding-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('agent-binding-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('agent-binding-form-error-state')).not.toBeInTheDocument();

    const refused = callsOf(rendered.calls, 'POST', '/agentModelBinding');
    expect(refused).toHaveLength(1);
    const firstKey = keyOf(refused[0]);
    await waitFor(() =>
      expect(rendered.queryClient.getQueryState(adminQueryKeys.agentBindings)?.isInvalidated).toBe(true),
    );

    await user.click(within(dialog).getByTestId('agent-binding-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/agentModelBinding')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'POST', '/agentModelBinding');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect(second.body).toEqual(first.body);
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());
  });

  it('(c) agent rebind: a 400 refusal clears the pending key so the next Save mints a new key', async () => {
    const user = userEvent.setup();
    const binding = agentModelBindingFixture({
      id: 'binding-order-intake',
      agent: 'order-intake',
      profileName: 'reasoning',
    });
    const server = {
      reason: 'InvalidInput',
      message: "profile 'fast' was not found",
      correlationId: 'corr-rebind-400',
    };
    let attempts = 0;
    const clients: FakeClientOptions = {
      PATCH: async (path, body) => {
        if (path !== '/agentModelBinding/{id}') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(400, server.reason, server.message, server.correlationId);
        }
        return { data: { ...binding, ...(body as AgentModelBindingUpdate) } };
      },
    };
    const rendered = renderAdminDialog(
      createElement(BindingDialogHarness, { binding, profiles: PROFILE_SEED }),
      clients,
    );
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    const banner = await screen.findByTestId('agent-binding-form-error');
    expect(within(banner).getByTestId('agent-binding-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('agent-binding-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('agent-binding-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(dialog).getByTestId('agent-binding-form-profile')).toHaveValue('fast');

    const refused = callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}');
    expect(refused).toHaveLength(1);
    const firstKey = keyOf(refused[0]);

    await user.click(within(dialog).getByTestId('agent-binding-form-save'));
    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(2));
    const [first, second] = callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}');
    expect(keyOf(second)).toMatch(UUID_RE);
    expect(keyOf(second)).not.toBe(firstKey);
    expect(second.body).toEqual(first.body);
    expect(second.body).toEqual({ profileName: 'fast' });
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());
  });
});

/* -------------------------------------------------------------------------- */
/* (d) the activate/deactivate key is keyed by profileId|action               */
/* -------------------------------------------------------------------------- */

/**
 * Models the activate/deactivate confirmation key area from the design table:
 * one `PendingCommand` key per `profileId|action`, re-used on retry, rotated
 * after success or a 400/409 refusal (the confirmation state itself lives in
 * the Model registry screen, task 2.3). The hooks are driven with this key.
 */
interface ConfirmationKeyArea {
  keyFor: (profileId: string, action: 'activate' | 'deactivate') => string;
  rotate: (profileId: string, action: 'activate' | 'deactivate') => void;
}

function createConfirmationKeyArea(): ConfirmationKeyArea {
  const keys = new Map<string, string>();
  const slotOf = (profileId: string, action: 'activate' | 'deactivate') => `${profileId}|${action}`;
  return {
    keyFor(profileId, action) {
      const slot = slotOf(profileId, action);
      const existing = keys.get(slot);
      if (existing) return existing;
      const minted = idempotencyKey();
      keys.set(slot, minted);
      return minted;
    },
    rotate(profileId, action) {
      keys.delete(slotOf(profileId, action));
    },
  };
}

describe('studio__admin_commands__d_activation_key_by_profile_and_action', () => {
  it('(d) profile activate: a 503 then the confirmation\'s same profileId|action key re-sends the same POST with that key', async () => {
    const areas = createConfirmationKeyArea();
    const correlationId = 'corr-activate-503';
    let attempts = 0;
    const { fake, queryClient, wrapper } = hookHarness({
      POST: async (path) => {
        if (path !== '/modelProfile/{id}/activate') return { data: {} };
        attempts += 1;
        if (attempts === 1) {
          return tmfError(503, 'ServiceUnavailable', 'The registry is temporarily unavailable.', correlationId);
        }
        return { data: modelProfileFixture({ name: 'fast' }) };
      },
    });
    queryClient.setQueryData(adminQueryKeys.modelProfiles, [modelProfileFixture({ name: 'fast' })]);
    const { result } = renderHook(() => registryQueries.useActivateModelProfile(), { wrapper });

    await act(async () => {
      await expect(
        result.current.mutateAsync({ id: 'p-fast', idempotencyKey: areas.keyFor('p-fast', 'activate') }),
      ).rejects.toThrow('The registry is temporarily unavailable.');
    });
    const firstKey = areas.keyFor('p-fast', 'activate');
    expect(firstKey).toMatch(UUID_RE);

    // the confirmation retries with the same profileId|action key.
    await act(async () => {
      await result.current.mutateAsync({ id: 'p-fast', idempotencyKey: areas.keyFor('p-fast', 'activate') });
    });

    const attemptsCalls = callsOf(fake.calls, 'POST', '/modelProfile/{id}/activate');
    expect(attemptsCalls).toHaveLength(2);
    expect(keyOf(attemptsCalls[0])).toBe(firstKey);
    expect(keyOf(attemptsCalls[1])).toBe(firstKey);
    expect(
      attemptsCalls.every(
        (call) => call.headers?.['Idempotency-Key'] === attemptsCalls[0].headers?.['Idempotency-Key'],
      ),
    ).toBe(true);
    expect(attemptsCalls[0].pathParams).toEqual({ id: 'p-fast' });
    expect(attemptsCalls[1].pathParams).toEqual({ id: 'p-fast' });
    expect(attemptsCalls[0].body).toBeUndefined();
    expect(attemptsCalls[1].body).toBeUndefined();
    // the key is scoped to this profileId|action slot only.
    expect(areas.keyFor('p-fast', 'activate')).toBe(firstKey);
    expect(areas.keyFor('p-fast', 'deactivate')).not.toBe(firstKey);
    expect(areas.keyFor('p-slowpoke', 'activate')).not.toBe(firstKey);
  });

  it('(d) profile deactivate: the key is keyed by profileId|action and distinct from the activate key', async () => {
    const areas = createConfirmationKeyArea();
    const { fake, wrapper } = hookHarness({
      POST: async (path) =>
        path === '/modelProfile/{id}/deactivate'
          ? { data: modelProfileFixture({ name: 'fast', state: 'inactive' }) }
          : { data: {} },
    });
    const { result } = renderHook(() => registryQueries.useDeactivateModelProfile(), { wrapper });
    const activateKey = areas.keyFor('p-fast', 'activate');
    const deactivateKey = areas.keyFor('p-fast', 'deactivate');
    expect(deactivateKey).not.toBe(activateKey);
    expect(deactivateKey).toMatch(UUID_RE);

    await act(async () => {
      await result.current.mutateAsync({ id: 'p-fast', idempotencyKey: deactivateKey });
    });

    const call = callsOf(fake.calls, 'POST', '/modelProfile/{id}/deactivate')[0];
    expect(keyOf(call)).toBe(deactivateKey);
    expect(keyOf(call)).not.toBe(activateKey);
    expect(call.pathParams).toEqual({ id: 'p-fast' });
    expect(call.body).toBeUndefined();
  });

  it('(d) profile activate: omitting the key makes the hook mint a fresh UUID per invocation, so the confirmation holds the retry key', async () => {
    const { fake, wrapper } = hookHarness({
      POST: async () => ({ data: modelProfileFixture({ name: 'fast' }) }),
    });
    const { result } = renderHook(() => registryQueries.useActivateModelProfile(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ id: 'p-fast' });
    });
    await act(async () => {
      await result.current.mutateAsync({ id: 'p-fast' });
    });
    const calls = callsOf(fake.calls, 'POST', '/modelProfile/{id}/activate');
    expect(calls).toHaveLength(2);
    for (const call of calls) expect(keyOf(call)).toMatch(UUID_RE);
    expect(keyOf(calls[1])).not.toBe(keyOf(calls[0]));
  });

  it('(c) profile activate: success clears the pending key so the next confirmation mints a new key', async () => {
    const areas = createConfirmationKeyArea();
    const { fake, wrapper } = hookHarness({
      POST: async () => ({ data: modelProfileFixture({ id: 'p-fast', name: 'fast', state: 'active' }) }),
    });
    const { result } = renderHook(() => registryQueries.useActivateModelProfile(), { wrapper });
    const firstKey = areas.keyFor('p-fast', 'activate');
    await act(async () => {
      await result.current.mutateAsync({ id: 'p-fast', idempotencyKey: firstKey });
    });

    // the confirmation settled successfully: its key is cleared/rotated.
    areas.rotate('p-fast', 'activate');
    const nextKey = areas.keyFor('p-fast', 'activate');
    expect(nextKey).toMatch(UUID_RE);
    expect(nextKey).not.toBe(firstKey);

    await act(async () => {
      await result.current.mutateAsync({ id: 'p-fast', idempotencyKey: nextKey });
    });
    const calls = callsOf(fake.calls, 'POST', '/modelProfile/{id}/activate');
    expect(calls).toHaveLength(2);
    expect(keyOf(calls[0])).toBe(firstKey);
    expect(keyOf(calls[1])).toBe(nextKey);
  });

  it('(c) profile activate: a 409 refusal rejects with the server error, clears the key and refreshes the list', async () => {
    const areas = createConfirmationKeyArea();
    const server = {
      reason: 'Conflict',
      message: 'Profile fast is already active.',
      correlationId: 'corr-activate-409',
    };
    const { fake, queryClient, wrapper } = hookHarness({
      POST: async (path) =>
        path === '/modelProfile/{id}/activate'
          ? tmfError(409, server.reason, server.message, server.correlationId)
          : { data: {} },
    });
    queryClient.setQueryData(adminQueryKeys.modelProfiles, [modelProfileFixture({ name: 'fast' })]);
    const { result } = renderHook(() => registryQueries.useActivateModelProfile(), { wrapper });
    const refusedKey = areas.keyFor('p-fast', 'activate');

    await act(async () => {
      await expect(
        result.current.mutateAsync({ id: 'p-fast', idempotencyKey: refusedKey }),
      ).rejects.toThrow(server.message);
    });

    const call = callsOf(fake.calls, 'POST', '/modelProfile/{id}/activate')[0];
    expect(keyOf(call)).toBe(refusedKey);
    expect(call.pathParams).toEqual({ id: 'p-fast' });
    // 400/409 clears the pending key: the confirmation rotates the slot.
    areas.rotate('p-fast', 'activate');
    const nextKey = areas.keyFor('p-fast', 'activate');
    expect(nextKey).not.toBe(refusedKey);
    // onSettled invalidation refreshed the profiles list after the refusal.
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(true);
  });
});

/* -------------------------------------------------------------------------- */
/* (e) the connectivity test sends no key and no body                         */
/* -------------------------------------------------------------------------- */

describe('studio__admin_commands__e_connectivity_test_no_key', () => {
  it('(e) the connectivity test POST /modelProfile/{id}/test carries no Idempotency-Key property and no body and invalidates nothing', async () => {
    const resultFixture: ModelProfileTestResult = profileTestResultFixture();
    const { fake, queryClient, wrapper } = hookHarness({
      POST: async (path) =>
        path === '/modelProfile/{id}/test' ? { data: resultFixture } : { data: {} },
    });
    queryClient.setQueryData(adminQueryKeys.modelProfiles, [modelProfileFixture({ name: 'fast' })]);
    const { result } = renderHook(() => registryQueries.useTestModelProfile(), { wrapper });
    let returned: ModelProfileTestResult | undefined;
    await act(async () => {
      returned = await result.current.mutateAsync({ id: 'p-fast' });
    });
    expect(returned?.status).toBe('healthy');

    const calls = callsOf(fake.calls, 'POST', '/modelProfile/{id}/test');
    expect(calls).toHaveLength(1);
    const call = calls[0];
    expect(call.pathParams).toEqual({ id: 'p-fast' });
    expect(call.headers ?? {}).not.toHaveProperty('Idempotency-Key');
    expect(call.body).toBeUndefined();
    expect(fake.calls).toHaveLength(1);
    // the read-only probe invalidates nothing.
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(false);
  });
});

/* -------------------------------------------------------------------------- */
/* (f) exactly one binding-change request per save                            */
/* -------------------------------------------------------------------------- */

describe('studio__admin_commands__f_one_binding_change_per_save', () => {
  it('(f) agent rebind: exactly one binding-change request is sent per save', async () => {
    const user = userEvent.setup();
    const binding = agentModelBindingFixture({
      id: 'binding-order-intake',
      agent: 'order-intake',
      profileName: 'reasoning',
    });
    const clients: FakeClientOptions = {
      PATCH: async () => ({ data: { ...binding, profileName: 'fast' } }),
    };
    const rendered = renderAdminDialog(
      createElement(BindingDialogHarness, { binding, profiles: PROFILE_SEED }),
      clients,
    );
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());

    const patchCalls = callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}');
    expect(patchCalls).toHaveLength(1);
    expect(callsOf(rendered.calls, 'POST', '/agentModelBinding')).toHaveLength(0);
    expect(rendered.calls).toHaveLength(1);
    expect(keyOf(patchCalls[0])).toMatch(UUID_RE);
    expect(patchCalls[0].pathParams).toEqual({ id: 'binding-order-intake' });
    expect(patchCalls[0].body).toEqual({ profileName: 'fast' });
  });

  it('(f) agent bind: exactly one binding-change request is sent per save', async () => {
    const user = userEvent.setup();
    const clients: FakeClientOptions = {
      POST: async (path, body) => {
        if (path !== '/agentModelBinding') return { data: {} };
        const create = body as AgentModelBindingCreate;
        return {
          data: agentModelBindingFixture({
            id: `binding-${create.agent}`,
            agent: create.agent,
            profileName: create.profileName,
          }),
        };
      },
    };
    const rendered = renderAdminDialog(
      createElement(BindingDialogHarness, { profiles: PROFILE_SEED }),
      clients,
    );
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.type(within(dialog).getByTestId('agent-binding-form-agent'), 'catalog-design');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'reasoning');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());

    const postCalls = callsOf(rendered.calls, 'POST', '/agentModelBinding');
    expect(postCalls).toHaveLength(1);
    expect(callsOf(rendered.calls, 'PATCH', '/agentModelBinding/{id}')).toHaveLength(0);
    expect(rendered.calls).toHaveLength(1);
    expect(keyOf(postCalls[0])).toMatch(UUID_RE);
    expect(postCalls[0].body).toEqual({ agent: 'catalog-design', profileName: 'reasoning' });
  });

  it('(f) closing the binding dialog without saving sends no request', async () => {
    const user = userEvent.setup();
    const binding = agentModelBindingFixture({
      id: 'binding-order-intake',
      agent: 'order-intake',
      profileName: 'reasoning',
    });
    const rendered = renderAdminDialog(
      createElement(BindingDialogHarness, { binding, profiles: PROFILE_SEED }),
      { PATCH: async () => ({ data: {} }) },
    );
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-cancel'));
    await waitFor(() => expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument());
    expect(rendered.calls).toHaveLength(0);
  });
});

/* -------------------------------------------------------------------------- */
/* (g) the three PATCH operations carry merge-patch Content-Type              */
/* -------------------------------------------------------------------------- */

describe('studio__admin_commands__g_patch_merge_patch_headers', () => {
  it('(g) useUpdateRole PATCHes with Content-Type application/merge-patch+json and the caller Idempotency-Key', async () => {
    const role = roleFixture({ id: 'r-billing', name: 'billingClerk' });
    const { fake, wrapper } = hookHarness({
      PATCH: async () => ({ data: role }),
    });
    const { result } = renderHook(() => roleQueries.useUpdateRole(), { wrapper });
    const patch: RoleUpdate = { description: 'Can read billing-bridge records.' };
    await act(async () => {
      await result.current.mutateAsync({ id: 'r-billing', patch, idempotencyKey: 'key-role-patch' });
    });
    const call = callsOf(fake.calls, 'PATCH', '/role/{id}')[0];
    expect(call.headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(call.headers?.['Idempotency-Key']).toBe('key-role-patch');
    expect(call.pathParams).toEqual({ id: 'r-billing' });
    expect(call.body).toEqual(patch);
  });

  it('(g) useUpdateModelProfile PATCHes with Content-Type application/merge-patch+json and the caller Idempotency-Key', async () => {
    const fast = modelProfileFixture({ name: 'fast' });
    const { fake, wrapper } = hookHarness({
      PATCH: async () => ({ data: fast }),
    });
    const { result } = renderHook(() => registryQueries.useUpdateModelProfile(), { wrapper });
    const patch: ModelProfileUpdate = { modelId: 'claude-3-5-sonnet-20241022' };
    await act(async () => {
      await result.current.mutateAsync({ id: fast.id, patch, idempotencyKey: 'key-profile-patch' });
    });
    const call = callsOf(fake.calls, 'PATCH', '/modelProfile/{id}')[0];
    expect(call.headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(call.headers?.['Idempotency-Key']).toBe('key-profile-patch');
    expect(call.pathParams).toEqual({ id: fast.id });
    expect(call.body).toEqual(patch);
  });

  it('(g) useRebindAgent PATCHes with Content-Type application/merge-patch+json and the caller Idempotency-Key', async () => {
    const binding = agentModelBindingFixture({
      id: 'binding-order-intake',
      agent: 'order-intake',
      profileName: 'reasoning',
    });
    const { fake, wrapper } = hookHarness({
      PATCH: async () => ({ data: { ...binding, profileName: 'fast' } }),
    });
    const { result } = renderHook(() => registryQueries.useRebindAgent(), { wrapper });
    const patch: AgentModelBindingUpdate = { profileName: 'fast' };
    await act(async () => {
      await result.current.mutateAsync({
        id: 'binding-order-intake',
        patch,
        idempotencyKey: 'key-rebind-patch',
      });
    });
    const call = callsOf(fake.calls, 'PATCH', '/agentModelBinding/{id}')[0];
    expect(call.headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(call.headers?.['Idempotency-Key']).toBe('key-rebind-patch');
    expect(call.pathParams).toEqual({ id: 'binding-order-intake' });
    expect(call.body).toEqual(patch);
  });
});

/* -------------------------------------------------------------------------- */
/* (h) keys are never persisted, rendered or logged                            */
/* -------------------------------------------------------------------------- */

/**
 * jsdom on Node 22 leaves `window.localStorage` / `sessionStorage` undefined;
 * install recording in-memory doubles so a key write would be observed and fail
 * the test instead of being silently swallowed.
 */
interface RecordingStorage {
  readonly writes: string[];
  readonly storage: Storage;
  readonly descriptor: PropertyDescriptor | undefined;
}

function installRecordingStorage(name: 'localStorage' | 'sessionStorage'): RecordingStorage {
  const store = new Map<string, string>();
  const writes: string[] = [];
  const storage = {
    get length() {
      return store.size;
    },
    clear() {
      store.clear();
    },
    getItem(key: string) {
      return store.has(key) ? (store.get(key) ?? null) : null;
    },
    setItem(key: string, value: string) {
      store.set(key, String(value));
      writes.push(`${name}.${key}`);
    },
    removeItem(key: string) {
      store.delete(key);
    },
    key(index: number) {
      return [...store.keys()][index] ?? null;
    },
  } as unknown as Storage;
  const descriptor = Object.getOwnPropertyDescriptor(window, name);
  Object.defineProperty(window, name, { value: storage, configurable: true, writable: true });
  return { writes, storage, descriptor };
}

function restoreRecordingStorage(
  name: 'localStorage' | 'sessionStorage',
  descriptor: PropertyDescriptor | undefined,
): void {
  Object.defineProperty(window, name, {
    value: descriptor?.value,
    configurable: true,
    writable: true,
  });
}

describe('studio__admin_commands__h_keys_never_persisted_or_logged', () => {
  it('(h) an Idempotency-Key is never persisted in browser storage, rendered or logged', async () => {
    const user = userEvent.setup();
    const clients: FakeClientOptions = {
      POST: async (path, body) => {
        if (path !== '/role') return { data: {} };
        return { data: CREATED_ROLE(body as RoleCreate, 'r-billingClerk') };
      },
    };
    const local = installRecordingStorage('localStorage');
    const session = installRecordingStorage('sessionStorage');
    const consoleSpies = (['log', 'info', 'warn', 'error', 'debug', 'trace'] as const).map((method) =>
      vi.spyOn(console, method).mockImplementation(() => undefined),
    );
    try {
      const rendered = renderAdminDialog(createElement(RoleDialogHarness, {}), clients);
      const dialog = await screen.findByTestId('role-form-dialog');
      await user.type(within(dialog).getByTestId('role-form-name'), ROLE_CREATE_BODY.name);
      await user.click(within(dialog).getByTestId('role-form-save'));
      await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());

      const post = callsOf(rendered.calls, 'POST', '/role')[0];
      const key = keyOf(post);
      expect(key).toMatch(UUID_RE);

      // not persisted in browser storage
      expect(local.writes).toEqual([]);
      expect(session.writes).toEqual([]);
      expect(local.storage.length).toBe(0);
      expect(session.storage.length).toBe(0);
      expect(local.storage.getItem(key)).toBeNull();
      expect(session.storage.getItem(key)).toBeNull();

      // not rendered as text anywhere on the document
      expect(document.body.textContent ?? '').not.toContain(key);

      // not logged
      for (const spy of consoleSpies) {
        for (const args of spy.mock.calls) {
          const serialized = args
            .map((arg) => (typeof arg === 'string' ? arg : JSON.stringify(arg ?? '')))
            .join(' ');
          expect(serialized).not.toContain(key);
        }
      }
    } finally {
      vi.restoreAllMocks();
      restoreRecordingStorage('localStorage', local.descriptor);
      restoreRecordingStorage('sessionStorage', session.descriptor);
    }
  });
});

/* -------------------------------------------------------------------------- */
/* (i) response guards and list query options                                 */
/* -------------------------------------------------------------------------- */

describe('studio__admin_commands__i_guards_and_list_options', () => {
  it('(i) useAdminRoles applies expectList (a non-JSON 200 throws) and uses staleTime 0 / refetchOnMount always with no refetchInterval', async () => {
    const { fake, queryClient, wrapper } = hookHarness({
      GET: async (path) =>
        path === '/role'
          ? { data: '<!doctype html><html><body>SPA fallback</body></html>' }
          : { data: [] },
    });
    const { result } = renderHook(() => roleQueries.useAdminRoles(), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
    expect(result.current.error?.message).toContain('identity-access role');
    expect(result.current.error?.message).toContain('unexpected response (not a JSON array)');
    expect(correlationIdOf(result.current.error)).toBeNull();

    const calls = callsOf(fake.calls, 'GET', '/role');
    expect(calls).toHaveLength(1);
    expect(calls[0].query).toEqual({ limit: 200 });

    const options = observedOptions(queryClient, adminQueryKeys.roles);
    expect(options.staleTime).toBe(0);
    expect(options.refetchOnMount).toBe('always');
    expect(options.refetchInterval).toBeUndefined();
  });

  it('(i) useModelProfiles applies expectList (a non-JSON 200 throws) and uses staleTime 0 / refetchOnMount always with no refetchInterval', async () => {
    const { fake, queryClient, wrapper } = hookHarness({
      GET: async () => ({ data: '<!doctype html><html><body>SPA fallback</body></html>' }),
    });
    const { result } = renderHook(() => registryQueries.useModelProfiles(), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
    expect(result.current.error?.message).toContain('model-registry modelProfile');
    expect(result.current.error?.message).toContain('unexpected response (not a JSON array)');
    expect(correlationIdOf(result.current.error)).toBeNull();

    const calls = callsOf(fake.calls, 'GET', '/modelProfile');
    expect(calls).toHaveLength(1);
    expect(calls[0].query).toEqual({ limit: 200 });

    const options = observedOptions(queryClient, adminQueryKeys.modelProfiles);
    expect(options.staleTime).toBe(0);
    expect(options.refetchOnMount).toBe('always');
    expect(options.refetchInterval).toBeUndefined();
  });

  it('(i) useAgentBindings applies expectList (a non-JSON 200 throws) and uses staleTime 0 / refetchOnMount always with no refetchInterval', async () => {
    const { fake, queryClient, wrapper } = hookHarness({
      GET: async () => ({ data: '<!doctype html><html><body>SPA fallback</body></html>' }),
    });
    const { result } = renderHook(() => registryQueries.useAgentBindings(), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
    expect(result.current.error?.message).toContain('model-registry agentModelBinding');
    expect(result.current.error?.message).toContain('unexpected response (not a JSON array)');
    expect(correlationIdOf(result.current.error)).toBeNull();

    const calls = callsOf(fake.calls, 'GET', '/agentModelBinding');
    expect(calls).toHaveLength(1);
    expect(calls[0].query).toEqual({ limit: 200 });

    const options = observedOptions(queryClient, adminQueryKeys.agentBindings);
    expect(options.staleTime).toBe(0);
    expect(options.refetchOnMount).toBe('always');
    expect(options.refetchInterval).toBeUndefined();
  });

  it('(i) the expectRecord guard rejects a non-JSON 200 and returns a JSON record', () => {
    const cases: unknown[] = [
      '<!doctype html><html><body>SPA fallback</body></html>',
      null,
      [{ id: 'e-2' }],
      { href: '/tmf-api/identityAccessManagement/v1/auditEntry/e-2' },
      { id: 7 },
    ];
    for (const data of cases) {
      let thrown: unknown;
      try {
        expectRecord(data, 'identity-access auditEntry');
      } catch (error) {
        thrown = error;
      }
      expect(thrown).toBeInstanceOf(Error);
      expect((thrown as Error).message).toContain('identity-access auditEntry');
      expect((thrown as Error).message).toContain('unexpected response (not a JSON object)');
      expect(correlationIdOf(thrown)).toBeNull();
    }
    const record = { id: 'e-2', action: 'role.create' };
    expect(expectRecord<{ id: string; action: string }>(record, 'identity-access auditEntry')).toBe(
      record,
    );
  });
});

/* -------------------------------------------------------------------------- */
/* (j) each mutation invalidates its keys in onSettled                        */
/* -------------------------------------------------------------------------- */

describe('studio__admin_commands__j_onsettled_invalidation', () => {
  it('(j) useCreateRole invalidates adminQueryKeys.roles in onSettled on a 409 refusal', async () => {
    const { queryClient, wrapper } = hookHarness({
      POST: async () => tmfError(409, 'Conflict', 'A role named billingClerk already exists.', 'corr-2'),
    });
    queryClient.setQueryData(adminQueryKeys.roles, [roleFixture({ id: 'r-admin', name: 'admin' })]);
    const { result } = renderHook(() => roleQueries.useCreateRole(), { wrapper });
    await act(async () => {
      await expect(
        result.current.mutateAsync({ body: ROLE_CREATE_BODY, idempotencyKey: 'key-conflict' }),
      ).rejects.toThrow('A role named billingClerk already exists.');
    });
    expect(queryClient.getQueryState(adminQueryKeys.roles)?.isInvalidated).toBe(true);
  });

  it('(j) useUpdateRole invalidates adminQueryKeys.roles in onSettled on a 400 refusal', async () => {
    const { queryClient, wrapper } = hookHarness({
      PATCH: async () => tmfError(400, 'InvalidInput', 'Role name is invalid.', 'corr-3'),
    });
    queryClient.setQueryData(adminQueryKeys.roles, [roleFixture({ id: 'r-billing', name: 'billingClerk' })]);
    const { result } = renderHook(() => roleQueries.useUpdateRole(), { wrapper });
    await act(async () => {
      await expect(
        result.current.mutateAsync({
          id: 'r-billing',
          patch: { name: 'billingOfficer' },
          idempotencyKey: 'key-role-400',
        }),
      ).rejects.toThrow('Role name is invalid.');
    });
    expect(queryClient.getQueryState(adminQueryKeys.roles)?.isInvalidated).toBe(true);
  });

  it('(j) useCreateModelProfile invalidates adminQueryKeys.modelProfiles in onSettled on a 409 refusal', async () => {
    const { queryClient, wrapper } = hookHarness({
      POST: async () => tmfError(409, 'Conflict', "Model profile 'slowpoke' already exists", 'corr-profile-2'),
    });
    queryClient.setQueryData(adminQueryKeys.modelProfiles, PROFILE_SEED);
    const { result } = renderHook(() => registryQueries.useCreateModelProfile(), { wrapper });
    await act(async () => {
      await expect(
        result.current.mutateAsync({ body: NEW_PROFILE_BODY, idempotencyKey: 'key-profile-409' }),
      ).rejects.toThrow("Model profile 'slowpoke' already exists");
    });
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(true);
  });

  it('(j) useUpdateModelProfile invalidates adminQueryKeys.modelProfiles in onSettled on a 400 refusal', async () => {
    const { queryClient, wrapper } = hookHarness({
      PATCH: async () => tmfError(400, 'InvalidInput', 'baseUrl is invalid', 'corr-profile-3'),
    });
    queryClient.setQueryData(adminQueryKeys.modelProfiles, PROFILE_SEED);
    const { result } = renderHook(() => registryQueries.useUpdateModelProfile(), { wrapper });
    await act(async () => {
      await expect(
        result.current.mutateAsync({
          id: 'profile-fast',
          patch: { baseUrl: 'not-a-url' },
          idempotencyKey: 'key-profile-400',
        }),
      ).rejects.toThrow('baseUrl is invalid');
    });
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(true);
  });

  it('(j) useActivateModelProfile and useDeactivateModelProfile invalidate adminQueryKeys.modelProfiles in onSettled on a 409 refusal', async () => {
    const { queryClient, wrapper } = hookHarness({
      POST: async () => tmfError(409, 'Conflict', 'Profile fast is already active.', 'corr-activate-2'),
    });
    queryClient.setQueryData(adminQueryKeys.modelProfiles, PROFILE_SEED);
    const activate = renderHook(() => registryQueries.useActivateModelProfile(), { wrapper });
    await act(async () => {
      await expect(
        activate.result.current.mutateAsync({ id: 'profile-fast', idempotencyKey: 'key-activate-409' }),
      ).rejects.toThrow('Profile fast is already active.');
    });
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(true);

    queryClient.setQueryData(adminQueryKeys.modelProfiles, PROFILE_SEED);
    const deactivate = renderHook(() => registryQueries.useDeactivateModelProfile(), { wrapper });
    await act(async () => {
      await expect(
        deactivate.result.current.mutateAsync({ id: 'profile-fast', idempotencyKey: 'key-deactivate-409' }),
      ).rejects.toThrow('Profile fast is already active.');
    });
    expect(queryClient.getQueryState(adminQueryKeys.modelProfiles)?.isInvalidated).toBe(true);
  });

  it('(j) useCreateAgentBinding invalidates adminQueryKeys.agentBindings in onSettled on a 409 refusal', async () => {
    const { queryClient, wrapper } = hookHarness({
      POST: async () => tmfError(409, 'Conflict', 'Agent order-intake is already bound.', 'corr-bind-2'),
    });
    queryClient.setQueryData(adminQueryKeys.agentBindings, [agentModelBindingFixture()]);
    const { result } = renderHook(() => registryQueries.useCreateAgentBinding(), { wrapper });
    await act(async () => {
      await expect(
        result.current.mutateAsync({
          body: { agent: 'order-intake', profileName: 'reasoning' },
          idempotencyKey: 'key-bind-409',
        }),
      ).rejects.toThrow('Agent order-intake is already bound.');
    });
    expect(queryClient.getQueryState(adminQueryKeys.agentBindings)?.isInvalidated).toBe(true);
  });

  it('(j) useRebindAgent invalidates adminQueryKeys.agentBindings in onSettled on a 400 refusal', async () => {
    const { queryClient, wrapper } = hookHarness({
      PATCH: async () => tmfError(400, 'InvalidInput', "profile 'fast' was not found", 'corr-rebind-2'),
    });
    queryClient.setQueryData(adminQueryKeys.agentBindings, [agentModelBindingFixture()]);
    const { result } = renderHook(() => registryQueries.useRebindAgent(), { wrapper });
    await act(async () => {
      await expect(
        result.current.mutateAsync({
          id: 'binding-order-intake',
          patch: { profileName: 'fast' },
          idempotencyKey: 'key-rebind-400',
        }),
      ).rejects.toThrow("profile 'fast' was not found");
    });
    expect(queryClient.getQueryState(adminQueryKeys.agentBindings)?.isInvalidated).toBe(true);
  });
});
