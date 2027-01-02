/**
 * Task 2.4 — Audit trail screen (`/admin/audit`): two independent lists, filters
 * (draft vs applied), inspect dialog, per-list error isolation, screen-level 403
 * and axe on every state (design › UI › Audit trail screen, › Shared admin
 * screen state machine, › Forms and validation, › Rendering conventions, › Test
 * design hooks; studio spec "Audit trail screen lists and filters platform audit
 * entries", "Audit trail screen shows model-registry audit entries with changed
 * fields", "Admin screens are usable only by platform admins", "Admin screens
 * show loading, empty and retryable failure states"; threat-model S1, T1, R1,
 * R2, E1, I3, I7, I8, V-1, V-6, V-12).
 *
 * Server strings (reason, message, correlation id) are asserted from the
 * rendered output against the values the fake server returned (VS-5), never
 * frozen scenario literals.
 */
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import axe from 'axe-core';
import { describe, expect, it } from 'vitest';
import type { components as IdentityComponents } from '@galaxy/api-clients/generated/identity-access';
import type { components as ModelRegistryComponents } from '@galaxy/api-clients/generated/model-registry';
import {
  EMPTY_AUDIT_FILTERS,
  type PlatformAuditFilters,
} from '@/features/admin-common/adminQueryKeys';
import { AuditTrailScreen } from '@/features/audit-trail/AuditTrailScreen';
import {
  formatChangedField,
  formatList,
  formatTimestamp,
  formatValue,
  toUtcIso,
} from '@/features/audit-trail/auditTrailFormat';
import { usePlatformAuditEntries } from '@/features/audit-trail/auditTrailQueries';
import {
  type FakeCall,
  type FakeClientOptions,
  auditEntryFixture,
  registryAuditEntryFixture,
  tmfError,
} from './helpers';
import { renderStudioProviders, type StudioUser } from './studioRender';

type AuditEntry = IdentityComponents['schemas']['AuditEntry'];
type RegistryAuditEntry = ModelRegistryComponents['schemas']['RegistryAuditEntry'];
type FakeResult = { data?: unknown; error?: unknown; response?: Response };

const ADMIN_USER: StudioUser = { sub: 'admin-1', groups: ['admin'], email: 'admin@galaxy.test' };
const CATALOG_MANAGER: StudioUser = {
  sub: 'cat-1',
  groups: ['catalogManager'],
  email: 'catalog@galaxy.test',
};
const SCREEN_DESCRIPTION = 'Platform audit entries and model-registry audit entries, newest first.';

/* -------------------------------------------------------------------------- */
/* Fixtures and fake handlers                                                 */
/* -------------------------------------------------------------------------- */

function baseEntries(): AuditEntry[] {
  return [auditEntryFixture({ id: 'e-2' }), auditEntryFixture({ id: 'e-1' })];
}

function baseRegistryEntries(): RegistryAuditEntry[] {
  return [
    registryAuditEntryFixture({ id: 'r-2' }),
    registryAuditEntryFixture({ id: 'r-1' }),
  ];
}

/** A generated-client GET response shape with a raw `X-Total-Count` header. */
function responseWithTotal(data: unknown, total: number): FakeResult {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  headers.set('X-Total-Count', String(total));
  return { data, response: new Response(null, { status: 200, headers }) };
}

interface AuditState {
  entries: AuditEntry[];
  registryEntries: RegistryAuditEntry[];
}

interface HandlerOverrides {
  platform?: NonNullable<FakeClientOptions['GET']>;
  detail?: NonNullable<FakeClientOptions['GET']>;
  registry?: NonNullable<FakeClientOptions['GET']>;
}

function defaultPlatformGet(state: AuditState, query?: Record<string, unknown>): FakeResult {
  const actor = typeof query?.actor === 'string' ? query.actor : undefined;
  const action = typeof query?.action === 'string' ? query.action : undefined;
  const outcome = typeof query?.outcome === 'string' ? query.outcome : undefined;
  const createdFrom = typeof query?.createdFrom === 'string' ? query.createdFrom : undefined;
  const createdTo = typeof query?.createdTo === 'string' ? query.createdTo : undefined;
  const items = state.entries.filter((entry) => {
    if (actor && entry.actor !== actor) return false;
    if (action && entry.action !== action) return false;
    if (outcome && entry.outcome !== outcome) return false;
    if (createdFrom && Date.parse(entry.createdAt) < Date.parse(createdFrom)) return false;
    if (createdTo && Date.parse(entry.createdAt) > Date.parse(createdTo)) return false;
    return true;
  });
  return responseWithTotal(items, items.length);
}

function defaultDetailGet(state: AuditState, pathParams?: Record<string, unknown>): FakeResult {
  const id = String(pathParams?.id ?? '');
  const found = state.entries.find((entry) => entry.id === id);
  if (!found) {
    return tmfError(404, 'NotFound', 'Audit entry not found.', 'corr-detail-404');
  }
  return { data: found };
}

function defaultRegistryGet(state: AuditState): FakeResult {
  return responseWithTotal(state.registryEntries, state.registryEntries.length);
}

