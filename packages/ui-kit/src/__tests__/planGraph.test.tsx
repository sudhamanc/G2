import { render, screen, within } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import { PlanGraph, dependencyOrder, type PlanGraphItem } from '../PlanGraph';

const item = (overrides: Partial<PlanGraphItem> & { id: string }): PlanGraphItem => ({
  state: 'pending',
  ...overrides,
});

const sourceOf = (relative: string): string =>
  readFileSync(fileURLToPath(new URL(relative, import.meta.url)), 'utf8');

describe('dependencyOrder', () => {
  it('orders dependencies before dependents and is stable for independent items', () => {
    const items = [
      item({ id: 'pi-1', state: 'completed' }),
      item({ id: 'pi-2', state: 'waiting' }),
      item({ id: 'pi-3', dependsOn: ['pi-2'] }),
    ];
    expect(dependencyOrder(items).map((i) => i.id)).toEqual(['pi-1', 'pi-2', 'pi-3']);
  });

  it('picks the earliest input item whenever several are ready', () => {
    const items = [
      item({ id: 'c', dependsOn: ['b'] }),
      item({ id: 'b', dependsOn: ['a'] }),
      item({ id: 'a' }),
    ];
    expect(dependencyOrder(items).map((i) => i.id)).toEqual(['a', 'b', 'c']);
  });

  it('keeps input order for a newly unblocked item ahead of a queued independent item', () => {
    const items = [item({ id: 'b', dependsOn: ['a'] }), item({ id: 'a' }), item({ id: 'c' })];
    expect(dependencyOrder(items).map((i) => i.id)).toEqual(['a', 'b', 'c']);
  });

  it('ignores dependencies on items that are not in the list', () => {
    const items = [item({ id: 'first', dependsOn: ['ghost-step'] }), item({ id: 'second' })];
    expect(dependencyOrder(items).map((i) => i.id)).toEqual(['first', 'second']);
  });

  it('treats duplicate dependency ids as one edge', () => {
    const items = [item({ id: 'b', dependsOn: ['a', 'a'] }), item({ id: 'a' })];
    expect(dependencyOrder(items).map((i) => i.id)).toEqual(['a', 'b']);
  });

  it('appends items left in a cycle in input order', () => {
    const items = [
      item({ id: 'a', dependsOn: ['b'] }),
      item({ id: 'b', dependsOn: ['a'] }),
      item({ id: 'c' }),
    ];
    expect(dependencyOrder(items).map((i) => i.id)).toEqual(['c', 'a', 'b']);
  });

  it('appends every remaining item of an unsortable cycle in input order', () => {
    const items = [item({ id: 'a', dependsOn: ['b'] }), item({ id: 'b', dependsOn: ['a'] }), item({ id: 'd', dependsOn: ['a'] })];
    expect(dependencyOrder(items).map((i) => i.id)).toEqual(['a', 'b', 'd']);
  });

  it('keeps an empty list empty and does not mutate the input', () => {
    expect(dependencyOrder([])).toEqual([]);
    const items = [item({ id: 'b', dependsOn: ['a'] }), item({ id: 'a' })];
    const before = items.map((i) => i.id);
    dependencyOrder(items);
    expect(items.map((i) => i.id)).toEqual(before);
  });
});

