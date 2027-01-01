/**
 * Task 3.2 — admin accessibility (design › UI › Accessibility; WCAG 2.2 AA;
 * AGENTS.md §8.5; studio spec "Role definitions screen lists, creates and
 * updates roles", "Model registry screen activates and deactivates profiles
 * with confirmation", "Admin screens show loading, empty and retryable failure
 * states", "Admin screens are usable only by platform admins").
 *
 * Runs axe (wcag2a, wcag2aa, wcag21a, wcag21aa, wcag22aa) over every admin
 * screen state — loading, empty, loaded data, error, 403 refusal, gate miss,
 * connectivity result and per-list error isolation — and over every open dialog
 * (role form, profile form, deactivate/activate confirmation, bind/rebind, audit
 * detail), asserting zero violations.
 *
 * Also asserts the keyboard and assistive-technology requirements:
 * - confirmations are keyboard-operable (tab to trigger, Enter opens, tab to
 *   confirm, Enter confirms; Escape dismisses; focus returns to the trigger);
 * - forms and dialogs are keyboard-operable (Enter submits, focus moves into
 *   the dialog, Escape closes, focus returns to the trigger);
 * - the invalid role-name input carries aria-invalid="true" and
 *   aria-describedby pointing at role-form-name-error, with focus on it;
 * - the connectivity result region is aria-live="polite";
 * - access refusal, refusal banners and error states are role="alert";
 * - profile state, audit outcome and connectivity status render a text label
 *   alongside the badge icon (status is never conveyed by colour alone).
 */
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import axe from 'axe-core';
import { describe, expect, it } from 'vitest';
import type { components as IdentityComponents } from '@galaxy/api-clients/generated/identity-access';
import type { components as ModelRegistryComponents } from '@galaxy/api-clients/generated/model-registry';
import { AuditTrailScreen } from '@/features/audit-trail/AuditTrailScreen';
import { ModelRegistryScreen } from '@/features/model-registry/ModelRegistryScreen';
import { RoleDefinitionsScreen } from '@/features/role-definitions/RoleDefinitionsScreen';
import { RouteLoading } from '@/routes/RouteLoading';
import {
  agentModelBindingFixture,
  auditEntryFixture,
  modelProfileFixture,
  profileTestResultFixture,
  registryAuditEntryFixture,
  roleFixture,
  tmfError,
  type FakeClientOptions,
} from './helpers';
import { renderStudioProviders, renderStudioRoute, type StudioUser } from './studioRender';

type Role = IdentityComponents['schemas']['Role'];
type AuditEntry = IdentityComponents['schemas']['AuditEntry'];
type ModelProfile = ModelRegistryComponents['schemas']['ModelProfile'];
type AgentModelBinding = ModelRegistryComponents['schemas']['AgentModelBinding'];
type RegistryAuditEntry = ModelRegistryComponents['schemas']['RegistryAuditEntry'];
type FakeResult = { data?: unknown; error?: unknown; response?: Response };

const ADMIN_USER: StudioUser = { sub: 'admin-1', groups: ['admin'], email: 'admin@galaxy.test' };
const CATALOG_MANAGER: StudioUser = {
  sub: 'cat-1',
  groups: ['catalogManager'],
  email: 'catalog@galaxy.test',
};

const AXE_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];

/* -------------------------------------------------------------------------- */
/* Helpers                                                                    */
/* -------------------------------------------------------------------------- */

async function expectNoViolations(container: HTMLElement = document.body) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: AXE_TAGS },
  });
  expect(results.violations.map((violation) => `${violation.id}: ${violation.description}`)).toEqual(
    [],
  );
}

/** Tab through the document until the element has focus. */
async function tabTo(
  user: ReturnType<typeof userEvent.setup>,
  element: HTMLElement,
  maxTabs = 80,
) {
  let tabs = 0;
  while (document.activeElement !== element && tabs < maxTabs) {
    await user.tab();
    tabs += 1;
  }
  expect(document.activeElement).toBe(element);
}

function expectErrorAlert(testId: string, correlationId: string): HTMLElement {
  const errorState = screen.getByTestId(testId);
  expect(errorState).toHaveAttribute('role', 'alert');
  expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(correlationId);
  expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
  return errorState;
}

function expectBadgeWithLabelAndIcon(testId: string, label: string): HTMLElement {
  const badge = screen.getByTestId(testId);
  expect(badge).toHaveTextContent(label);
  const icon = badge.querySelector('svg');
  expect(icon).not.toBeNull();
  expect(icon?.getAttribute('aria-hidden')).toBe('true');
  return badge;
}

/** A generated-client GET response with a raw `X-Total-Count` header. */
function totalResponse(data: unknown, total: number): FakeResult {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  headers.set('X-Total-Count', String(total));
  return { data, response: new Response(null, { status: 200, headers }) };
}

/* -------------------------------------------------------------------------- */
/* Fixtures and fake handlers                                                 */
/* -------------------------------------------------------------------------- */

function baseRoles(): Role[] {
  return [
    roleFixture({ id: 'r-admin', name: 'admin' }),
    roleFixture({ id: 'r-cpm', name: 'customerProjectManager' }),
    roleFixture({ id: 'r-billing', name: 'billingClerk' }),
  ];
}

function rolesClients(overrides: FakeClientOptions = {}): FakeClientOptions {
  const base: FakeClientOptions = {
    GET: async (path) => (path === '/role' ? { data: baseRoles() } : { data: [] }),
    POST: async (path) =>
      path === '/role'
        ? { data: roleFixture({ id: 'r-new', name: 'billingClerk', description: 'New role.' }) }
        : { data: {} },
    PATCH: async () => ({ data: {} }),
  };
  return {
    GET: overrides.GET ?? base.GET,
    POST: overrides.POST ?? base.POST,
    PATCH: overrides.PATCH ?? base.PATCH,
  };
}

function baseProfiles(): ModelProfile[] {
  return [
    modelProfileFixture({ id: 'p-reasoning', name: 'reasoning' }),
    modelProfileFixture({ id: 'p-fast', name: 'fast' }),
    modelProfileFixture({ id: 'p-slowpoke', name: 'slowpoke' }),
  ];
}

function activeProfiles(): ModelProfile[] {
  return [
    modelProfileFixture({ id: 'p-reasoning', name: 'reasoning' }),
    modelProfileFixture({ id: 'p-fast', name: 'fast' }),
  ];
}

function baseBindings(): AgentModelBinding[] {
  return [
    agentModelBindingFixture({
      id: 'binding-order-intake',
      agent: 'order-intake',
      profileName: 'reasoning',
    }),
  ];
}

