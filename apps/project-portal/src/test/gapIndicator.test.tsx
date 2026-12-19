/**
 * Task 6.4 — required-document gap indicators fed by
 * `getDocumentRequirementStatus`: the project banner and the per-site badge,
 * each required type with icon + label and `data-state="satisfied|missing"`
 * (never color alone), including the 503 `UpstreamUnavailable` error state
 * (the gate is fail-closed — a false "satisfied" is never rendered).
 */
import { describe, expect, it } from 'vitest';
import { screen, within } from '@testing-library/react';
import { renderProviders } from '@/test/helpers';
import { fakePmClient } from '@/test/helpers';
import { GapIndicator } from '@/components/documents/GapIndicator';
import type { components } from '@galaxy/api-clients/generated/project-management';

type Status = components['schemas']['DocumentRequirementStatus'];

const PROJECT_STATUS: Status = {
  customerProjectId: 'proj-1',
  satisfied: false,
  checkedAt: '2026-12-19T10:00:00Z',
  items: [
    {
      documentType: 'sow',
      satisfied: true,
      satisfiedBy: { documentId: 'doc-sow', version: 2 },
      requiredByProductSpecifications: ['spec-1'],
    },
    {
      documentType: 'signedHandoffForm',
      satisfied: false,
      satisfiedBy: null,
      requiredByProductSpecifications: ['spec-1'],
    },
  ],
};

const SITE_STATUS: Status = {
  customerProjectId: 'proj-1',
  siteId: 'site-a',
  satisfied: true,
  checkedAt: '2026-12-19T10:00:00Z',
  items: [
    {
      documentType: 'permit',
      satisfied: true,
      satisfiedBy: { documentId: 'doc-permit', version: 1 },
      requiredByProductSpecifications: ['spec-1'],
    },
  ],
};

function statusClient(status: Status | { error: unknown }) {
  return fakePmClient({
    GET: async (path) => {
      if (path.endsWith('/documentRequirementStatus')) {
        if ('error' in status) return { error: status.error };
        return { data: status };
      }
      return { data: [] };
    },
  });
}

describe('gap indicators (task 6.4)', () => {
  it('renders the project banner with satisfied/missing states from the payload', async () => {
    renderProviders(<GapIndicator projectId="proj-1" testId="gap-indicator-project" label="Required documents" />, {
      pm: statusClient(PROJECT_STATUS),
    });
    const banner = await screen.findByTestId('gap-indicator-project');
    expect(banner).toHaveAttribute('data-state', 'missing');
    expect(screen.getByTestId('gap-indicator-project-summary')).toHaveTextContent('1 required document type is missing');

    const sow = screen.getByTestId('gap-item-sow');
    expect(sow).toHaveAttribute('data-state', 'satisfied');
    expect(within(sow).getByText('sow — satisfied')).toBeInTheDocument();

    const handoff = screen.getByTestId('gap-item-signedHandoffForm');
    expect(handoff).toHaveAttribute('data-state', 'missing');
    expect(within(handoff).getByText('signedHandoffForm — missing')).toBeInTheDocument();
  });

  it('renders the per-site badge for a site-scoped status', async () => {
    renderProviders(<GapIndicator projectId="proj-1" siteId="site-a" testId="gap-indicator-site-a" />, {
      pm: statusClient(SITE_STATUS),
    });
    const badge = await screen.findByTestId('gap-indicator-site-a');
    expect(badge).toHaveAttribute('data-state', 'satisfied');
    expect(screen.getByTestId('gap-item-permit')).toHaveAttribute('data-state', 'satisfied');
    expect(screen.getByTestId('gap-indicator-site-a-summary')).toHaveTextContent('All required documents are satisfied');
  });

  it('renders the 503 error state — never a false satisfied', async () => {
    renderProviders(<GapIndicator projectId="proj-1" testId="gap-indicator-project" />, {
      pm: statusClient({ error: { status: 503, code: '503', reason: 'UpstreamUnavailable', message: 'Product-ordering is unavailable.' } }),
    });
    expect(await screen.findByTestId('gap-indicator-project-error')).toBeInTheDocument();
    expect(screen.queryByTestId('gap-indicator-project')).not.toBeInTheDocument();
    // The fail-closed guarantee: no satisfied/missing item is rendered.
    expect(screen.queryByTestId('gap-item-sow')).not.toBeInTheDocument();
  });

  it('vacuously satisfied with zero configured requirements', async () => {
    renderProviders(<GapIndicator projectId="proj-1" testId="gap-indicator-project" />, {
      pm: statusClient({ customerProjectId: 'proj-1', satisfied: true, checkedAt: '2026-12-19T10:00:00Z', items: [] }),
    });
    const banner = await screen.findByTestId('gap-indicator-project');
    expect(banner).toHaveAttribute('data-state', 'satisfied');
    expect(screen.getByText('No required document types are configured for this project.')).toBeInTheDocument();
  });
});
