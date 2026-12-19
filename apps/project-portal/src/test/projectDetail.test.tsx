/**
 * Task 10.4 — project detail checklist panels + gate actions.
 *
 * Verifies: handoff/closure panels with item state and completing actor +
 * timestamp; the complete action with confirmation (`checklist-item-{itemId}`,
 * `checklist-complete-{itemId}`); the gate indication; a gate refusal renders
 * the 409's `openItems[]` named list (`gate-open-items`) instead of proceeding
 * and the project does NOT become ready; completing the last mandatory item
 * clears the gate via the checklist event + project refetch and the
 * ready-for-execution action then succeeds (`gate-banner-ready`).
 */
import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderRoute, fakePmClient, projectFixture } from '@/test/helpers';
import { ROLES } from '@/lib/roles';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import type { components } from '@galaxy/api-clients/generated/project-management';

type ProjectChecklistItem = components['schemas']['ProjectChecklistItem'];

const PM = { sub: 'pm-1', groups: [ROLES.customerProjectManager] };

interface DetailState {
  ready: boolean;
  items: ProjectChecklistItem[];
  closureItems: ProjectChecklistItem[];
}

function itemFixture(overrides: Partial<ProjectChecklistItem> & { id: string }): ProjectChecklistItem {
  return {
    href: `/tmf-api/projectManagement/v5/projectChecklistItem/${overrides.id}`,
    '@type': 'ProjectChecklistItem',
    projectChecklistId: 'cl-handoff',
    label: `Item ${overrides.id}`,
    mandatory: false,
    state: 'open',
    ...overrides,
  };
}

function detailClient(state: DetailState) {
  return fakePmClient({
    GET: async (path, query) => {
      if (path.includes('/customerProject/')) {
        return { data: projectFixture({ id: 'proj-1', name: 'Acme rollout', ownerUserId: 'pm-1', executionReadiness: state.ready ? 'ready' : 'pending' }) };
      }
      if (/\/projectChecklist(\?|$)/.test(path)) {
        return {
          data: [
            { id: 'cl-handoff', href: '/x', '@type': 'ProjectChecklist', customerProjectId: 'proj-1', kind: 'handoff', templateId: 'tpl-1', createdDate: '2026-12-01T10:00:00Z' },
            { id: 'cl-closure', href: '/x', '@type': 'ProjectChecklist', customerProjectId: 'proj-1', kind: 'closure', templateId: 'tpl-2', createdDate: '2026-12-01T10:00:00Z' },
          ],
        };
      }
      if (path.includes('projectChecklistItem')) {
        // Discriminate the two item queries by the checklist id filter.
        const checklistId = typeof query?.projectChecklistId === 'string' ? query.projectChecklistId : 'cl-handoff';
        return { data: checklistId === 'cl-closure' ? state.closureItems : state.items };
      }
      if (path.includes('projectTask')) {
        return { data: [] };
      }
      return { data: [] };
    },
    POST: async (path, body, pathParams) => {
      if (path.includes('/readyForExecution')) {
        const openMandatory = state.items.filter((i) => i.mandatory && i.state === 'open');
        if (openMandatory.length > 0) {
          throw new ApiError(
            parseTmfError(409, {
              code: 'Conflict',
              reason: 'OpenMandatoryChecklistItems',
              message: `Open mandatory handoff items: ${openMandatory.map((i) => i.label).join(', ')}`,
              openItems: openMandatory.map((i) => ({ id: i.id, label: i.label, mandatory: true })),
            }, null),
          );
        }
        state.ready = true;
        return { data: projectFixture({ id: 'proj-1', name: 'Acme rollout', ownerUserId: 'pm-1', executionReadiness: 'ready' }) };
      }
      if (path.includes('/complete')) {
        const itemId = String(pathParams?.id ?? '');
        const target = state.items.find((i) => i.id === itemId);
        if (target) {
          target.state = 'complete';
          target.completedByUserId = 'pm-1';
          target.completedAt = '2026-12-19T12:00:00Z';
        }
        return { data: target ?? itemFixture({ id: itemId }) };
      }
      void body;
      return { data: {} };
    },
    PATCH: async (_path, body) => {
      const patch = (body ?? {}) as { state?: string };
      if (patch.state === 'closed') {
        const openMandatory = state.closureItems.filter((i) => i.mandatory && i.state === 'open');
        if (openMandatory.length > 0) {
          throw new ApiError(
            parseTmfError(409, {
              code: 'Conflict',
              reason: 'OpenMandatoryClosureItems',
              message: `Open mandatory closure items: ${openMandatory.map((i) => i.label).join(', ')}`,
              openItems: openMandatory.map((i) => ({ id: i.id, label: i.label, mandatory: true })),
            }, null),
          );
        }
        return { data: projectFixture({ id: 'proj-1', name: 'Acme rollout', ownerUserId: 'pm-1', state: 'closed' }) };
      }
      return { data: {} };
    },
  });
}

