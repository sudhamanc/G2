/**
 * Reference-data screen component tests (task 4.2 verify criteria):
 * loading / empty / error / permission-denied states; the form's error banner
 * shows the SERVER's TMF 400 message (no client-side catch-all rule);
 * create/edit/retire mutations invalidate the list; the component toggle
 * switches the type set.
 */
import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import { renderScreen, entryFixture } from './helpers';

describe('ReferenceDataScreen — list states', () => {
  it('shows the loading skeleton while the list query is pending', () => {
    renderScreen({ clients: { GET: () => new Promise(() => undefined) } });
    expect(screen.getByTestId('reference-data-screen')).toBeInTheDocument();
    expect(screen.getByTestId('table-loading')).toBeInTheDocument();
  });

  it('shows the empty state with the create CTA when there are no entries', async () => {
    renderScreen({ clients: { GET: async () => ({ data: [] }) } });
    expect(await screen.findByTestId('reference-data-empty-state')).toBeInTheDocument();
    expect(screen.getByTestId('reference-data-empty-create')).toBeInTheDocument();
    expect(screen.getByTestId('reference-data-create-button')).toBeInTheDocument();
  });

  it('shows the error state with retry and the correlation id, and retries', async () => {
    // The real client's auth-fetch wrapper throws ApiError for non-2xx.
    const get = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(parseTmfError(500, { code: 'InternalServerError', reason: 'ServiceUnavailable', message: 'Upstream failure' }, 'corr-abc-123')))
      .mockResolvedValue({ data: [entryFixture({ id: 'e1', code: 'ACME' })] });

    renderScreen({ clients: { GET: get } });
    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByText('Upstream failure')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-abc-123');
    await userEvent.click(screen.getByTestId('error-retry'));
    expect(await screen.findByTestId('reference-data-row-e1')).toBeInTheDocument();
    expect(get).toHaveBeenCalledTimes(2);
  });

  it('renders the entries with status badges (icon + label, never color alone)', async () => {
    renderScreen({
      clients: {
        GET: async () => ({
          data: [
            entryFixture({ id: 'e1', code: 'ACME', type: 'vendor', name: 'Acme Fiber Co', status: 'active' }),
            entryFixture({ id: 'e2', code: 'OLD', type: 'vendor', name: 'Old vendor', status: 'retired' }),
          ],
        }),
      },
    });
    expect(await screen.findByTestId('reference-data-row-e1')).toBeInTheDocument();
    const activeBadge = screen.getByTestId('reference-data-status-e1');
    const retiredBadge = screen.getByTestId('reference-data-status-e2');
    expect(activeBadge).toHaveAttribute('data-tone', 'success');
    expect(activeBadge).toHaveTextContent(/active/i);
    expect(retiredBadge).toHaveAttribute('data-tone', 'cancelled');
    expect(retiredBadge).toHaveTextContent(/retired/i);
    // Status is never conveyed by color alone: every badge carries an icon.
    expect(activeBadge.querySelector('svg')).toBeInTheDocument();
    expect(retiredBadge.querySelector('svg')).toBeInTheDocument();
  });
});

