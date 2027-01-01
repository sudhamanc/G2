/**
 * SearchablePicker (task 6.1; design › UI › Components/files; studio spec
 * "Users and groups screen uses searchable pickers with no typed identifiers").
 * The search input is search-only: its text filters options or asks the
 * caller to search, and a selection is always an option id.
 */
import { useState } from 'react';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import axe from 'axe-core';
import { describe, expect, it, vi } from 'vitest';
import { SearchablePicker } from '../SearchablePicker';
import type { SearchablePickerOption, SearchablePickerProps } from '../SearchablePicker';
import { SearchablePicker as RootSearchablePicker } from '../index';

/** Accessibility gate (galaxy-ui skill: "Test with axe in component tests"). */
async function expectNoViolations(container: HTMLElement) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
}

interface StatefulPickerProps extends Omit<SearchablePickerProps, 'selected' | 'onChange'> {
  initialSelected?: string[];
  onChange?: SearchablePickerProps['onChange'];
}

/** Controlled wrapper so multi-step clicks observe the updated selection. */
function StatefulPicker({ initialSelected = [], onChange, ...rest }: StatefulPickerProps) {
  const [selected, setSelected] = useState<string[]>(initialSelected);
  return (
    <SearchablePicker
      {...rest}
      selected={selected}
      onChange={(ids) => {
        setSelected(ids);
        onChange?.(ids);
      }}
    />
  );
}

const customers: SearchablePickerOption[] = [
  { id: 'customer-a', label: 'Customer A', description: 'Acme Retail' },
  { id: 'customer-b', label: 'Customer B', description: 'Northwind Logistics' },
];