describe('PlanGraph', () => {
  const graphItems = [
    item({ id: 'pi-1', stepName: 'Validate order', state: 'completed' }),
    item({
      id: 'pi-2',
      stepName: 'Activate security',
      state: 'waiting',
      ponr: true,
      pastPONR: false,
      jeopardy: true,
      patternId: 'ott-security',
      patternVersion: 3,
      attempt: 2,
    }),
    item({ id: 'pi-3', stepId: 'provision-dia', dependsOn: ['pi-2'] }),
  ];

  it('renders the plan header hooks from the projections', () => {
    render(
      <PlanGraph
        items={graphItems}
        generation={2}
        planState="active"
        planJeopardy
        specification="ott-enterprise-plan"
      />,
    );
    expect(screen.getByTestId('plan-graph')).toBeInTheDocument();
    expect(screen.getByTestId('plan-generation')).toHaveTextContent('Generation 2');
    const state = screen.getByTestId('plan-state');
    expect(state).toHaveAttribute('data-tone', 'success');
    expect(state).toHaveTextContent('active');
    const jeopardy = screen.getByTestId('plan-jeopardy');
    expect(jeopardy).toHaveAttribute('data-tone', 'jeopardy');
    expect(jeopardy).toHaveTextContent('In jeopardy');
    expect(screen.getByTestId('plan-specification')).toHaveTextContent('ott-enterprise-plan');
  });

  it('omits header hooks that are absent or not in jeopardy', () => {
    render(<PlanGraph items={graphItems} />);
    expect(screen.queryByTestId('plan-generation')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-jeopardy')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-specification')).not.toBeInTheDocument();
  });

  it('renders an ordered list of item cards in dependency order', () => {
    const shuffled = [graphItems[2], graphItems[0], graphItems[1]];
    render(<PlanGraph items={shuffled} />);
    const listItems = screen.getAllByRole('listitem');
    expect(listItems.map((li) => li.getAttribute('data-testid'))).toEqual([
      'plan-item-pi-1',
      'plan-item-pi-2',
      'plan-item-pi-3',
    ]);
  });

  it('falls back from step name to step id to the item id for the step label', () => {
    render(<PlanGraph items={graphItems} />);
    expect(screen.getByTestId('plan-item-step-pi-1')).toHaveTextContent('Validate order');
    expect(screen.getByTestId('plan-item-step-pi-2')).toHaveTextContent('Activate security');
    expect(screen.getByTestId('plan-item-step-pi-3')).toHaveTextContent('provision-dia');

    render(<PlanGraph items={[item({ id: 'pi-9', state: 'skipped' })]} testIdPrefix="other" />);
    expect(screen.getByTestId('other-item-step-pi-9')).toHaveTextContent('pi-9');
  });

  it('renders each item state as a StatusBadge with tone and label', () => {
    render(<PlanGraph items={graphItems} />);
    const completed = screen.getByTestId('plan-item-state-pi-1');
    expect(completed).toHaveAttribute('data-tone', 'success');
    expect(completed).toHaveTextContent('completed');
    expect(completed.querySelector('svg')).not.toBeNull();
    const waiting = screen.getByTestId('plan-item-state-pi-2');
    expect(waiting).toHaveAttribute('data-tone', 'pending');
    expect(waiting).toHaveTextContent('waiting');
    const pending = screen.getByTestId('plan-item-state-pi-3');
    expect(pending).toHaveAttribute('data-tone', 'pending');
    expect(pending).toHaveTextContent('pending');
  });

  it('renders jeopardy, PONR and past-PONR markers only when present', () => {
    render(<PlanGraph items={graphItems} />);
    const card = screen.getByTestId('plan-item-pi-2');
    const jeopardy = within(card).getByTestId('plan-item-jeopardy-pi-2');
    expect(jeopardy).toHaveAttribute('data-tone', 'jeopardy');
    expect(jeopardy).toHaveTextContent('In jeopardy');

    const ponr = within(card).getByTestId('plan-item-ponr-pi-2');
    expect(ponr).toHaveTextContent('PONR');
    expect(ponr).toHaveAttribute('aria-label', 'Point of no return');
    expect(within(card).queryByTestId('plan-item-past-ponr-pi-2')).not.toBeInTheDocument();

    expect(within(screen.getByTestId('plan-item-pi-1')).queryByTestId('plan-item-jeopardy-pi-1')).not.toBeInTheDocument();
    expect(within(screen.getByTestId('plan-item-pi-1')).queryByTestId('plan-item-ponr-pi-1')).not.toBeInTheDocument();

    render(
      <PlanGraph items={[item({ id: 'pi-6', pastPONR: true })]} testIdPrefix="past" />,
    );
    expect(screen.queryByTestId('past-item-ponr-pi-6')).not.toBeInTheDocument();
    expect(screen.getByTestId('past-item-past-ponr-pi-6')).toHaveTextContent('Past PONR');
  });

  it('labels dependencies with the dependency step name when listed, else its id', () => {
    render(
      <PlanGraph
        items={[
          ...graphItems,
          item({ id: 'pi-4', dependsOn: ['ghost-7', 'pi-2'] }),
        ]}
      />,
    );
    const deps = screen.getByTestId('plan-item-depends-pi-4');
    expect(within(deps).getByText('Activate security')).toBeInTheDocument();
    expect(within(deps).getByText('ghost-7')).toBeInTheDocument();
    expect(screen.getByTestId('plan-item-depends-pi-2')).toHaveTextContent('No dependencies');
  });

  it('renders pattern version and attempt when both or either are present', () => {
    render(
      <PlanGraph
        items={[
          ...graphItems,
          item({ id: 'pi-5', patternId: 'connectivity', patternVersion: 0 }),
          item({ id: 'pi-7', patternId: 'connectivity' }),
        ]}
      />,
    );
    expect(screen.getByTestId('plan-item-pattern-pi-2')).toHaveTextContent('ott-security v3');
    expect(screen.getByTestId('plan-item-pattern-pi-5')).toHaveTextContent('connectivity v0');
    expect(screen.queryByTestId('plan-item-pattern-pi-7')).not.toBeInTheDocument();
    expect(screen.getByTestId('plan-item-attempt-pi-2')).toHaveTextContent('Attempt 2');
    expect(screen.queryByTestId('plan-item-attempt-pi-1')).not.toBeInTheDocument();
  });

  it('renders the built-in empty state when there are no items', () => {
    render(<PlanGraph items={[]} />);
    expect(screen.getByTestId('plan-graph-empty')).toHaveTextContent('No plan items in this plan.');
    expect(screen.queryByRole('listitem')).not.toBeInTheDocument();
  });

  it('honours a custom test id prefix for header and item hooks', () => {
    render(<PlanGraph items={graphItems} generation={1} planState="hold" testIdPrefix="order" />);
    expect(screen.getByTestId('order-graph')).toBeInTheDocument();
    expect(screen.getByTestId('order-generation')).toHaveTextContent('Generation 1');
    expect(screen.getByTestId('order-state')).toHaveTextContent('hold');
    expect(screen.getByTestId('order-item-pi-1')).toBeInTheDocument();
    expect(screen.getByTestId('order-item-step-pi-1')).toBeInTheDocument();
  });

  it('renders server text as text nodes and keeps no dangerouslySetInnerHTML in the shared plan components', () => {
    const hostile = '<img src=x onerror=alert(1)>';
    const { container } = render(
      <PlanGraph items={[item({ id: 'pi-x', stepName: hostile, state: 'pending', dependsOn: ['<b>dep</b>'] })]} />,
    );
    expect(screen.getByTestId('plan-item-step-pi-x')).toHaveTextContent(hostile);
    expect(screen.getByTestId('plan-item-depends-pi-x')).toHaveTextContent('<b>dep</b>');
    expect(container.querySelector('img')).toBeNull();
    for (const file of ['../StatusBadge.tsx', '../AccessRefused.tsx', '../PlanGraph.tsx']) {
      expect(sourceOf(file)).not.toMatch(/dangerouslySetInnerHTML/);
    }
  });
});