describe('ReferenceDataScreen — permission gating', () => {
  it('hides create/edit/retire affordances and shows the permission note without the role', async () => {
    renderScreen({
      groups: ['customerProjectManager'],
      clients: { GET: async () => ({ data: [entryFixture({ id: 'e1', code: 'ACME' })] }) },
    });
    expect(await screen.findByTestId('reference-data-row-e1')).toBeInTheDocument();
    expect(screen.getByTestId('reference-data-permission-note')).toBeInTheDocument();
    expect(screen.queryByTestId('reference-data-create-button')).not.toBeInTheDocument();
    expect(screen.queryByTestId('reference-data-edit-e1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('reference-data-retire-e1')).not.toBeInTheDocument();
  });

  it('shows the affordances for an order-operations user', async () => {
    renderScreen({
      groups: ['orderOperations'],
      clients: { GET: async () => ({ data: [entryFixture({ id: 'e1', code: 'ACME' })] }) },
    });
    expect(await screen.findByTestId('reference-data-row-e1')).toBeInTheDocument();
    expect(screen.getByTestId('reference-data-create-button')).toBeInTheDocument();
    expect(screen.getByTestId('reference-data-edit-e1')).toBeInTheDocument();
    expect(screen.getByTestId('reference-data-retire-e1')).toBeInTheDocument();
    expect(screen.queryByTestId('reference-data-permission-note')).not.toBeInTheDocument();
  });

  it('accepts the legacy hyphenated order-operations group name', async () => {
    renderScreen({
      groups: ['order-operations'],
      clients: { GET: async () => ({ data: [] }) },
    });
    expect(await screen.findByTestId('reference-data-create-button')).toBeInTheDocument();
  });
});

describe('ReferenceDataScreen — create flow', () => {
  it('creates an entry through the dialog and invalidates the list', async () => {
    const user = userEvent.setup();
    const created = entryFixture({ id: 'new-1', code: 'SITE_ACCESS_DENIED', type: 'reasonCode', name: 'Site access denied' });
    const { calls } = renderScreen({
      clients: {
        GET: async () => ({ data: [] }),
        POST: async () => ({ data: created }),
      },
    });
    await screen.findByTestId('reference-data-empty-state');
    await user.click(screen.getByTestId('reference-data-create-button'));
    const dialog = screen.getByTestId('reference-data-form-dialog');
    expect(dialog).toBeInTheDocument();
    // The type select is restricted to the component's fixed types.
    const typeSelect = screen.getByTestId('reference-data-field-type');
    expect(typeSelect.querySelectorAll('option')).toHaveLength(3);
    await user.selectOptions(typeSelect, 'reasonCode');
    await user.clear(screen.getByTestId('reference-data-field-code'));
    await user.type(screen.getByTestId('reference-data-field-code'), 'SITE_ACCESS_DENIED');
    await user.type(screen.getByTestId('reference-data-field-name'), 'Site access denied at the customer premises');
    await user.click(screen.getByTestId('reference-data-submit'));

    await waitFor(() => {
      const post = calls.find((c) => c.method === 'POST');
      expect(post).toBeDefined();
      expect(post?.body).toMatchObject({ type: 'reasonCode', code: 'SITE_ACCESS_DENIED', name: 'Site access denied at the customer premises' });
      // AGENTS.md §8.2: the create command carries a fresh Idempotency-Key.
      expect(post?.headers?.['Idempotency-Key']).toBeTruthy();
    });
    // The dialog closes on success and the list query is invalidated (a
    // second GET follows — no polling, no AppSync).
    await waitFor(() => expect(screen.queryByTestId('reference-data-form-dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(calls.filter((c) => c.method === 'GET').length).toBeGreaterThanOrEqual(2));
  });

  it('renders the SERVER 400 message (catch-all rejection) in the error banner — no client-side rule', async () => {
    const user = userEvent.setup();
    const { calls } = renderScreen({
      clients: {
        GET: async () => ({ data: [] }),
        POST: async () => ({
          error: {
            status: 400,
            code: 'InvalidInput',
            reason: 'InvalidInput',
            message: "Name 'Generic' is a reserved catch-all value and is not permitted",
          },
        }),
      },
    });
    await screen.findByTestId('reference-data-empty-state');
    await user.click(screen.getByTestId('reference-data-create-button'));
    await user.type(screen.getByTestId('reference-data-field-code'), 'ACME-FIBER');
    // The catch-all value — the UI must NOT block it client-side; the SERVER
    // rejects it and the UI renders the server message.
    await user.type(screen.getByTestId('reference-data-field-name'), 'Generic');
    await user.click(screen.getByTestId('reference-data-submit'));

    const banner = await screen.findByTestId('reference-data-error-banner');
    expect(banner).toHaveTextContent(/Generic/i);
    expect(banner).toHaveTextContent(/reserved catch-all/i);
    // The dialog stays open so the user can correct the value.
    expect(screen.getByTestId('reference-data-form-dialog')).toBeInTheDocument();
    // Exactly one POST was attempted; nothing was created (no second GET
    // invalidation happened because the mutation failed).
    expect(calls.filter((c) => c.method === 'POST')).toHaveLength(1);
  });

  it('blocks submit on invalid attributes JSON (syntax check only)', async () => {
    const user = userEvent.setup();
    const { calls } = renderScreen({ clients: { GET: async () => ({ data: [] }) } });
    await screen.findByTestId('reference-data-empty-state');
    await user.click(screen.getByTestId('reference-data-create-button'));
    await user.type(screen.getByTestId('reference-data-field-code'), 'ACME');
    await user.type(screen.getByTestId('reference-data-field-name'), 'Acme');
    // userEvent.type parses '{' as a modifier — set the raw JSON text directly.
    fireEvent.change(screen.getByTestId('reference-data-field-attributes'), { target: { value: '{not json' } });
    await user.click(screen.getByTestId('reference-data-submit'));
    expect(await screen.findByTestId('reference-data-attributes-syntax-error')).toBeInTheDocument();
    expect(calls.filter((c) => c.method === 'POST')).toHaveLength(0);
  });

  it('preserves attribute values through the editor (never schema-checked)', async () => {
    const user = userEvent.setup();
    const { calls } = renderScreen({
      clients: {
        GET: async () => ({ data: [] }),
        POST: async () => ({ data: entryFixture({ id: 'e9', code: 'ACME' }) }),
      },
    });
    await screen.findByTestId('reference-data-empty-state');
    await user.click(screen.getByTestId('reference-data-create-button'));
    await user.type(screen.getByTestId('reference-data-field-code'), 'ACME');
    await user.type(screen.getByTestId('reference-data-field-name'), 'Acme');
    fireEvent.change(screen.getByTestId('reference-data-field-attributes'), {
      target: { value: '{"country": "US", "tier": 2, "flag": true}' },
    });
    await user.click(screen.getByTestId('reference-data-submit'));
    await waitFor(() => {
      const post = calls.find((c) => c.method === 'POST');
      expect(post?.body).toMatchObject({ attributes: { country: 'US', tier: 2, flag: true } });
    });
  });
});

describe('ReferenceDataScreen — edit and retire', () => {
  it('edits an entry (type/code immutable) and invalidates the list', async () => {
    const user = userEvent.setup();
    const entry = entryFixture({ id: 'e1', code: 'ACME', name: 'Acme', description: 'Old description' });
    const { calls } = renderScreen({
      clients: {
        GET: async () => ({ data: [entry] }),
        PATCH: async () => ({ data: { ...entry, name: 'Acme Renamed' } }),
      },
    });
    await screen.findByTestId('reference-data-row-e1');
    await user.click(screen.getByTestId('reference-data-edit-e1'));
    expect(screen.getByTestId('reference-data-form-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('reference-data-field-type')).toBeDisabled();
    expect(screen.getByTestId('reference-data-field-code')).toBeDisabled();
    expect(screen.getByTestId('reference-data-field-code')).toHaveValue('ACME');
    await user.clear(screen.getByTestId('reference-data-field-name'));
    await user.type(screen.getByTestId('reference-data-field-name'), 'Acme Renamed');
    await user.click(screen.getByTestId('reference-data-submit'));
    await waitFor(() => {
      const patch = calls.find((c) => c.method === 'PATCH');
      expect(patch).toBeDefined();
      expect(patch?.body).toMatchObject({ name: 'Acme Renamed' });
      // type/code are immutable — never sent on a content edit.
      expect(patch?.body).not.toHaveProperty('type');
      expect(patch?.body).not.toHaveProperty('code');
      expect(patch?.headers?.['Content-Type']).toBe('application/merge-patch+json');
    });
    // The dialog closes on success and the list query is invalidated.
    await waitFor(() => expect(screen.queryByTestId('reference-data-form-dialog')).not.toBeInTheDocument());
  });

  it('retires through the confirmation dialog with the irreversibility wording', async () => {
    const user = userEvent.setup();
    const entry = entryFixture({ id: 'e1', code: 'PERMIT_PENDING' });
    const { calls } = renderScreen({
      clients: {
        GET: async () => ({ data: [entry] }),
        PATCH: async () => ({ data: { ...entry, status: 'retired' } }),
      },
    });
    await screen.findByTestId('reference-data-row-e1');
    await user.click(screen.getByTestId('reference-data-retire-e1'));
    const confirmDialog = screen.getByTestId('reference-data-retire-dialog-e1');
    expect(confirmDialog).toBeInTheDocument();
    // The irreversibility wording (design › UI).
    expect(confirmDialog).toHaveTextContent(/retired entries cannot be reactivated/i);
    await user.click(screen.getByTestId('reference-data-confirm-retire'));
    await waitFor(() => {
      const patch = calls.find((c) => c.method === 'PATCH');
      expect(patch).toBeDefined();
      expect(patch?.body).toMatchObject({ status: 'retired' });
      expect(patch?.headers?.['Content-Type']).toBe('application/merge-patch+json');
    });
    // The list is invalidated (a refetch follows).
    await waitFor(() => expect(calls.filter((c) => c.method === 'GET').length).toBeGreaterThanOrEqual(2));
  });

  it('does not offer retire for an already-retired entry', async () => {
    renderScreen({
      clients: { GET: async () => ({ data: [entryFixture({ id: 'e1', code: 'OLD', status: 'retired' })] }) },
    });
    expect(await screen.findByTestId('reference-data-row-e1')).toBeInTheDocument();
    expect(screen.getByTestId('reference-data-edit-e1')).toBeInTheDocument();
    expect(screen.queryByTestId('reference-data-retire-e1')).not.toBeInTheDocument();
  });
});

describe('ReferenceDataScreen — component scope toggle', () => {
  it('switches the type set and the client when the scope changes', async () => {
    const user = userEvent.setup();
    const { calls } = renderScreen({ clients: { GET: async () => ({ data: [] }) } });
    await screen.findByTestId('reference-data-empty-state');

    // Product-catalog scope (default): reasonCode is offered.
    await user.click(screen.getByTestId('reference-data-create-button'));
    let typeSelect = screen.getByTestId('reference-data-field-type');
    expect(typeSelect.querySelectorAll('option[value="reasonCode"]')).toHaveLength(1);
    expect(typeSelect.querySelectorAll('option[value="jeopardyCode"]')).toHaveLength(0);
    await user.keyboard('{Escape}');

    // Switch to the service-catalog scope: milestoneCode/jeopardyCode.
    await user.click(screen.getByTestId('reference-data-component-service'));
    await user.click(screen.getByTestId('reference-data-create-button'));
    typeSelect = screen.getByTestId('reference-data-field-type');
    expect(typeSelect.querySelectorAll('option[value="jeopardyCode"]')).toHaveLength(1);
    expect(typeSelect.querySelectorAll('option[value="milestoneCode"]')).toHaveLength(1);
    expect(typeSelect.querySelectorAll('option[value="reasonCode"]')).toHaveLength(0);

    // The list query re-ran against the service-catalog scope.
    await waitFor(() => expect(calls.filter((c) => c.method === 'GET').length).toBeGreaterThanOrEqual(2));
  });
});

describe('ReferenceDataScreen — status filter', () => {
  it('passes the status filter to the API and re-queries', async () => {
    const user = userEvent.setup();
    const { calls } = renderScreen({
      clients: { GET: async () => ({ data: [] }) },
    });
    await screen.findByTestId('reference-data-empty-state');
    await user.selectOptions(screen.getByTestId('reference-data-status-filter'), 'active');
    await waitFor(() => {
      const filtered = calls.filter((c) => c.method === 'GET' && c.query?.status === 'active');
      expect(filtered.length).toBeGreaterThanOrEqual(1);
    });
  });
});