function registryClients(
  profilesList: ModelProfile[] = baseProfiles(),
  bindingsList: AgentModelBinding[] = baseBindings(),
  overrides: FakeClientOptions = {},
): FakeClientOptions {
  const base: FakeClientOptions = {
    GET: async (path) => {
      if (path === '/modelProfile') return { data: [...profilesList] };
      if (path === '/agentModelBinding') return { data: [...bindingsList] };
      return { data: [] };
    },
    POST: async (path, _body, _headers, pathParams) => {
      const id = String(pathParams?.id ?? '');
      if (path === '/modelProfile/{id}/activate' || path === '/modelProfile/{id}/deactivate') {
        const found = profilesList.find((profile) => profile.id === id);
        if (found) found.state = path.endsWith('/activate') ? 'active' : 'inactive';
        return { data: found ?? modelProfileFixture({ id }) };
      }
      if (path === '/modelProfile/{id}/test') {
        return { data: profileTestResultFixture({ profileId: id }) };
      }
      if (path === '/modelProfile') {
        const created = modelProfileFixture({ id: 'p-new', name: 'slowpoke' });
        profilesList.push(created);
        return { data: created };
      }
      if (path === '/agentModelBinding') {
        const created = agentModelBindingFixture({
          id: 'binding-new',
          agent: 'catalog-design',
          profileName: 'fast',
        });
        bindingsList.push(created);
        return { data: created };
      }
      return { data: {} };
    },
    PATCH: async () => ({ data: {} }),
  };
  return {
    GET: overrides.GET ?? base.GET,
    POST: overrides.POST ?? base.POST,
    PATCH: overrides.PATCH ?? base.PATCH,
  };
}

function baseAuditEntries(): AuditEntry[] {
  return [auditEntryFixture({ id: 'e-2' }), auditEntryFixture({ id: 'e-1' })];
}

function baseRegistryEntries(): RegistryAuditEntry[] {
  return [registryAuditEntryFixture({ id: 'r-2' }), registryAuditEntryFixture({ id: 'r-1' })];
}

interface AuditHandlerOverrides {
  platform?: NonNullable<FakeClientOptions['GET']>;
  registry?: NonNullable<FakeClientOptions['GET']>;
  detail?: NonNullable<FakeClientOptions['GET']>;
}

function auditClients(
  entries: AuditEntry[] = baseAuditEntries(),
  registryEntries: RegistryAuditEntry[] = baseRegistryEntries(),
  overrides: AuditHandlerOverrides = {},
): FakeClientOptions {
  return {
    GET: async (path, query, pathParams) => {
      if (path === '/auditEntry') {
        if (overrides.platform) return overrides.platform(path, query, pathParams);
        return totalResponse(entries, entries.length);
      }
      if (path === '/registryAuditEntry') {
        if (overrides.registry) return overrides.registry(path, query, pathParams);
        return totalResponse(registryEntries, registryEntries.length);
      }
      if (path === '/auditEntry/{id}') {
        if (overrides.detail) return overrides.detail(path, query, pathParams);
        const id = String(pathParams?.id ?? '');
        const found = entries.find((entry) => entry.id === id);
        if (!found) return tmfError(404, 'NotFound', 'Audit entry not found.', 'corr-detail-404');
        return { data: found };
      }
      return { data: [] };
    },
    POST: async () => ({ data: {} }),
    PATCH: async () => ({ data: {} }),
  };
}

function renderRoles(opts: { user?: StudioUser; clients?: FakeClientOptions } = {}) {
  return renderStudioProviders(<RoleDefinitionsScreen />, {
    user: opts.user ?? ADMIN_USER,
    clients: opts.clients ?? rolesClients(),
    endpoint: null,
  });
}

function renderRegistry(opts: { user?: StudioUser; clients?: FakeClientOptions } = {}) {
  return renderStudioProviders(<ModelRegistryScreen />, {
    user: opts.user ?? ADMIN_USER,
    clients: opts.clients ?? registryClients(),
    endpoint: null,
  });
}

function renderAudit(opts: { user?: StudioUser; clients?: FakeClientOptions } = {}) {
  return renderStudioProviders(<AuditTrailScreen />, {
    user: opts.user ?? ADMIN_USER,
    clients: opts.clients ?? auditClients(),
    endpoint: null,
  });
}

/* -------------------------------------------------------------------------- */
/* Role definitions — states and dialogs (axe)                                */
/* -------------------------------------------------------------------------- */

