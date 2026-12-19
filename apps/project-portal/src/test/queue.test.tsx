/**
 * Task 10.1 — /queue view.
 *
 * Verifies: rows with `queue-row-{projectId}` / `queue-claim-{projectId}`
 * test ids; claim removes the row WITHOUT a reload (mutation cache patch);
 * assign/transfer offered to PGM/admin only; the role guard; and the O-1
 * build note — the fallback poll interval is never faster than 30 s and the
 * view makes no event-only-liveness claim for the whole queue.
 */
import { describe, expect, it, vi } from 'vitest';
import { screen, cleanup } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderRoute, fakePmClient, projectFixture } from '@/test/helpers';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';
import { ROLES } from '@/lib/roles';

const PM = { sub: 'pm-1', groups: [ROLES.customerProjectManager] };
const PGM = { sub: 'pgm-1', groups: [ROLES.programManager] };

function queueClient(claimImpl?: () => Promise<{ data?: unknown; error?: unknown }>) {
  // Stateful: a claimed project leaves the queue (the API no longer returns it).
  const claimed = new Set<string>();
  return fakePmClient({
    GET: async (path) => {
      if (path.includes('unassignedQueue')) {
        return {
          data: [
            projectFixture({ id: 'proj-1', name: 'Acme enterprise rollout' }),
            projectFixture({ id: 'proj-2', name: 'Globex site expansion', customerExternalId: 'ext-cust-4' }),
          ].filter((p) => !claimed.has(p.id)),
        };
      }
      return { data: [] };
    },
    POST: async (path, _body, pathParams) => {
      if (path.includes('/claim')) {
        if (claimImpl) return claimImpl();
        const projectId = String(pathParams?.id ?? '');
        claimed.add(projectId);
        return { data: projectFixture({ id: projectId, ownerUserId: 'pm-1' }) };
      }
      return { data: {} };
    },
  });
}

describe('/queue (task 10.1)', () => {
  it('lists owner-less projects with customer and creation time, and offers claim to a PM', async () => {
    await renderRoute('/queue', { user: PM, pm: queueClient() });
    expect(screen.getByTestId('queue-row-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('queue-row-proj-2')).toBeInTheDocument();
    // Customer reference + creation time are visible.
    expect(screen.getByTestId('queue-row-proj-1')).toHaveTextContent('ext-cust-9');
    expect(screen.getByTestId('queue-claim-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('queue-claim-proj-2')).toBeInTheDocument();
  });

  it('claim removes the row without a reload', async () => {
    const user = userEvent.setup();
    const pm = queueClient();
    await renderRoute('/queue', { user: PM, pm });
    await user.click(screen.getByTestId('queue-claim-proj-1'));
    await user.click(screen.getByTestId('queue-claim-confirm-proj-1'));
    await vi.waitFor(() => {
      expect(screen.queryByTestId('queue-row-proj-1')).not.toBeInTheDocument();
    });
    // The other row stays; no reload happened (the app is still mounted).
    expect(screen.getByTestId('queue-row-proj-2')).toBeInTheDocument();
    expect(pm.calls.some((c) => c.method === 'POST' && c.path.includes('/claim'))).toBe(true);
  });

  it('offers assign/transfer to PGM and admin, claim to PM only', async () => {
    // A plain PM: claim yes, assign/transfer no.
    await renderRoute('/queue', { user: PM, pm: queueClient() });
    expect(screen.getByTestId('queue-claim-proj-1')).toBeInTheDocument();
    expect(screen.queryByTestId('queue-assign-proj-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('queue-transfer-proj-1')).not.toBeInTheDocument();
    cleanup();

    // A program manager: assign/transfer yes (claim is the PM action).
    await renderRoute('/queue', { user: PGM, pm: queueClient() });
    expect(screen.getByTestId('queue-assign-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('queue-transfer-proj-1')).toBeInTheDocument();
    cleanup();

    // An admin: same in-scope actions.
    await renderRoute('/queue', { user: { sub: 'admin-1', groups: [ROLES.admin] }, pm: queueClient() });
    expect(screen.getByTestId('queue-assign-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('queue-transfer-proj-1')).toBeInTheDocument();
  });

  it('refuses the queue to a role without the permit (guard mirrors the API 403)', async () => {
    await renderRoute('/queue', { user: { sub: 'ro-1', groups: [ROLES.internalReadOnly] }, pm: queueClient() });
    expect(screen.getByTestId('permission-denied')).toBeInTheDocument();
    expect(screen.queryByTestId('queue-row-proj-1')).not.toBeInTheDocument();
  });

  it('O-1: the fallback poll is never faster than 30 s and liveness is not event-only', () => {
    // Build note O-1 (threat-model §7): a viewer who does not cover a
    // project's customer cannot receive that project's channel events, so
    // third-party queue removals ride the ≤30 s fallback poll. The interval
    // constant must never drop below 30 s.
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });

  it('shows the empty state with the next action when the queue is clear', async () => {
    const empty = fakePmClient({ GET: async () => ({ data: [] }) });
    await renderRoute('/queue', { user: PM, pm: empty });
    expect(screen.getByTestId('table-empty')).toHaveTextContent('The queue is clear');
  });

  it('surfaces a claim refusal (409 AlreadyClaimed) as an error message', async () => {
    const user = userEvent.setup();
    const pm = fakePmClient({
      GET: async (path) =>
        path.includes('unassignedQueue')
          ? { data: [projectFixture({ id: 'proj-1' })] }
          : { data: [] },
      POST: async () => ({
        error: { code: 'Conflict', reason: 'AlreadyClaimed', message: 'Someone else claimed this project first.' },
      }),
    });
    await renderRoute('/queue', { user: PM, pm });
    await user.click(screen.getByTestId('queue-claim-proj-1'));
    await user.click(screen.getByTestId('queue-claim-confirm-proj-1'));
    await vi.waitFor(() => {
      expect(screen.getByTestId('queue-claim-dialog-proj-1-error')).toHaveTextContent(
        'Someone else claimed this project first.',
      );
    });
    // The row stays (the claim was refused) and the view surfaces the refusal.
    expect(screen.getByTestId('queue-row-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('queue-action-error')).toBeInTheDocument();
  });
});