function freshState(): DetailState {
  return {
    ready: false,
    items: [
      itemFixture({ id: 'ci-m', label: 'Sign off site survey', mandatory: true, projectChecklistId: 'cl-handoff' }),
      itemFixture({ id: 'ci-o', label: 'Collect final drawings', mandatory: false, projectChecklistId: 'cl-handoff' }),
    ],
    closureItems: [itemFixture({ id: 'cl-m', label: 'Customer acceptance', mandatory: true, itemKey: 'customerAcceptance', projectChecklistId: 'cl-closure' })],
  };
}

describe('project detail — checklists + gates (task 10.4)', () => {
  it('renders the handoff and closure panels with item state and test ids', async () => {
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(freshState()) });
    expect(screen.getByTestId('handoff-checklist-panel')).toBeInTheDocument();
    expect(screen.getByTestId('closure-checklist-panel')).toBeInTheDocument();
    expect(screen.getByTestId('checklist-item-ci-m')).toBeInTheDocument();
    expect(screen.getByTestId('checklist-complete-ci-m')).toBeInTheDocument();
    expect(screen.getByTestId('checklist-item-ci-o')).toBeInTheDocument();
    expect(screen.getByTestId('gate-banner-pending')).toBeInTheDocument();
  });

  it('a gate refusal names the open items and the project does not become ready', async () => {
    const user = userEvent.setup();
    const state = freshState();
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    await user.click(screen.getByTestId('ready-for-execution'));
    await user.click(screen.getByTestId('ready-confirm'));
    await vi.waitFor(() => {
      expect(screen.getByTestId('gate-open-items')).toBeInTheDocument();
    });
    // The refusal names the open mandatory item by label.
    expect(screen.getByTestId('gate-open-items')).toHaveTextContent('Sign off site survey');
    expect(screen.getByTestId('gate-open-item-ci-m')).toBeInTheDocument();
    // The project did NOT become ready.
    expect(screen.queryByTestId('gate-banner-ready')).not.toBeInTheDocument();
    expect(screen.getByTestId('gate-banner-pending')).toBeInTheDocument();
  });

  it('completing the last mandatory item clears the gate and ready then succeeds', async () => {
    const user = userEvent.setup();
    const state = freshState();
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });

    // Complete the mandatory handoff item (with confirmation).
    await user.click(screen.getByTestId('checklist-complete-ci-m'));
    await user.click(screen.getByTestId('checklist-complete-confirm-ci-m'));
    // The item shows complete with the actor + timestamp after the refetch.
    await vi.waitFor(() => {
      expect(screen.getByTestId('checklist-completed-by-ci-m')).toHaveTextContent('pm-1');
    });

    // The gate cleared: marking ready now succeeds from the portal.
    await user.click(screen.getByTestId('ready-for-execution'));
    await user.click(screen.getByTestId('ready-confirm'));
    await vi.waitFor(() => {
      expect(screen.getByTestId('gate-banner-ready')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('gate-open-items')).not.toBeInTheDocument();
  });

  it('completed items render the completing actor and timestamp', async () => {
    const state = freshState();
    state.items[0] = { ...state.items[0], state: 'complete', completedByUserId: 'pm-1', completedAt: '2026-12-18T09:30:00Z' };
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    expect(screen.getByTestId('checklist-completed-by-ci-m')).toHaveTextContent('pm-1');
    expect(screen.getByTestId('checklist-completed-by-ci-m')).toHaveTextContent('2026');
    // A complete item offers no complete control.
    expect(screen.queryByTestId('checklist-complete-ci-m')).not.toBeInTheDocument();
  });

  it('the close action reports the open closure items instead of closing', async () => {
    const user = userEvent.setup();
    const state = freshState();
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    await user.click(screen.getByTestId('close-project'));
    await user.click(screen.getByTestId('close-confirm'));
    await vi.waitFor(() => {
      expect(screen.getByTestId('gate-open-items')).toBeInTheDocument();
    });
    expect(screen.getByTestId('gate-open-items')).toHaveTextContent('Customer acceptance');
    // The project stays open.
    expect(screen.queryByTestId('gate-banner-closed')).not.toBeInTheDocument();
    expect(screen.getByTestId('project-state')).toHaveTextContent('active');
  });

  it('read-only users see the panels without controls', async () => {
    await renderRoute('/projects/proj-1', {
      user: { sub: 'ro-1', groups: [ROLES.internalReadOnly] },
      pm: detailClient(freshState()),
    });
    expect(screen.getByTestId('handoff-checklist-panel')).toBeInTheDocument();
    expect(screen.getByTestId('checklist-item-ci-m')).toBeInTheDocument();
    expect(screen.queryByTestId('checklist-complete-ci-m')).not.toBeInTheDocument();
    expect(screen.queryByTestId('ready-for-execution')).not.toBeInTheDocument();
    expect(screen.queryByTestId('close-project')).not.toBeInTheDocument();
  });
});