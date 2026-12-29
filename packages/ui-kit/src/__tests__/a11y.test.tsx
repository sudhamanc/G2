import { render } from '@testing-library/react';
import axe from 'axe-core';
import { describe, expect, it } from 'vitest';
import { AccessRefused } from '../AccessRefused';
import { ConfirmAction } from '../ConfirmAction';
import { DataTable } from '../DataTable';
import { PlanGraph } from '../PlanGraph';
import { StatusBadge } from '../StatusBadge';

/**
 * Accessibility gate (galaxy-ui skill: "Test with axe in component tests").
 * WCAG 2.2 AA ruleset; every shared component renders axe-clean.
 */
async function expectNoViolations(container: HTMLElement) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
}

describe('accessibility (axe)', () => {
  it('StatusBadge is axe-clean', async () => {
    const { container } = render(<StatusBadge status="overdue" />);
    await expectNoViolations(container);
  });

  it('DataTable is axe-clean', async () => {
    const { container } = render(
      <DataTable
        caption="Overdue tasks"
        columns={[{ header: 'Task', render: (r: { id: string }) => r.id }]}
        rows={[{ id: 't-1' }]}
        rowKey={(r) => r.id}
      />,
    );
    await expectNoViolations(container);
  });

  it('ConfirmAction dialog is axe-clean when open', async () => {
    const { container } = render(
      <ConfirmAction label="Claim" title="Claim project?" onConfirm={() => {}} triggerTestId="t" />,
    );
    // Open the dialog so its content is in the DOM.
    const button = container.querySelector('[data-testid="t"]') as HTMLButtonElement;
    button.click();
    await new Promise((r) => setTimeout(r, 50));
    await expectNoViolations(document.body);
  });

  it('AccessRefused is axe-clean', async () => {
    const { container } = render(
      <AccessRefused
        message="Order operations requires the orderOperations or admin role."
        reason="Forbidden"
        correlationId="corr-3"
      />,
    );
    await expectNoViolations(container);
  });

  it('PlanGraph is axe-clean', async () => {
    const { container } = render(
      <PlanGraph
        generation={2}
        planState="active"
        planJeopardy
        specification="ott-enterprise-plan"
        items={[
          { id: 'pi-1', stepName: 'Validate order', state: 'completed' },
          {
            id: 'pi-2',
            stepName: 'Activate security',
            state: 'waiting',
            ponr: true,
            pastPONR: false,
            jeopardy: true,
            patternId: 'ott-security',
            patternVersion: 3,
            attempt: 2,
          },
          { id: 'pi-3', stepId: 'provision-dia', state: 'pending', dependsOn: ['pi-2', 'ghost-7'] },
          { id: 'pi-6', stepName: 'Close order', state: 'cancelled', pastPONR: true },
        ]}
      />,
    );
    await expectNoViolations(container);
  });
});