describe('admin_accessibility__role_definitions_states', () => {
  it('is axe-clean while the role read is pending (loading state)', async () => {
    let resolveRole: ((result: FakeResult) => void) | undefined;
    const rendered = renderRoles({
      clients: rolesClients({
        GET: (path) =>
          path === '/role'
            ? new Promise<FakeResult>((resolve) => {
                resolveRole = resolve;
              })
            : Promise.resolve({ data: [] }),
      }),
    });

    expect(screen.getByTestId('role-definitions-screen')).toBeInTheDocument();
    const loading = screen.getByTestId('table-loading');
    expect(loading).toHaveAttribute('role', 'status');
    expect(screen.queryByTestId('role-row-r-admin')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);

    await act(async () => {
      resolveRole?.({ data: baseRoles() });
    });
    await screen.findByTestId('role-row-r-admin');
    expect(screen.queryByTestId('table-loading')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('is axe-clean with the empty state and its next action', async () => {
    const rendered = renderRoles({ clients: rolesClients({ GET: async () => ({ data: [] }) }) });
    expect(await screen.findByTestId('role-definitions-empty')).toBeInTheDocument();
    expect(screen.getByTestId('role-definitions-new-role')).toBeInTheDocument();
    expect(screen.queryByTestId('role-row-r-admin')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the loaded list and renders system-role marking as text', async () => {
    const rendered = renderRoles();
    await screen.findByTestId('role-row-r-admin');
    const adminRow = screen.getByTestId('role-row-r-admin');
    expect(within(adminRow).getByTestId('role-system-r-admin')).toHaveTextContent('System role');
    const billingRow = screen.getByTestId('role-row-r-billing');
    expect(within(billingRow).getByTestId('role-system-r-billing')).toHaveTextContent(
      'Not a system role',
    );
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the retryable read-error state (role=alert)', async () => {
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The role list is unavailable.',
      correlationId: 'corr-role-503',
    };
    const rendered = renderRoles({
      clients: rolesClients({
        GET: async () => tmfError(503, server.reason, server.message, server.correlationId),
      }),
    });
    const errorState = await screen.findByTestId('error-state');
    expect(errorState).toHaveAttribute('role', 'alert');
    expectErrorAlert('error-state', server.correlationId);
    expect(errorState).toHaveTextContent(server.message);
    expect(screen.queryByTestId('role-definitions-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('table-empty')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the screen-level 403 refusal (role=alert) showing server reason and correlation id', async () => {
    const server = {
      reason: 'Forbidden',
      message: 'Cedar denied the role read.',
      correlationId: 'corr-role-403',
    };
    const rendered = renderRoles({
      clients: rolesClients({
        GET: async () => tmfError(403, server.reason, server.message, server.correlationId),
      }),
    });
    const refused = await screen.findByTestId('role-definitions-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('role-row-r-admin')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the gate-miss refusal and issues zero requests', async () => {
    const rendered = renderRoles({ user: CATALOG_MANAGER });
    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-message')).toHaveTextContent(
      'This screen requires one of these roles: admin.',
    );
    expect(screen.queryByTestId('role-definitions-screen')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the create-role dialog open and every control labelled', async () => {
    const user = userEvent.setup();
    const rendered = renderRoles();
    await screen.findByTestId('role-row-r-admin');
    await user.click(screen.getByTestId('role-definitions-new-role'));
    const dialog = await screen.findByTestId('role-form-dialog');
    expect(within(dialog).getByLabelText('Role name')).toBeInTheDocument();
    expect(within(dialog).getByLabelText('Description')).toBeInTheDocument();
    expect(dialog.contains(document.activeElement)).toBe(true);
    await expectNoViolations(document.body);
    rendered.unmount();
  });

  it('is axe-clean with the edit dialog for a system role (name read-only, no input control)', async () => {
    const user = userEvent.setup();
    const rendered = renderRoles();
    await screen.findByTestId('role-row-r-admin');
    await user.click(screen.getByTestId('role-edit-r-admin'));
    const dialog = await screen.findByTestId('role-form-dialog');
    expect(within(dialog).getByTestId('role-form-name-readonly')).toHaveTextContent('admin');
    expect(within(dialog).queryByTestId('role-form-name')).not.toBeInTheDocument();
    await expectNoViolations(document.body);
    rendered.unmount();
  });

  it('is axe-clean with the edit dialog for a non-system role', async () => {
    const user = userEvent.setup();
    const rendered = renderRoles();
    await screen.findByTestId('role-row-r-billing');
    await user.click(screen.getByTestId('role-edit-r-billing'));
    const dialog = await screen.findByTestId('role-form-dialog');
    expect(within(dialog).getByTestId('role-form-name')).toHaveValue('billingClerk');
    await expectNoViolations(document.body);
    rendered.unmount();
  });

  it('marks the invalid role-name input aria-invalid/aria-describedby, moves focus to it and is axe-clean', async () => {
    const user = userEvent.setup();
    const rendered = renderRoles();
    await screen.findByTestId('role-row-r-admin');
    await user.click(screen.getByTestId('role-definitions-new-role'));
    const dialog = await screen.findByTestId('role-form-dialog');
    const nameInput = within(dialog).getByTestId('role-form-name');
    await user.type(nameInput, '   ');
    await user.click(within(dialog).getByTestId('role-form-save'));

    const error = await within(dialog).findByTestId('role-form-name-error');
    expect(error).toHaveAttribute('role', 'alert');
    expect(error).toHaveTextContent('Role name is required.');
    expect(nameInput).toHaveAttribute('aria-invalid', 'true');
    expect(nameInput).toHaveAttribute('aria-describedby', 'role-form-name-error');
    expect(document.activeElement).toBe(nameInput);
    expect(rendered.calls.some((call) => call.method === 'POST')).toBe(false);
    await expectNoViolations(document.body);
    rendered.unmount();
  });

  it('is axe-clean with the 409 refusal banner (role=alert) keeping the entered values', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'Conflict',
      message: 'A role named billingOfficer already exists.',
      correlationId: 'corr-role-409',
    };
    const rendered = renderRoles({
      clients: rolesClients({
        POST: async () => tmfError(409, server.reason, server.message, server.correlationId),
      }),
    });
    await screen.findByTestId('role-row-r-admin');
    await user.click(screen.getByTestId('role-definitions-new-role'));
    const dialog = await screen.findByTestId('role-form-dialog');
    await user.type(within(dialog).getByTestId('role-form-name'), 'billingOfficer');
    await user.click(within(dialog).getByTestId('role-form-save'));

    const banner = await within(dialog).findByTestId('role-form-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('role-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('role-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('role-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(dialog).getByTestId('role-form-name')).toHaveValue('billingOfficer');
    await expectNoViolations(document.body);
    rendered.unmount();
  });

  it('is axe-clean with the 503 save error state (role=alert) and its correlation id', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'ServiceUnavailable',
      message: 'Role creation is temporarily unavailable.',
      correlationId: 'corr-role-save-503',
    };
    const rendered = renderRoles({
      clients: rolesClients({
        POST: async () => tmfError(503, server.reason, server.message, server.correlationId),
      }),
    });
    await screen.findByTestId('role-row-r-admin');
    await user.click(screen.getByTestId('role-definitions-new-role'));
    const dialog = await screen.findByTestId('role-form-dialog');
    await user.type(within(dialog).getByTestId('role-form-name'), 'billingClerk');
    await user.click(within(dialog).getByTestId('role-form-save'));

    expectErrorAlert('role-form-error-state', server.correlationId);
    expect(within(dialog).getByTestId('role-form-name')).toHaveValue('billingClerk');
    await expectNoViolations(document.body);
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Role definitions — keyboard operation and focus management                 */
/* -------------------------------------------------------------------------- */

describe('admin_accessibility__role_definitions_keyboard', () => {
  it('opens the create-role dialog by keyboard, focuses its contents and submits with Enter', async () => {
    const user = userEvent.setup();
    const rendered = renderRoles();
    await screen.findByTestId('role-row-r-admin');

    const trigger = screen.getByTestId('role-definitions-new-role');
    await tabTo(user, trigger);
    await user.keyboard('{Enter}');
    const dialog = await screen.findByTestId('role-form-dialog');
    expect(dialog.contains(document.activeElement)).toBe(true);

    const nameInput = within(dialog).getByTestId('role-form-name');
    await user.click(nameInput);
    await user.type(nameInput, 'billingClerk');
    await user.keyboard('{Enter}');

    await waitFor(() =>
      expect(
        rendered.calls.filter((call) => call.method === 'POST' && call.path === '/role'),
      ).toHaveLength(1),
    );
    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
    rendered.unmount();
  });

  it('dismisses the create-role dialog with Escape and returns focus to its trigger', async () => {
    const user = userEvent.setup();
    const rendered = renderRoles();
    await screen.findByTestId('role-row-r-admin');

    const trigger = screen.getByTestId('role-definitions-new-role');
    await tabTo(user, trigger);
    await user.keyboard('{Enter}');
    await screen.findByTestId('role-form-dialog');
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Model registry — states, connectivity and dialogs (axe)                    */
/* -------------------------------------------------------------------------- */

describe('admin_accessibility__model_registry_states', () => {
  it('is axe-clean while both reads are pending (loading state)', async () => {
    let resolveProfiles: ((result: FakeResult) => void) | undefined;
    let resolveBindings: ((result: FakeResult) => void) | undefined;
    const rendered = renderRegistry({
      clients: registryClients(
        [],
        [],
        {
          GET: (path) => {
            if (path === '/modelProfile') {
              return new Promise<FakeResult>((resolve) => {
                resolveProfiles = resolve;
              });
            }
            if (path === '/agentModelBinding') {
              return new Promise<FakeResult>((resolve) => {
                resolveBindings = resolve;
              });
            }
            return Promise.resolve({ data: [] });
          },
        },
      ),
    });

    expect(screen.getByTestId('model-registry-screen')).toBeInTheDocument();
    const profilesSection = screen.getByTestId('model-registry-profiles');
    const bindingsSection = screen.getByTestId('model-registry-bindings');
    expect(within(profilesSection).getByTestId('table-loading')).toHaveAttribute('role', 'status');
    expect(within(bindingsSection).getByTestId('table-loading')).toHaveAttribute('role', 'status');
    expect(screen.queryByTestId('model-profile-row-p-fast')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);

    await act(async () => {
      resolveProfiles?.({ data: baseProfiles() });
      resolveBindings?.({ data: baseBindings() });
    });
    await screen.findByTestId('model-profile-row-p-fast');
    await screen.findByTestId('agent-binding-row-binding-order-intake');
    rendered.unmount();
  });

  it('is axe-clean with both empty states and their next actions', async () => {
    const rendered = renderRegistry({ clients: registryClients([], []) });
    expect(await screen.findByTestId('model-registry-profiles-empty')).toBeInTheDocument();
    expect(await screen.findByTestId('model-registry-bindings-empty')).toBeInTheDocument();
    expect(screen.getByTestId('model-registry-new-profile')).toBeInTheDocument();
    expect(screen.getByTestId('model-registry-bind-agent')).toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the loaded profiles and bindings', async () => {
    const rendered = renderRegistry();
    await screen.findByTestId('model-profile-row-p-fast');
    expect(await screen.findByTestId('agent-binding-row-binding-order-intake')).toBeInTheDocument();

    const fastState = screen.getByTestId('model-profile-state-p-fast');
    expectBadgeWithLabelAndIcon('model-profile-state-p-fast', 'active');
    expect(fastState).toHaveAttribute('data-tone', 'success');

    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with a profile read failure isolated to its section (role=alert)', async () => {
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The profile read is temporarily unavailable.',
      correlationId: 'corr-profiles-503',
    };
    const base = registryClients();
    const rendered = renderRegistry({
      clients: registryClients(baseProfiles(), baseBindings(), {
        GET: async (path) => {
          if (path === '/modelProfile') {
            return tmfError(503, server.reason, server.message, server.correlationId);
          }
          return base.GET ? base.GET(path) : { data: [] };
        },
      }),
    });

    const profilesSection = await screen.findByTestId('model-registry-profiles');
    const errorState = await within(profilesSection).findByTestId('error-state');
    expect(errorState).toHaveAttribute('role', 'alert');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
    expect(within(profilesSection).queryByTestId('table-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('model-profile-row-p-fast')).not.toBeInTheDocument();

    const bindingsSection = screen.getByTestId('model-registry-bindings');
    expect(
      await within(bindingsSection).findByTestId('agent-binding-row-binding-order-intake'),
    ).toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with a bindings read failure isolated to its section (role=alert)', async () => {
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The binding read is temporarily unavailable.',
      correlationId: 'corr-bindings-503',
    };
    const base = registryClients();
    const rendered = renderRegistry({
      clients: registryClients(baseProfiles(), baseBindings(), {
        GET: async (path) => {
          if (path === '/agentModelBinding') {
            return tmfError(503, server.reason, server.message, server.correlationId);
          }
          return base.GET ? base.GET(path) : { data: [] };
        },
      }),
    });

    const bindingsSection = await screen.findByTestId('model-registry-bindings');
    const errorState = await within(bindingsSection).findByTestId('error-state');
    expect(errorState).toHaveAttribute('role', 'alert');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(bindingsSection).queryByTestId('table-empty')).not.toBeInTheDocument();
    expect(
      await screen.findByTestId('model-profile-row-p-fast'),
    ).toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the screen-level 403 refusal (role=alert) showing server reason and correlation id', async () => {
    const server = {
      reason: 'Forbidden',
      message: 'The policy denies the model-profile read.',
      correlationId: 'corr-profile-403',
    };
    const base = registryClients();
    const rendered = renderRegistry({
      clients: registryClients(baseProfiles(), baseBindings(), {
        GET: async (path) =>
          path === '/modelProfile'
            ? tmfError(403, server.reason, server.message, server.correlationId)
            : base.GET
              ? base.GET(path)
              : { data: [] },
      }),
    });

    const refused = await screen.findByTestId('model-registry-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('model-profile-row-p-fast')).not.toBeInTheDocument();
    expect(screen.queryByTestId('agent-binding-row-binding-order-intake')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the gate-miss refusal and issues zero requests', async () => {
    const rendered = renderRegistry({ user: CATALOG_MANAGER });
    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-message')).toHaveTextContent(
      'This screen requires one of these roles: admin.',
    );
    expect(screen.queryByTestId('model-registry-screen')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('renders a healthy connectivity result in an aria-live=polite region with a labelled badge and icon', async () => {
    const user = userEvent.setup();
    const rendered = renderRegistry({ clients: registryClients(baseProfiles(), []) });
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-profile-test-p-fast'));
    const region = await screen.findByTestId('model-registry-connectivity');
    expect(region.tagName).toBe('SECTION');
    expect(region).toHaveAttribute('aria-live', 'polite');
    expect(region).toHaveAttribute('aria-label', 'Connectivity test results');

    const entry = within(region).getByTestId('model-registry-connectivity-p-fast');
    expect(within(entry).getByTestId('model-registry-connectivity-profile')).toHaveTextContent(
      'fast',
    );
    const status = expectBadgeWithLabelAndIcon(
      'model-registry-connectivity-status',
      'healthy',
    );
    expect(status).toHaveAttribute('data-tone', 'success');
    expect(within(entry).getByTestId('model-registry-connectivity-reason')).toHaveTextContent('—');
    expect(within(entry).getByTestId('model-registry-connectivity-time')).toHaveTextContent(
      '2026-12-08T10:05:00Z',
    );
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('renders an unhealthy connectivity result with the platform reason and a labelled badge and icon', async () => {
    const user = userEvent.setup();
    const base = registryClients(baseProfiles(), []);
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path, body, headers, pathParams) => {
        if (path === '/modelProfile/{id}/test' && pathParams?.id === 'p-slowpoke') {
          return {
            data: profileTestResultFixture({
              profileId: 'p-slowpoke',
              status: 'unhealthy',
              reason: 'timeout',
              testedAt: '2026-12-10T11:30:00Z',
            }),
          };
        }
        return base.POST ? base.POST(path, body, headers, pathParams) : { data: {} };
      },
    };
    const rendered = renderRegistry({ clients });
    await screen.findByTestId('model-profile-row-p-slowpoke');

    await user.click(screen.getByTestId('model-profile-test-p-slowpoke'));
    const region = await screen.findByTestId('model-registry-connectivity');
    expect(region).toHaveAttribute('aria-live', 'polite');
    const entry = within(region).getByTestId('model-registry-connectivity-p-slowpoke');
    const status = expectBadgeWithLabelAndIcon('model-registry-connectivity-status', 'unhealthy');
    expect(status).toHaveAttribute('data-tone', 'danger');
    expect(within(entry).getByTestId('model-registry-connectivity-reason')).toHaveTextContent(
      'timeout',
    );
    expect(within(entry).getByTestId('model-registry-connectivity-time')).toHaveTextContent(
      '2026-12-10T11:30:00Z',
    );
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('renders a connectivity 400 refusal banner (role=alert) and no result status, axe-clean', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'InvalidInput',
      message: 'baseUrl is not reachable',
      correlationId: 'corr-test-400',
    };
    const base = registryClients(baseProfiles(), []);
    const rendered = renderRegistry({
      clients: {
        ...base,
        POST: async (path, body, headers, pathParams) =>
          path === '/modelProfile/{id}/test'
            ? tmfError(400, server.reason, server.message, server.correlationId)
            : base.POST
              ? base.POST(path, body, headers, pathParams)
              : { data: {} },
      },
    });
    await screen.findByTestId('model-profile-row-p-fast');
    await user.click(screen.getByTestId('model-profile-test-p-fast'));

    const banner = await screen.findByTestId('model-registry-test-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('model-registry-test-error-reason')).toHaveTextContent(
      server.reason,
    );
    expect(within(banner).getByTestId('model-registry-test-error-message')).toHaveTextContent(
      server.message,
    );
    expect(within(banner).getByTestId('model-registry-test-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('model-registry-connectivity-status')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('renders a connectivity 503 error state (role=alert) with its correlation id, axe-clean', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The connectivity probe is unavailable.',
      correlationId: 'corr-test-503',
    };
    const base = registryClients(baseProfiles(), []);
    const rendered = renderRegistry({
      clients: {
        ...base,
        POST: async (path, body, headers, pathParams) =>
          path === '/modelProfile/{id}/test'
            ? tmfError(503, server.reason, server.message, server.correlationId)
            : base.POST
              ? base.POST(path, body, headers, pathParams)
              : { data: {} },
      },
    });
    await screen.findByTestId('model-profile-row-p-fast');
    await user.click(screen.getByTestId('model-profile-test-p-fast'));

    expectErrorAlert('model-registry-test-error-state', server.correlationId);
    expect(screen.queryByTestId('model-registry-connectivity-status')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the profile form dialog open (create and edit)', async () => {
    const user = userEvent.setup();
    const rendered = renderRegistry();
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-registry-new-profile'));
    const createDialog = await screen.findByTestId('model-profile-form-dialog');
    expect(within(createDialog).getByLabelText('Profile name')).toBeInTheDocument();
    expect(within(createDialog).getByLabelText('Secret reference')).toBeInTheDocument();
    expect(within(createDialog).getByTestId('model-profile-form-secret-reference')).toHaveAttribute(
      'aria-describedby',
      'model-profile-form-secret-help',
    );
    expect(createDialog.contains(document.activeElement)).toBe(true);
    await expectNoViolations(document.body);

    await user.keyboard('{Escape}');
    await waitFor(() =>
      expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument(),
    );

    await user.click(screen.getByTestId('model-profile-edit-p-fast'));
    const editDialog = await screen.findByTestId('model-profile-form-dialog');
    expect(within(editDialog).getByTestId('model-profile-form-name-readonly')).toHaveTextContent(
      'fast',
    );
    expect(within(editDialog).queryByTestId('model-profile-form-name')).not.toBeInTheDocument();
    await expectNoViolations(document.body);
    rendered.unmount();
  });

  it('is axe-clean with the bind-agent dialog open (active-profile choice)', async () => {
    const user = userEvent.setup();
    const rendered = renderRegistry();
    await screen.findByTestId('model-profile-row-p-fast');
    await user.click(screen.getByTestId('model-registry-bind-agent'));
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    expect(within(dialog).getByLabelText('Agent')).toBeInTheDocument();
    expect(within(dialog).getByLabelText('Active profile')).toBeInTheDocument();
    expect(dialog.contains(document.activeElement)).toBe(true);
    await expectNoViolations(document.body);
    rendered.unmount();
  });

  it('is axe-clean with the rebind dialog open (agent read-only) and the no-active-profile hint', async () => {
    const user = userEvent.setup();
    const rendered = renderRegistry();
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('agent-binding-rebind-binding-order-intake'));
    const rebindDialog = await screen.findByTestId('agent-binding-form-dialog');
    expect(
      within(rebindDialog).getByTestId('agent-binding-form-agent-readonly'),
    ).toHaveTextContent('order-intake');
    expect(within(rebindDialog).queryByTestId('agent-binding-form-agent')).not.toBeInTheDocument();
    await expectNoViolations(document.body);
    await user.keyboard('{Escape}');
    await waitFor(() =>
      expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument(),
    );
    rendered.unmount();

    const noActiveProfiles = [modelProfileFixture({ id: 'p-slowpoke', name: 'slowpoke' })];
    const empty = renderRegistry({
      clients: registryClients(noActiveProfiles, []),
    });
    await screen.findByTestId('model-profile-row-p-slowpoke');
    await user.click(screen.getByTestId('model-registry-bind-agent'));
    const noActiveDialog = await screen.findByTestId('agent-binding-form-dialog');
    expect(within(noActiveDialog).getByTestId('agent-binding-form-no-active')).toHaveTextContent(
      'No active profiles — activate a profile first.',
    );
    expect(within(noActiveDialog).getByTestId('agent-binding-form-save')).toBeDisabled();
    await expectNoViolations(document.body);
    empty.unmount();
  });

  it('is axe-clean with the deactivate and activate confirmation dialogs open', async () => {
    const user = userEvent.setup();
    const rendered = renderRegistry();
    await screen.findByTestId('model-profile-row-p-fast');

    await user.click(screen.getByTestId('model-profile-deactivate-p-fast'));
    const deactivateDialog = await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    expect(deactivateDialog.contains(document.activeElement)).toBe(true);
    await expectNoViolations(document.body);
    await user.keyboard('{Escape}');
    await waitFor(() =>
      expect(
        screen.queryByTestId('model-profile-deactivate-dialog-p-fast'),
      ).not.toBeInTheDocument(),
    );

    await user.click(screen.getByTestId('model-profile-activate-p-slowpoke'));
    const activateDialog = await screen.findByTestId('model-profile-activate-dialog-p-slowpoke');
    expect(activateDialog.contains(document.activeElement)).toBe(true);
    await expectNoViolations(document.body);
    rendered.unmount();
  });

  it('renders a state-change 409 refusal banner (role=alert), axe-clean', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'Conflict',
      message: 'Model profile is already inactive.',
      correlationId: 'corr-state-409',
    };
    const base = registryClients(activeProfiles(), []);
    const rendered = renderRegistry({
      clients: {
        ...base,
        POST: async (path, body, headers, pathParams) =>
          path === '/modelProfile/{id}/deactivate'
            ? tmfError(409, server.reason, server.message, server.correlationId)
            : base.POST
              ? base.POST(path, body, headers, pathParams)
              : { data: {} },
      },
    });
    await screen.findByTestId('model-profile-row-p-fast');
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
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('renders a state-change 503 error state (role=alert) with its correlation id, axe-clean', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The profile state change is unavailable.',
      correlationId: 'corr-state-503',
    };
    const base = registryClients(activeProfiles(), []);
    const rendered = renderRegistry({
      clients: {
        ...base,
        POST: async (path, body, headers, pathParams) =>
          path === '/modelProfile/{id}/deactivate'
            ? tmfError(503, server.reason, server.message, server.correlationId)
            : base.POST
              ? base.POST(path, body, headers, pathParams)
              : { data: {} },
      },
    });
    await screen.findByTestId('model-profile-row-p-fast');
    await user.click(screen.getByTestId('model-profile-deactivate-p-fast'));
    const dialog = await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    await user.click(within(dialog).getByTestId('model-profile-deactivate-confirm-p-fast'));

    expectErrorAlert('model-registry-command-error', server.correlationId);
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('renders a profile form 503 error state (role=alert) with its correlation id, axe-clean', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'ServiceUnavailable',
      message: 'Model profile creation is temporarily unavailable.',
      correlationId: 'corr-profile-save-503',
    };
    const rendered = renderRegistry({
      clients: registryClients(baseProfiles(), [], {
        POST: async () => tmfError(503, server.reason, server.message, server.correlationId),
      }),
    });
    await screen.findByTestId('model-profile-row-p-fast');
    await user.click(screen.getByTestId('model-registry-new-profile'));
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    await user.type(within(dialog).getByTestId('model-profile-form-name'), 'slowpoke');
    await user.click(within(dialog).getByTestId('model-profile-form-save'));

    expectErrorAlert('model-profile-form-error-state', server.correlationId);
    await expectNoViolations(document.body);
    rendered.unmount();
  });

  it('renders an agent-binding 409 refusal banner (role=alert), axe-clean', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'Conflict',
      message: 'An agent binding for order-intake already exists.',
      correlationId: 'corr-binding-409',
    };
    const base = registryClients(baseProfiles(), baseBindings());
    const rendered = renderRegistry({
      clients: {
        ...base,
        POST: async (path, body, headers, pathParams) =>
          path === '/agentModelBinding'
            ? tmfError(409, server.reason, server.message, server.correlationId)
            : base.POST
              ? base.POST(path, body, headers, pathParams)
              : { data: {} },
      },
    });
    await screen.findByTestId('model-profile-row-p-fast');
    await user.click(screen.getByTestId('model-registry-bind-agent'));
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    await user.type(within(dialog).getByTestId('agent-binding-form-agent'), 'order-intake');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(within(dialog).getByTestId('agent-binding-form-save'));

    const banner = await within(dialog).findByTestId('agent-binding-form-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('agent-binding-form-error-reason')).toHaveTextContent(
      server.reason,
    );
    expect(within(banner).getByTestId('agent-binding-form-error-message')).toHaveTextContent(
      server.message,
    );
    expect(within(banner).getByTestId('agent-binding-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    await expectNoViolations(document.body);
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Model registry — keyboard operation and focus management                   */
/* -------------------------------------------------------------------------- */

describe('admin_accessibility__model_registry_keyboard', () => {
  it('operates the deactivate confirmation by keyboard (Enter opens, Enter confirms)', async () => {
    const user = userEvent.setup();
    const rendered = renderRegistry({ clients: registryClients(activeProfiles(), []) });
    await screen.findByTestId('model-profile-row-p-fast');

    const trigger = screen.getByTestId('model-profile-deactivate-p-fast');
    await tabTo(user, trigger);
    await user.keyboard('{Enter}');
    const dialog = await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    expect(dialog.contains(document.activeElement)).toBe(true);

    const confirm = within(dialog).getByTestId('model-profile-deactivate-confirm-p-fast');
    await tabTo(user, confirm, 12);
    await user.keyboard('{Enter}');

    await waitFor(() =>
      expect(
        rendered.calls.filter(
          (call) => call.method === 'POST' && call.path === '/modelProfile/{id}/deactivate',
        ),
      ).toHaveLength(1),
    );
    await waitFor(() =>
      expect(screen.queryByTestId('model-profile-deactivate-dialog-p-fast')).not.toBeInTheDocument(),
    );
    const row = screen.getByTestId('model-profile-row-p-fast');
    await waitFor(() =>
      expect(within(row).getByTestId('model-profile-state-p-fast')).toHaveTextContent('inactive'),
    );
    expect(within(row).getByTestId('model-profile-activate-p-fast')).toBeInTheDocument();
    expect(within(row).queryByTestId('model-profile-deactivate-p-fast')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('dismisses the confirmation with Escape, sends nothing and returns focus to its trigger', async () => {
    const user = userEvent.setup();
    const rendered = renderRegistry({ clients: registryClients(activeProfiles(), []) });
    await screen.findByTestId('model-profile-row-p-fast');

    const trigger = screen.getByTestId('model-profile-deactivate-p-fast');
    await tabTo(user, trigger);
    await user.keyboard('{Enter}');
    await screen.findByTestId('model-profile-deactivate-dialog-p-fast');
    await user.keyboard('{Escape}');
    await waitFor(() =>
      expect(screen.queryByTestId('model-profile-deactivate-dialog-p-fast')).not.toBeInTheDocument(),
    );
    expect(rendered.calls.some((call) => call.method === 'POST')).toBe(false);
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    rendered.unmount();
  });

  it('opens the new-profile dialog by keyboard, focuses it and submits with Enter', async () => {
    const user = userEvent.setup();
    const rendered = renderRegistry();
    await screen.findByTestId('model-profile-row-p-fast');

    const trigger = screen.getByTestId('model-registry-new-profile');
    await tabTo(user, trigger);
    await user.keyboard('{Enter}');
    const dialog = await screen.findByTestId('model-profile-form-dialog');
    expect(dialog.contains(document.activeElement)).toBe(true);

    const nameInput = within(dialog).getByTestId('model-profile-form-name');
    await user.click(nameInput);
    await user.type(nameInput, 'slowpoke');
    await user.keyboard('{Enter}');

    await waitFor(() =>
      expect(
        rendered.calls.filter((call) => call.method === 'POST' && call.path === '/modelProfile'),
      ).toHaveLength(1),
    );
    await waitFor(() =>
      expect(screen.queryByTestId('model-profile-form-dialog')).not.toBeInTheDocument(),
    );
    rendered.unmount();
  });

  it('opens the bind-agent dialog by keyboard and submits with Enter after choosing an active profile', async () => {
    const user = userEvent.setup();
    const rendered = renderRegistry();
    await screen.findByTestId('model-profile-row-p-fast');

    const trigger = screen.getByTestId('model-registry-bind-agent');
    await tabTo(user, trigger);
    await user.keyboard('{Enter}');
    const dialog = await screen.findByTestId('agent-binding-form-dialog');
    expect(dialog.contains(document.activeElement)).toBe(true);

    const agentInput = within(dialog).getByTestId('agent-binding-form-agent');
    await user.click(agentInput);
    await user.type(agentInput, 'catalog-design');
    await user.selectOptions(within(dialog).getByTestId('agent-binding-form-profile'), 'fast');
    await user.click(agentInput);
    await user.keyboard('{Enter}');

    await waitFor(() =>
      expect(
        rendered.calls.filter((call) => call.method === 'POST' && call.path === '/agentModelBinding'),
      ).toHaveLength(1),
    );
    await waitFor(() =>
      expect(screen.queryByTestId('agent-binding-form-dialog')).not.toBeInTheDocument(),
    );
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Audit trail — states, per-list isolation, detail dialog (axe)              */
/* -------------------------------------------------------------------------- */

describe('admin_accessibility__audit_trail_states', () => {
  it('is axe-clean while both audit lists are pending (loading state)', async () => {
    let resolvePlatform: ((result: FakeResult) => void) | undefined;
    let resolveRegistry: ((result: FakeResult) => void) | undefined;
    const rendered = renderAudit({
      clients: auditClients(baseAuditEntries(), baseRegistryEntries(), {
        platform: () =>
          new Promise<FakeResult>((resolve) => {
            resolvePlatform = resolve;
          }),
        registry: () =>
          new Promise<FakeResult>((resolve) => {
            resolveRegistry = resolve;
          }),
      }),
    });

    const platformSection = screen.getByTestId('audit-trail-platform');
    const registrySection = screen.getByTestId('audit-trail-registry');
    expect(within(platformSection).getByTestId('table-loading')).toHaveAttribute('role', 'status');
    expect(within(registrySection).getByTestId('table-loading')).toHaveAttribute('role', 'status');
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);

    await act(async () => {
      resolvePlatform?.(totalResponse(baseAuditEntries(), 2));
      resolveRegistry?.(totalResponse(baseRegistryEntries(), 2));
    });
    await screen.findByTestId('audit-row-e-2');
    await screen.findByTestId('registry-audit-row-r-1');
    rendered.unmount();
  });

  it('is axe-clean with the loaded lists, newest first, and outcome badges with text and icon', async () => {
    const rendered = renderAudit();
    await screen.findByTestId('audit-row-e-2');
    await screen.findByTestId('registry-audit-row-r-1');

    expect(screen.getAllByTestId(/^audit-row-/).map((row) => row.dataset.testid)).toEqual([
      'audit-row-e-2',
      'audit-row-e-1',
    ]);
    const success = expectBadgeWithLabelAndIcon('audit-outcome-e-2', 'success');
    expect(success).toHaveAttribute('data-tone', 'success');
    const denied = expectBadgeWithLabelAndIcon('audit-outcome-e-1', 'denied');
    expect(denied).toHaveAttribute('data-tone', 'danger');

    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with both audit lists empty', async () => {
    const rendered = renderAudit({ clients: auditClients([], []) });
    expect(await screen.findByTestId('audit-platform-empty')).toBeInTheDocument();
    expect(await screen.findByTestId('audit-registry-empty')).toBeInTheDocument();
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with a platform read failure isolated to its section (role=alert), keeping the registry rows', async () => {
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The platform audit log is temporarily unavailable.',
      correlationId: 'corr-platform-503',
    };
    const rendered = renderAudit({
      clients: auditClients(baseAuditEntries(), baseRegistryEntries(), {
        platform: async () => tmfError(503, server.reason, server.message, server.correlationId),
      }),
    });

    const platformSection = await screen.findByTestId('audit-trail-platform');
    const errorState = await within(platformSection).findByTestId('error-state');
    expect(errorState).toHaveAttribute('role', 'alert');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
    expect(within(platformSection).queryByTestId('table-empty')).not.toBeInTheDocument();

    const registrySection = screen.getByTestId('audit-trail-registry');
    expect(
      await within(registrySection).findByTestId('registry-audit-row-r-1'),
    ).toBeInTheDocument();
    expect(
      await within(registrySection).findByTestId('registry-audit-row-r-2'),
    ).toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with a registry read failure isolated to its section (role=alert), keeping the platform rows', async () => {
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The model-registry audit log is temporarily unavailable.',
      correlationId: 'corr-registry-503',
    };
    const rendered = renderAudit({
      clients: auditClients(baseAuditEntries(), baseRegistryEntries(), {
        registry: async () => tmfError(503, server.reason, server.message, server.correlationId),
      }),
    });

    const registrySection = await screen.findByTestId('audit-trail-registry');
    const errorState = await within(registrySection).findByTestId('error-state');
    expect(errorState).toHaveAttribute('role', 'alert');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
    expect(within(registrySection).queryByTestId('table-empty')).not.toBeInTheDocument();

    const platformSection = screen.getByTestId('audit-trail-platform');
    expect(await within(platformSection).findByTestId('audit-row-e-2')).toBeInTheDocument();
    expect(within(platformSection).getByTestId('audit-row-e-1')).toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the screen-level 403 refusal (role=alert) on the platform read', async () => {
    const server = {
      reason: 'Forbidden',
      message: 'Policy denied the platform audit read.',
      correlationId: 'corr-platform-403',
    };
    const rendered = renderAudit({
      clients: auditClients(baseAuditEntries(), baseRegistryEntries(), {
        platform: async () => tmfError(403, server.reason, server.message, server.correlationId),
      }),
    });
    const refused = await screen.findByTestId('audit-trail-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('registry-audit-row-r-1')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the screen-level 403 refusal (role=alert) on the registry read', async () => {
    const server = {
      reason: 'Forbidden',
      message: 'Policy denied the registry audit read.',
      correlationId: 'corr-registry-403',
    };
    const rendered = renderAudit({
      clients: auditClients(baseAuditEntries(), baseRegistryEntries(), {
        registry: async () => tmfError(403, server.reason, server.message, server.correlationId),
      }),
    });
    const refused = await screen.findByTestId('audit-trail-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the gate-miss refusal and issues zero requests', async () => {
    const rendered = renderAudit({ user: CATALOG_MANAGER });
    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-message')).toHaveTextContent(
      'This screen requires one of these roles: admin.',
    );
    expect(screen.queryByTestId('audit-trail-screen')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the audit detail dialog in its loading and loaded states', async () => {
    const user = userEvent.setup();
    let resolveDetail: ((result: FakeResult) => void) | undefined;
    const rendered = renderAudit({
      clients: auditClients(baseAuditEntries(), baseRegistryEntries(), {
        detail: () =>
          new Promise<FakeResult>((resolve) => {
            resolveDetail = resolve;
          }),
      }),
    });
    await screen.findByTestId('audit-row-e-2');
    await user.click(screen.getByTestId('audit-inspect-e-2'));

    const dialog = await screen.findByTestId('audit-detail-dialog');
    const loading = within(dialog).getByTestId('audit-detail-loading');
    expect(loading).toHaveAttribute('role', 'status');
    expect(dialog.contains(document.activeElement)).toBe(true);
    await expectNoViolations(document.body);

    await act(async () => {
      resolveDetail?.({ data: auditEntryFixture({ id: 'e-2' }) });
    });
    await waitFor(() =>
      expect(within(dialog).getByTestId('audit-detail-actor')).toHaveTextContent('admin-demo-sub'),
    );
    expectBadgeWithLabelAndIcon('audit-detail-outcome', 'success');
    await expectNoViolations(document.body);
    rendered.unmount();
  });

  it('is axe-clean with the audit detail not-found state', async () => {
    const user = userEvent.setup();
    const rendered = renderAudit({
      clients: auditClients(baseAuditEntries(), baseRegistryEntries(), {
        detail: async () =>
          tmfError(404, 'NotFound', 'Audit entry not found.', 'corr-detail-404'),
      }),
    });
    await screen.findByTestId('audit-row-e-2');
    await user.click(screen.getByTestId('audit-inspect-e-2'));
    const dialog = await screen.findByTestId('audit-detail-dialog');
    expect(await within(dialog).findByTestId('audit-detail-not-found')).toHaveTextContent(
      'Audit entry not found',
    );
    expect(within(dialog).queryByTestId('audit-detail-error-state')).not.toBeInTheDocument();
    await expectNoViolations(document.body);
    rendered.unmount();
  });

  it('is axe-clean with the audit detail error state (role=alert) and its correlation id', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The audit entry read is temporarily unavailable.',
      correlationId: 'corr-detail-503',
    };
    const rendered = renderAudit({
      clients: auditClients(baseAuditEntries(), baseRegistryEntries(), {
        detail: async () => tmfError(503, server.reason, server.message, server.correlationId),
      }),
    });
    await screen.findByTestId('audit-row-e-2');
    await user.click(screen.getByTestId('audit-inspect-e-2'));
    await screen.findByTestId('audit-detail-dialog');
    expectErrorAlert('audit-detail-error-state', server.correlationId);
    await expectNoViolations(document.body);
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Audit trail — keyboard operation and focus management                     */
/* -------------------------------------------------------------------------- */

describe('admin_accessibility__audit_trail_keyboard', () => {
  it('submits the audit filters form with Enter and sends the trimmed actor filter', async () => {
    const user = userEvent.setup();
    const rendered = renderAudit();
    await screen.findByTestId('audit-row-e-2');

    const actorInput = screen.getByTestId('audit-filter-actor');
    await user.click(actorInput);
    await user.type(actorInput, '  admin-demo-sub  ');
    await user.keyboard('{Enter}');

    await waitFor(() => {
      const calls = rendered.calls.filter(
        (call) => call.method === 'GET' && call.path === '/auditEntry',
      );
      expect(calls.length).toBeGreaterThanOrEqual(2);
      expect(calls[calls.length - 1].query).toEqual({ limit: 200, actor: 'admin-demo-sub' });
    });
    rendered.unmount();
  });

  it('opens the audit detail dialog by keyboard, closes it with Escape and returns focus to its trigger', async () => {
    const user = userEvent.setup();
    const rendered = renderAudit();
    await screen.findByTestId('audit-row-e-2');

    const trigger = screen.getByTestId('audit-inspect-e-2');
    await tabTo(user, trigger);
    await user.keyboard('{Enter}');
    const dialog = await screen.findByTestId('audit-detail-dialog');
    expect(dialog.contains(document.activeElement)).toBe(true);

    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByTestId('audit-detail-dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Shell, routes and loading skeleton (axe)                                   */
/* -------------------------------------------------------------------------- */

const ADMIN_ROUTES = [
  ['/admin/roles', 'role-definitions-screen'],
  ['/admin/model-registry', 'model-registry-screen'],
  ['/admin/audit', 'audit-trail-screen'],
] as const;

function routeClients(): FakeClientOptions {
  return {
    GET: async (path) => {
      if (path === '/role') return { data: [roleFixture({ id: 'r-admin', name: 'admin' })] };
      if (path === '/modelProfile') {
        return { data: [modelProfileFixture({ id: 'p-reasoning', name: 'reasoning' })] };
      }
      if (path === '/agentModelBinding') {
        return { data: [agentModelBindingFixture({ id: 'binding-order-intake' })] };
      }
      if (path === '/auditEntry') return { data: [auditEntryFixture({ id: 'e-2' })] };
      if (path === '/registryAuditEntry') return { data: [registryAuditEntryFixture({ id: 'r-1' })] };
      if (path === '/userGroupAuthority') {
        return {
          data: {
            id: 'authority',
            href: '/tmf-api/identityAccessManagement/v1/userGroupAuthority',
            '@type': 'UserGroupAuthority',
            platformAdmin: false,
            groupAdmin: false,
          },
        };
      }
      return { data: [] };
    },
    POST: async () => ({ data: {} }),
    PATCH: async () => ({ data: {} }),
  };
}

describe('admin_accessibility__shell_and_routes', () => {
  it.each(ADMIN_ROUTES)('is axe-clean through the real route tree at %s', async (path, screenTestId) => {
    const rendered = await renderStudioRoute(path, {
      user: ADMIN_USER,
      clients: routeClients(),
      endpoint: null,
    });
    expect(await screen.findByTestId(screenTestId)).toBeInTheDocument();

    const nav = screen.getByRole('navigation', { name: 'Primary' });
    expect(nav).toBeInTheDocument();
    const operations = screen.getByTestId('nav-operations');
    const admin = screen.getByTestId('nav-admin');
    expect(operations).toHaveAttribute('role', 'group');
    expect(operations).toHaveAttribute('aria-labelledby', 'nav-area-operations');
    expect(admin).toHaveAttribute('role', 'group');
    expect(admin).toHaveAttribute('aria-labelledby', 'nav-area-admin');
    expect(screen.getByTestId('nav-area-operations')).toHaveTextContent('Operations');
    expect(screen.getByTestId('nav-area-admin')).toHaveTextContent('Admin');

    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean at an admin route for a non-admin (gate miss) and issues zero requests', async () => {
    const rendered = await renderStudioRoute('/admin/roles', {
      user: CATALOG_MANAGER,
      clients: routeClients(),
      endpoint: null,
    });
    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(screen.queryByTestId('role-definitions-screen')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the route-loading skeleton (role=status, aria-label="Loading screen")', async () => {
    const rendered = renderStudioProviders(<RouteLoading />, { endpoint: null });
    const loading = screen.getByTestId('route-loading');
    expect(loading).toHaveAttribute('role', 'status');
    expect(loading).toHaveAttribute('aria-label', 'Loading screen');
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Status is never conveyed by colour alone                                   */
/* -------------------------------------------------------------------------- */

describe('admin_accessibility__status_not_by_colour', () => {
  it('renders the profile state as a text label alongside the badge icon (active and inactive)', async () => {
    const rendered = renderRegistry();
    await screen.findByTestId('model-profile-row-p-slowpoke');
    const activeBadge = expectBadgeWithLabelAndIcon('model-profile-state-p-fast', 'active');
    expect(activeBadge).toHaveAttribute('data-tone', 'success');
    const inactiveBadge = expectBadgeWithLabelAndIcon('model-profile-state-p-slowpoke', 'inactive');
    expect(inactiveBadge).toHaveAttribute('data-tone', 'cancelled');
    rendered.unmount();
  });

  it('renders the audit outcome as a text label alongside the badge icon (success and denied)', async () => {
    const rendered = renderAudit();
    await screen.findByTestId('audit-row-e-2');
    const success = expectBadgeWithLabelAndIcon('audit-outcome-e-2', 'success');
    expect(success).toHaveAttribute('data-tone', 'success');
    const denied = expectBadgeWithLabelAndIcon('audit-outcome-e-1', 'denied');
    expect(denied).toHaveAttribute('data-tone', 'danger');
    rendered.unmount();
  });
});