/** Fake identity-access and model-registry handlers for the audit screen. */
function createHandlers(state: AuditState, overrides: HandlerOverrides = {}): FakeClientOptions {
  return {
    GET: async (path, query, pathParams) => {
      if (path === '/auditEntry') {
        if (overrides.platform) return overrides.platform(path, query, pathParams);
        return defaultPlatformGet(state, query);
      }
      if (path === '/auditEntry/{id}') {
        if (overrides.detail) return overrides.detail(path, query, pathParams);
        return defaultDetailGet(state, pathParams);
      }
      if (path === '/registryAuditEntry') {
        if (overrides.registry) return overrides.registry(path, query, pathParams);
        return defaultRegistryGet(state);
      }
      return { data: [] };
    },
  };
}

function renderAudit(opts: { user?: StudioUser; clients?: FakeClientOptions } = {}) {
  return renderStudioProviders(<AuditTrailScreen />, {
    user: opts.user ?? ADMIN_USER,
    clients:
      opts.clients ?? createHandlers({ entries: baseEntries(), registryEntries: baseRegistryEntries() }),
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

async function expectNoViolations(container: HTMLElement = document.body) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((violation) => `${violation.id}: ${violation.description}`)).toEqual([]);
}

/** Local `datetime-local` representation of a UTC instant (TZ-independent tests). */
function localDateTimeInput(isoUtc: string): string {
  const date = new Date(isoUtc);
  const pad = (value: number) => String(value).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/* -------------------------------------------------------------------------- */
/* Format helpers                                                            */
/* -------------------------------------------------------------------------- */

describe('studio__audit_trail__format', () => {
  it('formatValue renders — for null/undefined and String for booleans and numbers', () => {
    expect(formatValue(null)).toBe('—');
    expect(formatValue(undefined)).toBe('—');
    expect(formatValue(true)).toBe('true');
    expect(formatValue(42)).toBe('42');
    expect(formatValue(0)).toBe('0');
    expect(formatValue('model-a')).toBe('model-a');
  });

  it('formatChangedField renders field: old → new with — for absent values', () => {
    expect(formatChangedField({ field: 'profileName', oldValue: 'reasoning', newValue: 'fast' })).toBe(
      'profileName: reasoning → fast',
    );
    expect(formatChangedField({ field: 'modelId', oldValue: null, newValue: 'model-b' })).toBe(
      'modelId: — → model-b',
    );
    expect(formatChangedField({ field: 'fallback', oldValue: 'fast', newValue: null })).toBe(
      'fallback: fast → —',
    );
  });

  it('formatTimestamp renders the ISO string verbatim and — when absent', () => {
    expect(formatTimestamp('2026-12-04T10:10:00Z')).toBe('2026-12-04T10:10:00Z');
    expect(formatTimestamp(null)).toBe('—');
    expect(formatTimestamp(undefined)).toBe('—');
    expect(formatTimestamp('')).toBe('—');
  });

  it('formatList renders — for an empty or absent list', () => {
    expect(formatList([])).toBe('—');
    expect(formatList(null)).toBe('—');
    expect(formatList(['a', 'b'])).toBe('a, b');
  });

  it('toUtcIso converts a local datetime to UTC ISO 8601 and omits empty or unparsable values', () => {
    expect(toUtcIso('')).toBe('');
    expect(toUtcIso('not a date')).toBe('');
    const local = '2026-12-04T10:05';
    const converted = toUtcIso(local);
    expect(converted).toBe(new Date(local).toISOString());
    expect(converted.endsWith('Z')).toBe(true);
    expect(toUtcIso('2026-12-04T10:05:00.000Z')).toBe('2026-12-04T10:05:00.000Z');
  });
});

/* -------------------------------------------------------------------------- */
/* Query mapping                                                             */
/* -------------------------------------------------------------------------- */

function PlatformAuditProbe({ filters }: { filters: PlatformAuditFilters }) {
  const query = usePlatformAuditEntries(filters);
  const state = query.isSuccess ? 'ready' : query.isError ? 'error' : 'pending';
  return <p data-testid="audit-probe">{state}</p>;
}

describe('studio__audit_trail__query_mapping', () => {
  function probeClients(): FakeClientOptions {
    return {
      GET: async (path) =>
        path === '/auditEntry' ? responseWithTotal([], 0) : { data: [] },
    };
  }

  it('trims actor/action and omits empty or unparsable filter values from the query', async () => {
    const rendered = renderStudioProviders(
      <PlatformAuditProbe
        filters={{
          actor: '  admin-demo-sub  ',
          action: '  assignment.create  ',
          outcome: 'denied',
          createdFrom: 'not-a-date',
          createdTo: '',
        }}
      />,
      { clients: probeClients(), endpoint: null },
    );
    await waitFor(() => expect(screen.getByTestId('audit-probe')).toHaveTextContent('ready'));
    const call = callAt(rendered.calls, 'GET', '/auditEntry');
    expect(call.query).toEqual({
      limit: 200,
      actor: 'admin-demo-sub',
      action: 'assignment.create',
      outcome: 'denied',
    });
    expect(call.query).not.toHaveProperty('createdFrom');
    expect(call.query).not.toHaveProperty('createdTo');
    rendered.unmount();
  });

  it('sends only limit for empty filters', async () => {
    const rendered = renderStudioProviders(<PlatformAuditProbe filters={EMPTY_AUDIT_FILTERS} />, {
      clients: probeClients(),
      endpoint: null,
    });
    await waitFor(() => expect(screen.getByTestId('audit-probe')).toHaveTextContent('ready'));
    const calls = callsOf(rendered.calls, 'GET', '/auditEntry');
    expect(calls).toHaveLength(1);
    expect(calls[0].query).toEqual({ limit: 200 });
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Screen states                                                             */
/* -------------------------------------------------------------------------- */

describe('studio__audit_trail__screen_states', () => {
  it('shows both loading states and no audit row while the reads are pending', async () => {
    let resolvePlatform: ((result: FakeResult) => void) | undefined;
    let resolveRegistry: ((result: FakeResult) => void) | undefined;
    const clients: FakeClientOptions = {
      GET: (path) => {
        if (path === '/auditEntry') {
          return new Promise<FakeResult>((resolve) => {
            resolvePlatform = resolve;
          });
        }
        if (path === '/registryAuditEntry') {
          return new Promise<FakeResult>((resolve) => {
            resolveRegistry = resolve;
          });
        }
        return Promise.resolve({ data: [] });
      },
    };
    const rendered = renderAudit({ clients });
    expect(screen.getByTestId('audit-trail-screen')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Audit trail' })).toBeInTheDocument();
    expect(screen.getByText(SCREEN_DESCRIPTION)).toBeInTheDocument();

    const platformSection = screen.getByTestId('audit-trail-platform');
    const registrySection = screen.getByTestId('audit-trail-registry');
    expect(within(platformSection).getByTestId('table-loading')).toBeInTheDocument();
    expect(within(registrySection).getByTestId('table-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('registry-audit-row-r-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-platform-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-registry-empty')).not.toBeInTheDocument();
    await expectNoViolations();

    resolvePlatform?.(responseWithTotal(baseEntries(), 2));
    resolveRegistry?.(responseWithTotal(baseRegistryEntries(), 2));
    await screen.findByTestId('audit-row-e-2');
    await screen.findByTestId('registry-audit-row-r-1');
    expect(screen.queryByTestId('table-loading')).not.toBeInTheDocument();
    await expectNoViolations();
    rendered.unmount();
  });

  it('lists platform audit entries newest first with actor, action, target, outcome, timestamp and correlation id', async () => {
    const rendered = renderAudit();
    await screen.findByTestId('audit-row-e-2');

    const rows = screen.getAllByTestId(/^audit-row-/).map((row) => row.getAttribute('data-testid'));
    expect(rows).toEqual(['audit-row-e-2', 'audit-row-e-1']);

    const e2 = screen.getByTestId('audit-row-e-2');
    expect(within(e2).getByTestId('audit-actor-e-2')).toHaveTextContent('admin-demo-sub');
    expect(within(e2).getByTestId('audit-action-e-2')).toHaveTextContent('assignment.create');
    expect(within(e2).getByTestId('audit-target-e-2')).toHaveTextContent(
      '9c4e8a1b-0000-4000-8000-000000000002',
    );
    const outcomeE2 = within(e2).getByTestId('audit-outcome-e-2');
    expect(outcomeE2).toHaveTextContent('success');
    expect(outcomeE2).toHaveAttribute('data-tone', 'success');
    expect(within(e2).getByTestId('audit-created-at-e-2')).toHaveTextContent('2026-12-04T10:10:00Z');
    expect(within(e2).getByTestId('audit-correlation-id-e-2')).toHaveTextContent('corr-b-2');
    expect(within(e2).getByTestId('audit-inspect-e-2')).toHaveAttribute(
      'aria-label',
      'Inspect audit entry e-2',
    );

    const e1 = screen.getByTestId('audit-row-e-1');
    expect(within(e1).getByTestId('audit-actor-e-1')).toHaveTextContent('pm-1');
    expect(within(e1).getByTestId('audit-action-e-1')).toHaveTextContent('request.denied');
    expect(within(e1).getByTestId('audit-target-e-1')).toHaveTextContent('customer-b');
    const outcomeE1 = within(e1).getByTestId('audit-outcome-e-1');
    expect(outcomeE1).toHaveTextContent('denied');
    expect(outcomeE1).toHaveAttribute('data-tone', 'danger');
    expect(within(e1).getByTestId('audit-created-at-e-1')).toHaveTextContent('2026-12-04T10:00:00Z');
    expect(within(e1).getByTestId('audit-correlation-id-e-1')).toHaveTextContent('corr-a-1');
    expect(within(e1).getByTestId('audit-inspect-e-1')).toHaveAttribute(
      'aria-label',
      'Inspect audit entry e-1',
    );

    expect(callAt(rendered.calls, 'GET', '/auditEntry').query).toEqual({ limit: 200 });
    await screen.findByTestId('registry-audit-row-r-1');
    expect(callAt(rendered.calls, 'GET', '/registryAuditEntry').query).toEqual({ limit: 200 });

    expect(screen.queryByTestId('audit-platform-footer')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-registry-footer')).not.toBeInTheDocument();
    await expectNoViolations();
  });

  it('shows the platform and registry empty states when the collections have no entries', async () => {
    renderAudit({
      clients: createHandlers({ entries: [], registryEntries: [] }),
    });
    const platformEmpty = await screen.findByTestId('audit-platform-empty');
    expect(within(platformEmpty).getByText('No audit entries match')).toBeInTheDocument();
    expect(within(platformEmpty).getByText('No platform audit entries yet.')).toBeInTheDocument();
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    const platformSection = screen.getByTestId('audit-trail-platform');
    expect(within(platformSection).getByTestId('table-empty')).toBeInTheDocument();

    const registryEmpty = await screen.findByTestId('audit-registry-empty');
    expect(within(registryEmpty).getByText('No registry audit entries yet')).toBeInTheDocument();
    expect(screen.queryByTestId('registry-audit-row-r-1')).not.toBeInTheDocument();
    const registrySection = screen.getByTestId('audit-trail-registry');
    expect(within(registrySection).getByTestId('table-empty')).toBeInTheDocument();
    await expectNoViolations();
  });

  it('shows the footer when the total exceeds the returned rows', async () => {
    const state: AuditState = { entries: baseEntries(), registryEntries: baseRegistryEntries() };
    const clients = createHandlers(state, {
      platform: async () => responseWithTotal(baseEntries(), 5),
      registry: async () => responseWithTotal(baseRegistryEntries(), 7),
    });
    renderAudit({ clients });
    await screen.findByTestId('audit-row-e-2');
    await screen.findByTestId('registry-audit-row-r-1');

    expect(screen.getByTestId('audit-platform-footer')).toHaveTextContent(
      'Showing the newest 200 of 5 audit entries.',
    );
    expect(screen.getByTestId('audit-registry-footer')).toHaveTextContent(
      'Showing the newest 200 of 7 registry audit entries.',
    );
    await expectNoViolations();
  });

  it('renders a retryable error with the server correlation id for a platform read failure and keeps the registry rows', async () => {
    const user = userEvent.setup();
    const state: AuditState = { entries: baseEntries(), registryEntries: baseRegistryEntries() };
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The platform audit log is temporarily unavailable.',
      correlationId: 'corr-platform-503',
    };
    let platformAttempts = 0;
    const base = createHandlers(state);
    const clients: FakeClientOptions = {
      GET: async (path, query, pathParams) => {
        if (path === '/auditEntry') {
          platformAttempts += 1;
          if (platformAttempts === 1) {
            return tmfError(503, server.reason, server.message, server.correlationId);
          }
          return defaultPlatformGet(state, query);
        }
        return base.GET ? base.GET(path, query, pathParams) : { data: [] };
      },
    };
    const rendered = renderAudit({ clients });

    const registrySection = await screen.findByTestId('audit-trail-registry');
    await screen.findByTestId('registry-audit-row-r-1');
    const platformSection = screen.getByTestId('audit-trail-platform');
    const errorState = await within(platformSection).findByTestId('error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(errorState).getByText(server.message)).toBeInTheDocument();
    expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
    expect(within(platformSection).queryByTestId('audit-platform-empty')).not.toBeInTheDocument();
    expect(within(platformSection).queryByTestId('table-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    expect(within(registrySection).getByTestId('registry-audit-row-r-2')).toBeInTheDocument();
    expect(within(registrySection).getByTestId('registry-audit-row-r-1')).toBeInTheDocument();
    await expectNoViolations();

    await user.click(within(errorState).getByTestId('error-retry'));
    await screen.findByTestId('audit-row-e-2');
    expect(within(platformSection).queryByTestId('error-state')).not.toBeInTheDocument();
    expect(screen.getByTestId('audit-row-e-1')).toBeInTheDocument();
    expect(within(registrySection).getByTestId('registry-audit-row-r-1')).toBeInTheDocument();
    expect(callsOf(rendered.calls, 'GET', '/auditEntry')).toHaveLength(2);
    expect(callsOf(rendered.calls, 'GET', '/auditEntry')[1].query).toEqual({ limit: 200 });
    expect(callsOf(rendered.calls, 'GET', '/registryAuditEntry')).toHaveLength(1);
    await expectNoViolations();
  });

  it('renders a retryable error with the server correlation id for a registry read failure and keeps the platform rows', async () => {
    const user = userEvent.setup();
    const state: AuditState = { entries: baseEntries(), registryEntries: baseRegistryEntries() };
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The model-registry audit log is temporarily unavailable.',
      correlationId: 'corr-registry-503',
    };
    let registryAttempts = 0;
    const base = createHandlers(state);
    const clients: FakeClientOptions = {
      GET: async (path, query, pathParams) => {
        if (path === '/registryAuditEntry') {
          registryAttempts += 1;
          if (registryAttempts === 1) {
            return tmfError(503, server.reason, server.message, server.correlationId);
          }
          return defaultRegistryGet(state);
        }
        return base.GET ? base.GET(path, query, pathParams) : { data: [] };
      },
    };
    const rendered = renderAudit({ clients });

    const platformSection = await screen.findByTestId('audit-trail-platform');
    await screen.findByTestId('audit-row-e-2');
    expect(screen.getByTestId('audit-row-e-1')).toBeInTheDocument();
    const registrySection = screen.getByTestId('audit-trail-registry');
    const errorState = await within(registrySection).findByTestId('error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(errorState).getByText(server.message)).toBeInTheDocument();
    expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
    expect(within(registrySection).queryByTestId('audit-registry-empty')).not.toBeInTheDocument();
    expect(within(registrySection).queryByTestId('table-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('registry-audit-row-r-1')).not.toBeInTheDocument();
    expect(within(platformSection).getByTestId('audit-row-e-2')).toBeInTheDocument();
    expect(within(platformSection).getByTestId('audit-row-e-1')).toBeInTheDocument();
    await expectNoViolations();

    await user.click(within(errorState).getByTestId('error-retry'));
    await screen.findByTestId('registry-audit-row-r-1');
    expect(within(registrySection).queryByTestId('error-state')).not.toBeInTheDocument();
    expect(screen.getByTestId('registry-audit-row-r-2')).toBeInTheDocument();
    expect(within(platformSection).getByTestId('audit-row-e-2')).toBeInTheDocument();
    expect(callsOf(rendered.calls, 'GET', '/registryAuditEntry')).toHaveLength(2);
    expect(callsOf(rendered.calls, 'GET', '/auditEntry')).toHaveLength(1);
    await expectNoViolations();
  });

  it('renders a retryable error state when a read returns the non-JSON 200 SPA fallback', async () => {
    const clients: FakeClientOptions = {
      GET: async (path) => {
        if (path === '/auditEntry') {
          return { data: '<!doctype html><html><body>SPA fallback</body></html>' };
        }
        if (path === '/registryAuditEntry') {
          return { data: '<!doctype html><html><body>SPA fallback</body></html>' };
        }
        return { data: [] };
      },
    };
    renderAudit({ clients });
    const platformSection = await screen.findByTestId('audit-trail-platform');
    const platformError = await within(platformSection).findByTestId('error-state');
    expect(within(platformError).getByText(/not a JSON array/)).toBeInTheDocument();
    expect(within(platformError).getByText(/identity-access auditEntry/)).toBeInTheDocument();
    expect(within(platformError).queryByTestId('error-correlation-id')).not.toBeInTheDocument();
    expect(within(platformError).getByTestId('error-retry')).toBeInTheDocument();
    expect(within(platformSection).queryByTestId('audit-platform-empty')).not.toBeInTheDocument();
    expect(within(platformSection).queryByTestId('table-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();

    const registrySection = screen.getByTestId('audit-trail-registry');
    const registryError = await within(registrySection).findByTestId('error-state');
    expect(within(registryError).getByText(/not a JSON array/)).toBeInTheDocument();
    expect(within(registryError).getByText(/model-registry registryAuditEntry/)).toBeInTheDocument();
    expect(within(registryError).queryByTestId('error-correlation-id')).not.toBeInTheDocument();
    expect(within(registryError).getByTestId('error-retry')).toBeInTheDocument();
    expect(within(registrySection).queryByTestId('audit-registry-empty')).not.toBeInTheDocument();
    expect(within(registrySection).queryByTestId('table-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('registry-audit-row-r-1')).not.toBeInTheDocument();
    await expectNoViolations();
  });

  it('renders a screen-level access refused with the server reason and correlation id when the platform read is 403 and clears the admin cache', async () => {
    const server = {
      reason: 'Forbidden',
      message: 'Policy denied the platform audit read.',
      correlationId: 'corr-platform-403',
    };
    const state: AuditState = { entries: baseEntries(), registryEntries: baseRegistryEntries() };
    const base = createHandlers(state);
    const clients: FakeClientOptions = {
      GET: async (path, query, pathParams) => {
        if (path === '/auditEntry') {
          return tmfError(403, server.reason, server.message, server.correlationId);
        }
        return base.GET ? base.GET(path, query, pathParams) : { data: [] };
      },
    };
    const rendered = renderAudit({ clients });
    const refused = await screen.findByTestId('audit-trail-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.getByTestId('audit-trail-screen')).toBeInTheDocument();
    expect(screen.queryByTestId('audit-trail-platform')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-trail-registry')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('registry-audit-row-r-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-platform-empty')).not.toBeInTheDocument();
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

  it('renders a screen-level access refused when the registry read is 403 even though the platform rows load', async () => {
    const server = {
      reason: 'Forbidden',
      message: 'Policy denied the registry audit read.',
      correlationId: 'corr-registry-403',
    };
    const state: AuditState = { entries: baseEntries(), registryEntries: baseRegistryEntries() };
    const base = createHandlers(state);
    const clients: FakeClientOptions = {
      GET: async (path, query, pathParams) => {
        if (path === '/registryAuditEntry') {
          return tmfError(403, server.reason, server.message, server.correlationId);
        }
        return base.GET ? base.GET(path, query, pathParams) : { data: [] };
      },
    };
    const rendered = renderAudit({ clients });
    const refused = await screen.findByTestId('audit-trail-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('audit-trail-platform')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-trail-registry')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('registry-audit-row-r-1')).not.toBeInTheDocument();
    await waitFor(() => {
      const adminQueries = rendered.queryClient
        .getQueryCache()
        .getAll()
        .filter((query) => query.queryKey[0] === 'admin');
      expect(adminQueries).toHaveLength(0);
    });
    await expectNoViolations();
  });

  it('renders the delivered access-refused naming admin with zero requests when the caller lacks the admin role', async () => {
    const rendered = renderAudit({ user: CATALOG_MANAGER });
    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-message')).toHaveTextContent(
      'This screen requires one of these roles: admin.',
    );
    expect(screen.queryByTestId('audit-trail-screen')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('table-loading')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);
    await expectNoViolations();
  });
});

/* -------------------------------------------------------------------------- */
/* Filters                                                                   */
/* -------------------------------------------------------------------------- */

describe('studio__audit_trail__filters', () => {
  it('typing in the filters issues no read and Apply sends trimmed actor/action and the chosen outcome', async () => {
    const user = userEvent.setup();
    const rendered = renderAudit();
    await screen.findByTestId('audit-row-e-2');
    expect(callsOf(rendered.calls, 'GET', '/auditEntry')).toHaveLength(1);

    const form = screen.getByTestId('audit-filters-form');
    await user.type(within(form).getByTestId('audit-filter-actor'), '  admin-demo-sub  ');
    await user.type(within(form).getByTestId('audit-filter-action'), '  assignment.create  ');
    await user.selectOptions(within(form).getByTestId('audit-filter-outcome'), 'success');

    // Typing alone issues no read: only the initial mount read exists.
    expect(callsOf(rendered.calls, 'GET', '/auditEntry')).toHaveLength(1);

    await user.click(within(form).getByTestId('audit-filters-apply'));
    await waitFor(() => expect(callsOf(rendered.calls, 'GET', '/auditEntry')).toHaveLength(2));
    const applied = callAt(rendered.calls, 'GET', '/auditEntry', 1);
    expect(applied.query).toEqual({
      limit: 200,
      actor: 'admin-demo-sub',
      action: 'assignment.create',
      outcome: 'success',
    });
    expect(applied.query).not.toHaveProperty('createdFrom');
    expect(applied.query).not.toHaveProperty('createdTo');

    await waitFor(() => expect(screen.queryByTestId('audit-row-e-1')).not.toBeInTheDocument());
    expect(screen.getByTestId('audit-row-e-2')).toBeInTheDocument();
    await expectNoViolations();
  });

  it('filtering by outcome narrows the list, is passed to the read, and Clear resets draft and applied filters', async () => {
    const user = userEvent.setup();
    const rendered = renderAudit();
    await screen.findByTestId('audit-row-e-2');

    const form = screen.getByTestId('audit-filters-form');
    await user.selectOptions(within(form).getByTestId('audit-filter-outcome'), 'denied');
    expect(callsOf(rendered.calls, 'GET', '/auditEntry')).toHaveLength(1);

    await user.click(within(form).getByTestId('audit-filters-apply'));
    await waitFor(() => expect(callsOf(rendered.calls, 'GET', '/auditEntry')).toHaveLength(2));
    expect(callAt(rendered.calls, 'GET', '/auditEntry', 1).query).toEqual({
      limit: 200,
      outcome: 'denied',
    });
    await waitFor(() => expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument());
    expect(screen.getByTestId('audit-row-e-1')).toBeInTheDocument();
    await expectNoViolations();

    await user.click(within(form).getByTestId('audit-filters-clear'));
    await waitFor(() => expect(callsOf(rendered.calls, 'GET', '/auditEntry')).toHaveLength(3));
    expect(callAt(rendered.calls, 'GET', '/auditEntry', 2).query).toEqual({ limit: 200 });
    expect(within(form).getByTestId('audit-filter-actor')).toHaveValue('');
    expect(within(form).getByTestId('audit-filter-action')).toHaveValue('');
    expect(within(form).getByTestId('audit-filter-outcome')).toHaveValue('');
    expect(within(form).getByTestId('audit-filter-created-from')).toHaveValue('');
    expect(within(form).getByTestId('audit-filter-created-to')).toHaveValue('');

    await waitFor(() => expect(screen.getByTestId('audit-row-e-2')).toBeInTheDocument());
    expect(screen.getByTestId('audit-row-e-1')).toBeInTheDocument();
    await expectNoViolations();
  });

  it('sends actor, action and the UTC-converted time window to the read', async () => {
    const user = userEvent.setup();
    const rendered = renderAudit();
    await screen.findByTestId('audit-row-e-2');

    const form = screen.getByTestId('audit-filters-form');
    const localFrom = localDateTimeInput('2026-12-04T10:05:00Z');
    const localTo = localDateTimeInput('2026-12-04T10:15:00Z');
    await user.type(within(form).getByTestId('audit-filter-actor'), 'admin-demo-sub');
    await user.type(within(form).getByTestId('audit-filter-action'), 'assignment.create');
    fireEvent.change(within(form).getByTestId('audit-filter-created-from'), {
      target: { value: localFrom },
    });
    fireEvent.change(within(form).getByTestId('audit-filter-created-to'), {
      target: { value: localTo },
    });

    await user.click(within(form).getByTestId('audit-filters-apply'));
    await waitFor(() => expect(callsOf(rendered.calls, 'GET', '/auditEntry')).toHaveLength(2));
    const applied = callAt(rendered.calls, 'GET', '/auditEntry', 1);
    const expectedFrom = new Date(localFrom).toISOString();
    const expectedTo = new Date(localTo).toISOString();
    expect(applied.query).toEqual({
      limit: 200,
      actor: 'admin-demo-sub',
      action: 'assignment.create',
      createdFrom: expectedFrom,
      createdTo: expectedTo,
    });
    expect(expectedFrom.endsWith('Z')).toBe(true);
    expect(expectedTo.endsWith('Z')).toBe(true);
    expect(applied.query).not.toHaveProperty('outcome');

    await waitFor(() => expect(screen.queryByTestId('audit-row-e-1')).not.toBeInTheDocument());
    expect(screen.getByTestId('audit-row-e-2')).toBeInTheDocument();
    await expectNoViolations();
  });

  it('shows the filtered empty-state description when no entry matches the applied filters', async () => {
    const user = userEvent.setup();
    renderAudit();
    await screen.findByTestId('audit-row-e-2');

    const form = screen.getByTestId('audit-filters-form');
    await user.selectOptions(within(form).getByTestId('audit-filter-outcome'), 'failed');
    await user.click(within(form).getByTestId('audit-filters-apply'));

    const platformSection = screen.getByTestId('audit-trail-platform');
    const empty = await within(platformSection).findByTestId('audit-platform-empty');
    expect(within(empty).getByText('No audit entries match')).toBeInTheDocument();
    expect(within(empty).getByText('No platform audit entries match these filters.')).toBeInTheDocument();
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-row-e-1')).not.toBeInTheDocument();
    expect(within(platformSection).getByTestId('table-empty')).toBeInTheDocument();
    await expectNoViolations();
  });
});

/* -------------------------------------------------------------------------- */
/* Inspect one entry                                                         */
/* -------------------------------------------------------------------------- */

describe('studio__audit_trail__detail', () => {
  it('opens one entry with the detail read, shows its full record, and closes on Escape', async () => {
    const user = userEvent.setup();
    let resolveDetail: ((result: FakeResult) => void) | undefined;
    const state: AuditState = { entries: baseEntries(), registryEntries: baseRegistryEntries() };
    const clients = createHandlers(state, {
      detail: () =>
        new Promise<FakeResult>((resolve) => {
          resolveDetail = resolve;
        }),
    });
    const rendered = renderAudit({ clients });
    await screen.findByTestId('audit-row-e-2');

    // The detail read is issued only while the dialog is open.
    expect(callsOf(rendered.calls, 'GET', '/auditEntry/{id}')).toHaveLength(0);

    await user.click(screen.getByTestId('audit-inspect-e-2'));
    const dialog = await screen.findByTestId('audit-detail-dialog');
    expect(within(dialog).getByTestId('audit-detail-loading')).toBeInTheDocument();
    await expectNoViolations();

    resolveDetail?.({ data: auditEntryFixture({ id: 'e-2' }) });
    await waitFor(() =>
      expect(within(dialog).getByTestId('audit-detail-actor')).toHaveTextContent('admin-demo-sub'),
    );
    expect(within(dialog).getByTestId('audit-detail-actor-kind')).toHaveTextContent('user');
    expect(within(dialog).getByTestId('audit-detail-action')).toHaveTextContent('assignment.create');
    expect(within(dialog).getByTestId('audit-detail-target')).toHaveTextContent(
      '9c4e8a1b-0000-4000-8000-000000000002',
    );
    const outcome = within(dialog).getByTestId('audit-detail-outcome');
    expect(outcome).toHaveTextContent('success');
    expect(outcome).toHaveAttribute('data-tone', 'success');
    expect(within(dialog).getByTestId('audit-detail-correlation-id')).toHaveTextContent('corr-b-2');
    expect(within(dialog).getByTestId('audit-detail-created-at')).toHaveTextContent(
      '2026-12-04T10:10:00Z',
    );

    const detailCalls = callsOf(rendered.calls, 'GET', '/auditEntry/{id}');
    expect(detailCalls).toHaveLength(1);
    expect(detailCalls[0].pathParams).toEqual({ id: 'e-2' });
    await expectNoViolations();

    await user.keyboard('{Escape}');
    await waitFor(() =>
      expect(screen.queryByTestId('audit-detail-dialog')).not.toBeInTheDocument(),
    );
    expect(callsOf(rendered.calls, 'GET', '/auditEntry/{id}')).toHaveLength(1);
  });

  it('renders audit-detail-not-found with no error state when the detail read is 404', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'NotFound',
      message: 'Audit entry not found.',
      correlationId: 'corr-detail-404',
    };
    const state: AuditState = { entries: baseEntries(), registryEntries: baseRegistryEntries() };
    const clients = createHandlers(state, {
      detail: async () => tmfError(404, server.reason, server.message, server.correlationId),
    });
    renderAudit({ clients });
    await screen.findByTestId('audit-row-e-2');

    await user.click(screen.getByTestId('audit-inspect-e-2'));
    const dialog = await screen.findByTestId('audit-detail-dialog');
    const notFound = await within(dialog).findByTestId('audit-detail-not-found');
    expect(notFound).toHaveTextContent('Audit entry not found');
    expect(within(dialog).queryByTestId('audit-detail-error-state')).not.toBeInTheDocument();
    expect(within(dialog).queryByTestId('error-state')).not.toBeInTheDocument();
    await expectNoViolations();
  });

  it('renders a retryable error with the server correlation id for a detail failure and retries that entry only', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The audit entry read is temporarily unavailable.',
      correlationId: 'corr-detail-503',
    };
    const state: AuditState = { entries: baseEntries(), registryEntries: baseRegistryEntries() };
    let detailAttempts = 0;
    const clients = createHandlers(state, {
      detail: async () => {
        detailAttempts += 1;
        if (detailAttempts === 1) {
          return tmfError(503, server.reason, server.message, server.correlationId);
        }
        return { data: auditEntryFixture({ id: 'e-2' }) };
      },
    });
    const rendered = renderAudit({ clients });
    await screen.findByTestId('audit-row-e-2');

    await user.click(screen.getByTestId('audit-inspect-e-2'));
    const dialog = await screen.findByTestId('audit-detail-dialog');
    const errorState = await within(dialog).findByTestId('audit-detail-error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(errorState).getByText(server.message)).toBeInTheDocument();
    expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
    await expectNoViolations();

    await user.click(within(errorState).getByTestId('error-retry'));
    await waitFor(() =>
      expect(within(dialog).getByTestId('audit-detail-actor')).toHaveTextContent('admin-demo-sub'),
    );
    expect(callsOf(rendered.calls, 'GET', '/auditEntry/{id}')).toHaveLength(2);
    expect(callsOf(rendered.calls, 'GET', '/auditEntry')).toHaveLength(1);
    expect(callsOf(rendered.calls, 'GET', '/registryAuditEntry')).toHaveLength(1);
    await expectNoViolations();
  });

  it('renders the screen-level access refused with the server reason and correlation id when the detail read is 403', async () => {
    const user = userEvent.setup();
    const server = {
      reason: 'Forbidden',
      message: 'Policy denied the audit entry read.',
      correlationId: 'corr-detail-403',
    };
    const state: AuditState = { entries: baseEntries(), registryEntries: baseRegistryEntries() };
    const clients = createHandlers(state, {
      detail: async () => tmfError(403, server.reason, server.message, server.correlationId),
    });
    const rendered = renderAudit({ clients });
    await screen.findByTestId('audit-row-e-2');

    await user.click(screen.getByTestId('audit-inspect-e-2'));
    const refused = await screen.findByTestId('audit-trail-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('audit-detail-dialog')).not.toBeInTheDocument();
    expect(screen.queryByTestId('audit-row-e-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('registry-audit-row-r-1')).not.toBeInTheDocument();
    await waitFor(() => {
      const adminQueries = rendered.queryClient
        .getQueryCache()
        .getAll()
        .filter((query) => query.queryKey[0] === 'admin');
      expect(adminQueries).toHaveLength(0);
    });
    await expectNoViolations();
  });
});

/* -------------------------------------------------------------------------- */
/* Model-registry audit list                                                 */
/* -------------------------------------------------------------------------- */

describe('studio__audit_trail__registry_list', () => {
  it('shows registry audit entries with changed fields old → new and no credential value', async () => {
    renderAudit();
    const registrySection = await screen.findByTestId('audit-trail-registry');
    await within(registrySection).findByTestId('registry-audit-row-r-1');

    const rows = within(registrySection)
      .getAllByTestId(/^registry-audit-row-/)
      .map((row) => row.getAttribute('data-testid'));
    expect(rows).toEqual(['registry-audit-row-r-2', 'registry-audit-row-r-1']);

    const r2 = within(registrySection).getByTestId('registry-audit-row-r-2');
    expect(within(r2).getByTestId('registry-audit-actor-r-2')).toHaveTextContent('admin-user-sub');
    expect(within(r2).getByTestId('registry-audit-action-r-2')).toHaveTextContent('profile.update');
    expect(within(r2).getByTestId('registry-audit-target-type-r-2')).toHaveTextContent('modelProfile');
    expect(within(r2).getByTestId('registry-audit-target-name-r-2')).toHaveTextContent('reasoning');
    expect(within(r2).getByTestId('registry-audit-change-r-2-0')).toHaveTextContent(
      'modelId: model-a → model-b',
    );
    expect(within(r2).getByTestId('registry-audit-changed-fields-r-2')).toHaveTextContent(
      'modelId: model-a → model-b',
    );
    expect(within(r2).getByTestId('registry-audit-correlation-id-r-2')).toHaveTextContent('corr-2');
    expect(within(r2).getByTestId('registry-audit-created-at-r-2')).toHaveTextContent(
      '2026-12-08T10:30:00Z',
    );

    const r1 = within(registrySection).getByTestId('registry-audit-row-r-1');
    expect(within(r1).getByTestId('registry-audit-actor-r-1')).toHaveTextContent('admin-user-sub');
    expect(within(r1).getByTestId('registry-audit-action-r-1')).toHaveTextContent('binding.rebind');
    expect(within(r1).getByTestId('registry-audit-target-type-r-1')).toHaveTextContent(
      'agentModelBinding',
    );
    expect(within(r1).getByTestId('registry-audit-target-name-r-1')).toHaveTextContent('order-intake');
    expect(within(r1).getByTestId('registry-audit-change-r-1-0')).toHaveTextContent(
      'profileName: reasoning → fast',
    );
    expect(within(r1).getByTestId('registry-audit-correlation-id-r-1')).toHaveTextContent(
      'corr-rebind-123',
    );
    expect(within(r1).getByTestId('registry-audit-created-at-r-1')).toHaveTextContent(
      '2026-12-08T10:20:00Z',
    );

    expect(document.querySelectorAll('input[type="password"]')).toHaveLength(0);
    await expectNoViolations();
  });

  it('renders — for a registry entry with a null target name and empty changed fields', async () => {
    const state: AuditState = {
      entries: baseEntries(),
      registryEntries: [
        registryAuditEntryFixture({
          id: 'r-3',
          targetName: null,
          changedFields: [],
        }),
      ],
    };
    renderAudit({ clients: createHandlers(state) });
    const row = await screen.findByTestId('registry-audit-row-r-3');
    expect(within(row).getByTestId('registry-audit-target-name-r-3')).toHaveTextContent('—');
    expect(within(row).getByTestId('registry-audit-changed-fields-r-3')).toHaveTextContent('—');
    expect(within(row).queryByTestId('registry-audit-change-r-3-0')).not.toBeInTheDocument();
    await expectNoViolations();
  });
});