describe('SearchablePicker', () => {
  it('renders options by label in a multiselectable listbox named by the label', () => {
    render(
      <SearchablePicker
        label="Covered customers"
        options={customers}
        selected={['customer-a']}
        onChange={() => {}}
      />,
    );
    const input = screen.getByRole('combobox', { name: 'Covered customers' });
    expect(input).toHaveAttribute('data-testid', 'searchable-picker-search');
    const listbox = screen.getByRole('listbox', { name: 'Covered customers' });
    expect(listbox).toHaveAttribute('aria-multiselectable', 'true');
    const optionA = screen.getByTestId('searchable-picker-option-customer-a');
    expect(optionA).toHaveAttribute('role', 'option');
    expect(optionA).toHaveAttribute('aria-selected', 'true');
    expect(optionA).toHaveTextContent('Customer A');
    expect(screen.getByTestId('searchable-picker-option-customer-b')).toHaveAttribute('aria-selected', 'false');
  });

  it('filters options client-side as the person types and never emits the typed text', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <StatefulPicker label="Covered customers" options={customers} onChange={onChange} />,
    );
    const input = screen.getByRole('combobox', { name: 'Covered customers' });
    await user.type(input, 'B');
    expect(screen.getByTestId('searchable-picker-option-customer-b')).toBeInTheDocument();
    expect(screen.queryByTestId('searchable-picker-option-customer-a')).not.toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
  });

  it('matches label and description case-insensitively', async () => {
    const user = userEvent.setup();
    render(<SearchablePicker label="Covered customers" options={customers} selected={[]} onChange={() => {}} />);
    const input = screen.getByRole('combobox', { name: 'Covered customers' });
    await user.type(input, 'acme');
    expect(screen.getByTestId('searchable-picker-option-customer-a')).toBeInTheDocument();
    expect(screen.queryByTestId('searchable-picker-option-customer-b')).not.toBeInTheDocument();
    await user.clear(input);
    await user.type(input, 'logistics');
    expect(screen.getByTestId('searchable-picker-option-customer-b')).toBeInTheDocument();
    expect(screen.queryByTestId('searchable-picker-option-customer-a')).not.toBeInTheDocument();
  });

  it('adds an option id on click and removes it on a second click', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <StatefulPicker
        label="Covered customers"
        options={customers}
        initialSelected={['customer-a']}
        onChange={onChange}
      />,
    );
    await user.click(screen.getByTestId('searchable-picker-option-customer-b'));
    expect(onChange).toHaveBeenCalledWith(['customer-a', 'customer-b']);
    expect(screen.getByTestId('searchable-picker-option-customer-b')).toHaveAttribute('aria-selected', 'true');
    await user.click(screen.getByTestId('searchable-picker-option-customer-a'));
    expect(onChange).toHaveBeenLastCalledWith(['customer-b']);
    expect(screen.getByTestId('searchable-picker-option-customer-a')).toHaveAttribute('aria-selected', 'false');
  });

  it('renders selected entries as chips with an aria-label remove button', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <StatefulPicker
        label="Covered customers"
        options={customers}
        initialSelected={['customer-b']}
        onChange={onChange}
      />,
    );
    const chip = screen.getByTestId('searchable-picker-selected-customer-b');
    expect(chip).toHaveTextContent('Customer B');
    const remove = screen.getByTestId('searchable-picker-remove-customer-b');
    expect(remove).toHaveAttribute('aria-label', 'Remove Customer B');
    await user.click(remove);
    expect(onChange).toHaveBeenCalledWith([]);
    expect(screen.queryByTestId('searchable-picker-selected-customer-b')).not.toBeInTheDocument();
  });

  it('moves the active option with ArrowDown/ArrowUp and toggles it with Enter', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<StatefulPicker label="Covered customers" options={customers} onChange={onChange} />);
    const input = screen.getByRole('combobox', { name: 'Covered customers' });
    input.focus();
    await user.keyboard('{ArrowDown}');
    expect(input).toHaveAttribute('aria-activedescendant', 'searchable-picker-option-customer-a');
    await user.keyboard('{ArrowDown}');
    expect(input).toHaveAttribute('aria-activedescendant', 'searchable-picker-option-customer-b');
    await user.keyboard('{ArrowUp}');
    expect(input).toHaveAttribute('aria-activedescendant', 'searchable-picker-option-customer-a');
    await user.keyboard('{ArrowDown}');
    await user.keyboard('{Enter}');
    expect(onChange).toHaveBeenCalledWith(['customer-b']);
    expect(screen.getByTestId('searchable-picker-option-customer-b')).toHaveAttribute('aria-selected', 'true');
  });

  it('keeps Space in the search text and enables Space/Enter on a chips remove button', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <StatefulPicker
        label="Covered customers"
        options={customers}
        initialSelected={['customer-a']}
        onChange={onChange}
      />,
    );
    const input = screen.getByRole('combobox', { name: 'Covered customers' });
    await user.type(input, 'Customer B');
    expect(input).toHaveValue('Customer B');
    expect(onChange).not.toHaveBeenCalled();
    const remove = screen.getByTestId('searchable-picker-remove-customer-a');
    remove.focus();
    await user.keyboard(' ');
    expect(onChange).toHaveBeenCalledWith([]);
    expect(screen.queryByTestId('searchable-picker-selected-customer-a')).not.toBeInTheDocument();
    const removeB = screen.queryByTestId('searchable-picker-remove-customer-b');
    expect(removeB).not.toBeInTheDocument();
  });

  it('treats Enter with no active option as a no-op and never selects the typed text', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<StatefulPicker label="Covered customers" options={customers} onChange={onChange} />);
    const input = screen.getByRole('combobox', { name: 'Covered customers' });
    await user.type(input, 'Customer B');
    await user.keyboard('{Enter}');
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.queryByTestId('searchable-picker-selected-customer-b')).not.toBeInTheDocument();
  });

  it('resets the active option when the search text changes', async () => {
    const user = userEvent.setup();
    render(<StatefulPicker label="Covered customers" options={customers} />);
    const input = screen.getByRole('combobox', { name: 'Covered customers' });
    input.focus();
    await user.keyboard('{ArrowDown}');
    expect(input).toHaveAttribute('aria-activedescendant', 'searchable-picker-option-customer-a');
    await user.type(input, 'B');
    expect(input).not.toHaveAttribute('aria-activedescendant');
  });

  it('shows loading skeletons and no selectable options while isLoading', () => {
    render(
      <SearchablePicker
        label="Covered customers"
        options={customers}
        selected={[]}
        onChange={() => {}}
        isLoading
      />,
    );
    expect(screen.getByRole('combobox', { name: 'Covered customers' })).toBeInTheDocument();
    expect(screen.getByTestId('searchable-picker-loading')).toBeInTheDocument();
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
    expect(screen.queryByRole('option')).not.toBeInTheDocument();
  });

  it('shows the error state with retry and no selectable options', async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    render(
      <SearchablePicker
        label="Covered customers"
        options={customers}
        selected={[]}
        onChange={() => {}}
        error={new Error('User search failed')}
        onRetry={onRetry}
      />,
    );
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
    expect(screen.queryByRole('option')).not.toBeInTheDocument();
    expect(screen.getByTestId('searchable-picker-error')).toHaveTextContent('User search failed');
    await user.click(screen.getByTestId('error-retry'));
    expect(onRetry).toHaveBeenCalledOnce();
  });

  it('shows the empty message and nothing selectable when no option matches', async () => {
    const user = userEvent.setup();
    render(
      <SearchablePicker
        label="Covered customers"
        options={customers}
        selected={[]}
        onChange={() => {}}
        emptyMessage="No customers match."
      />,
    );
    const input = screen.getByRole('combobox', { name: 'Covered customers' });
    await user.type(input, 'Zzz');
    expect(screen.getByTestId('searchable-picker-empty')).toHaveTextContent('No customers match.');
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
    expect(screen.queryByRole('option')).not.toBeInTheDocument();
  });

  it('calls onSearchChange as the person types in server mode without client-side filtering', async () => {
    const user = userEvent.setup();
    const onSearchChange = vi.fn();
    render(
      <StatefulPicker
        label="Members"
        options={customers}
        onSearchChange={onSearchChange}
      />,
    );
    const input = screen.getByRole('combobox', { name: 'Members' });
    await user.type(input, 'pm-2');
    expect(onSearchChange).toHaveBeenLastCalledWith('pm-2');
    expect(onSearchChange).toHaveBeenCalledTimes(4);
    expect(screen.getByTestId('searchable-picker-option-customer-a')).toBeInTheDocument();
    expect(screen.getByTestId('searchable-picker-option-customer-b')).toBeInTheDocument();
  });

  it('uses the controlled searchQuery value for the search input', () => {
    render(
      <SearchablePicker
        label="Members"
        options={customers}
        selected={[]}
        onChange={() => {}}
        searchQuery="pm-2"
        onSearchChange={() => {}}
      />,
    );
    expect(screen.getByRole('combobox', { name: 'Members' })).toHaveValue('pm-2');
  });

  it('selects only an option id in server mode and never the typed text', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <StatefulPicker
        label="Members"
        options={[{ id: 'pm-2', label: 'pm-2@example.internal' }]}
        onSearchChange={() => {}}
        onChange={onChange}
      />,
    );
    const input = screen.getByRole('combobox', { name: 'Members' });
    await user.type(input, 'pm-2@');
    expect(input).toHaveValue('pm-2@');
    await user.keyboard('{Enter}');
    expect(onChange).not.toHaveBeenCalled();
    await user.keyboard('{ArrowDown}{Enter}');
    expect(onChange).toHaveBeenCalledWith(['pm-2']);
    expect(screen.getByTestId('searchable-picker-selected-pm-2')).toHaveTextContent(
      'pm-2@example.internal',
    );
  });

  it('keeps a selected chip labelled by its human label when server results no longer include it', () => {
    const serverOptions = [{ id: 'pm-2', label: 'pm-2@example.internal' }];
    const { rerender } = render(
      <SearchablePicker
        label="Members"
        options={serverOptions}
        selected={['pm-2']}
        onChange={() => {}}
        onSearchChange={() => {}}
      />,
    );
    expect(screen.getByTestId('searchable-picker-selected-pm-2')).toHaveTextContent(
      'pm-2@example.internal',
    );
    rerender(
      <SearchablePicker
        label="Members"
        options={[]}
        selected={['pm-2']}
        onChange={() => {}}
        onSearchChange={() => {}}
      />,
    );
    expect(screen.getByTestId('searchable-picker-selected-pm-2')).toHaveTextContent(
      'pm-2@example.internal',
    );
    expect(screen.getByTestId('searchable-picker-remove-pm-2')).toHaveAttribute(
      'aria-label',
      'Remove pm-2@example.internal',
    );
  });

  it('replaces the selection when multiple is false', async () => {
    const user = userEvent.setup();
    render(
      <StatefulPicker label="Role" options={customers} multiple={false} />,
    );
    expect(screen.getByRole('listbox', { name: 'Role' })).toHaveAttribute(
      'aria-multiselectable',
      'false',
    );
    await user.click(screen.getByTestId('searchable-picker-option-customer-a'));
    expect(screen.getByTestId('searchable-picker-option-customer-a')).toHaveAttribute(
      'aria-selected',
      'true',
    );
    await user.click(screen.getByTestId('searchable-picker-option-customer-b'));
    expect(screen.getByTestId('searchable-picker-option-customer-a')).toHaveAttribute(
      'aria-selected',
      'false',
    );
    expect(screen.getByTestId('searchable-picker-option-customer-b')).toHaveAttribute(
      'aria-selected',
      'true',
    );
    expect(screen.queryByTestId('searchable-picker-selected-customer-a')).not.toBeInTheDocument();
    expect(screen.getByTestId('searchable-picker-selected-customer-b')).toBeInTheDocument();
  });

  it('prefixes every test id with a custom testId', async () => {
    const user = userEvent.setup();
    render(
      <SearchablePicker
        label="Covered customers"
        options={customers}
        selected={['customer-a']}
        onChange={() => {}}
        testId="customer-picker"
      />,
    );
    expect(screen.getByTestId('customer-picker')).toBeInTheDocument();
    expect(screen.getByTestId('customer-picker-search')).toBeInTheDocument();
    const optionA = screen.getByTestId('customer-picker-option-customer-a');
    expect(optionA).toHaveAttribute('id', 'customer-picker-option-customer-a');
    expect(screen.getByTestId('customer-picker-selected-customer-a')).toBeInTheDocument();
    expect(screen.getByTestId('customer-picker-remove-customer-a')).toHaveAttribute(
      'aria-label',
      'Remove Customer A',
    );
    await user.type(screen.getByRole('combobox', { name: 'Covered customers' }), 'Zzz');
    expect(screen.getByTestId('customer-picker-empty')).toBeInTheDocument();
  });

  it('is exported from the package root with its option and props types', () => {
    expect(RootSearchablePicker).toBe(SearchablePicker);
    const options: SearchablePickerOption[] = [{ id: 'role-1', label: 'customerProjectManager' }];
    const props: SearchablePickerProps = {
      label: 'Roles',
      options,
      selected: [],
      onChange: () => {},
    };
    render(<RootSearchablePicker {...props} />);
    expect(screen.getByTestId('searchable-picker')).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'customerProjectManager' })).toBeInTheDocument();
  });

  it('is axe-clean with options and a selected chip', async () => {
    const { container } = render(
      <StatefulPicker
        label="Covered customers"
        options={customers}
        initialSelected={['customer-b']}
        emptyMessage="No customers match."
      />,
    );
    await expectNoViolations(container);
  });

  it('is axe-clean while loading and in the error state', async () => {
    const { container: loadingContainer } = render(
      <SearchablePicker
        label="Covered customers"
        options={customers}
        selected={[]}
        onChange={() => {}}
        isLoading
      />,
    );
    await expectNoViolations(loadingContainer);
    const { container: errorContainer } = render(
      <SearchablePicker
        label="Covered customers"
        options={customers}
        selected={[]}
        onChange={() => {}}
        error={new Error('User search failed')}
        onRetry={() => {}}
      />,
    );
    await expectNoViolations(errorContainer);
  });
});
