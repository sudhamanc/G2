/**
 * Task 5.2 — EligibleTargetDialog.
 *
 * Verifies: the dialog is a server-mode SearchablePicker (single selection)
 * over eligible `AssignmentTargetEntry` entries — options show the display
 * name and the names of the groups the person belongs to; typing filters via
 * the server search listener; the search input is search-only and never
 * becomes a selection (a typed identifier is never selectable); a no-match
 * term offers nothing to select; loading/error/retry come from the picker's
 * props; the `kind=group` tab exists only for a platform admin and a selected
 * group is sent as `targetGroupId`; a person target is sent as `targetOwner`;
 * a refused command renders the refusal notice and keeps the dialog open; no
 * field accepts a typed user or group identifier; axe-clean (WCAG 2.2 AA) and
 * no `dangerouslySetInnerHTML`.
 */
import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import axe from 'axe-core';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import type { components } from '@galaxy/api-clients/generated/project-management';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import { EligibleTargetDialog, type EligibleTargetDialogProps } from '@/components/EligibleTargetDialog';

type AssignmentTargetEntry = components['schemas']['AssignmentTargetEntry'];

const PERSON_ENTRIES: AssignmentTargetEntry[] = [
  {
    id: 'pm-2',
    kind: 'person',
    displayName: 'pm-2@example.internal',
    userGroups: [{ id: 'g-1', name: 'Connectivity PMs' }],
  },
];

const GROUP_ENTRIES: AssignmentTargetEntry[] = [
  { id: 'g-1', kind: 'group', displayName: 'Connectivity PMs' },
  { id: 'g-2', kind: 'group', displayName: 'Field Services' },
];

function refusalError(
  status: number,
  body: Record<string, unknown>,
  correlationId: string,
): ApiError {
  return new ApiError(parseTmfError(status, body, correlationId));
}

interface RenderOptions extends Partial<EligibleTargetDialogProps> {
  onSubmitImpl?: (target: { targetOwner: string } | { targetGroupId: string }) => Promise<void>;
}

function renderDialog(overrides: RenderOptions = {}) {
  const onSearchChange = vi.fn();
  const onSubmit = vi.fn(
    overrides.onSubmitImpl ?? (async () => {}),
  );
  const onOpenChange = vi.fn();
  const props: EligibleTargetDialogProps = {
    open: true,
    onOpenChange,
    title: 'Assign "Acme enterprise rollout"',
    description: 'Choose an eligible project manager for this project.',
    confirmLabel: 'Assign',
    testIdPrefix: 'assign',
    entries: PERSON_ENTRIES,
    onSearchChange,
    onSubmit,
    ...overrides,
  };
  const result = render(<EligibleTargetDialog {...props} />);
  return { ...result, onSearchChange, onSubmit, onOpenChange };
}

/** Accessibility gate (galaxy-ui skill: "Test with axe in component tests"). */
async function expectNoViolations() {
  const results = await axe.run(document.body, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
}

describe('portal__eligible_target_dialog__people_picker', () => {
  it('lists eligible people by display name with their group names and sends the selected id as targetOwner', async () => {
    const user = userEvent.setup();
    const { onSubmit, onOpenChange } = renderDialog();
    expect(screen.getByTestId('assign-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('assign-dialog')).toHaveTextContent('Assign "Acme enterprise rollout"');

    // Option label is the display name; description is the group names.
    const option = screen.getByTestId('assign-picker-option-pm-2');
    expect(option).toHaveAttribute('role', 'option');
    expect(option).toHaveTextContent('pm-2@example.internal');
    expect(option).toHaveTextContent('Connectivity PMs');
    // Only the returned eligible entries appear.
    expect(screen.queryByTestId('assign-picker-option-pm-3')).not.toBeInTheDocument();

    const confirm = screen.getByTestId('assign-confirm');
    expect(confirm).toBeDisabled();

    await user.click(option);
    expect(option).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('assign-picker-selected-pm-2')).toHaveTextContent('pm-2@example.internal');
    expect(confirm).toBeEnabled();

    await user.click(confirm);
    await vi.waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith({ targetOwner: 'pm-2' });
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('calls the server search listener with the typed text and never selects a typed identifier', async () => {
    const user = userEvent.setup();
    const { onSubmit, onSearchChange } = renderDialog();
    const input = screen.getByTestId('assign-picker-search');
    expect(input).toHaveAttribute('role', 'combobox');
    expect(input).toHaveAttribute('type', 'search');

    await user.type(input, 'pm-2');
    expect(input).toHaveValue('pm-2');
    expect(onSearchChange).toHaveBeenLastCalledWith('person', 'pm-2');

    // Enter with no active option and nothing typed-selectable: no target set.
    await user.keyboard('{Enter}');
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.queryByTestId('assign-picker-selected-pm-2')).not.toBeInTheDocument();
    expect(screen.getByTestId('assign-confirm')).toBeDisabled();

    // A selection is always an option id chosen from the returned list.
    await user.keyboard('{ArrowDown}{Enter}');
    expect(screen.getByTestId('assign-picker-selected-pm-2')).toHaveTextContent('pm-2@example.internal');
    await user.click(screen.getByTestId('assign-confirm'));
    await vi.waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith({ targetOwner: 'pm-2' });
    });
  });

  it('has no field that accepts a typed user or group identifier', () => {
    renderDialog({
      entries: [...PERSON_ENTRIES, ...GROUP_ENTRIES],
      allowGroupTarget: true,
    });
    const dialog = screen.getByTestId('assign-dialog');
    const inputs = dialog.querySelectorAll('input');
    expect(inputs).toHaveLength(1);
    expect(inputs[0]).toHaveAttribute('type', 'search');
    expect(inputs[0]).toHaveAttribute('role', 'combobox');
    expect(inputs[0]).toHaveAttribute('data-testid', 'assign-picker-search');
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(dialog.querySelector('[data-testid$="-target"]')).toBeNull();
    expect(screen.queryByLabelText(/user id/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/group id/i)).not.toBeInTheDocument();
  });

  it('shows the empty message and nothing selectable when the search has no match', async () => {
    const user = userEvent.setup();
    const { onSubmit, onSearchChange } = renderDialog({ entries: [] });
    await user.type(screen.getByTestId('assign-picker-search'), 'Zzz');
    expect(onSearchChange).toHaveBeenLastCalledWith('person', 'Zzz');
    expect(screen.getByTestId('assign-picker-empty')).toHaveTextContent('No eligible targets match.');
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
    expect(screen.queryByRole('option')).not.toBeInTheDocument();
    expect(screen.getByTestId('assign-confirm')).toBeDisabled();
    await user.click(screen.getByTestId('assign-confirm'));
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('takes loading, error and retry from the picker props', async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    const { unmount } = renderDialog({ isLoading: true });
    expect(screen.getByTestId('assign-picker-loading')).toBeInTheDocument();
    expect(screen.queryByRole('option')).not.toBeInTheDocument();
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
    expect(screen.getByTestId('assign-confirm')).toBeDisabled();
    unmount();

    renderDialog({
      entries: [],
      error: new Error('Eligible people could not be loaded'),
      onRetry,
    });
    expect(screen.getByTestId('assign-picker-error')).toHaveTextContent(
      'Eligible people could not be loaded',
    );
    expect(screen.queryByRole('option')).not.toBeInTheDocument();
    await user.click(screen.getByTestId('error-retry'));
    expect(onRetry).toHaveBeenCalledOnce();
  });

  it('is axe-clean with eligible people rendered', async () => {
    renderDialog();
    await expectNoViolations();
  });
});

describe('portal__eligible_target_dialog__group_tab', () => {
  it('offers the user-group tab only to a platform admin and sends a selected group as targetGroupId', async () => {
    const user = userEvent.setup();
    // Without the admin flag the group tab and group entries are absent.
    const { unmount } = renderDialog({ entries: [...PERSON_ENTRIES, ...GROUP_ENTRIES] });
    expect(screen.queryByTestId('assign-tab-group')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'User group' })).not.toBeInTheDocument();
    expect(screen.queryByTestId('assign-picker-option-g-1')).not.toBeInTheDocument();
    expect(screen.getByTestId('assign-picker-option-pm-2')).toBeInTheDocument();
    unmount();

    const { onSubmit, onSearchChange } = renderDialog({
      entries: [...PERSON_ENTRIES, ...GROUP_ENTRIES],
      allowGroupTarget: true,
    });
    expect(screen.getByTestId('assign-tab-person')).toHaveAttribute('aria-pressed', 'true');
    const groupTab = screen.getByTestId('assign-tab-group');
    expect(groupTab).toHaveTextContent('User group');

    await user.click(groupTab);
    expect(groupTab).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('assign-tab-person')).toHaveAttribute('aria-pressed', 'false');
    expect(onSearchChange).toHaveBeenLastCalledWith('group', '');

    const input = screen.getByTestId('assign-picker-search');
    await user.type(input, 'Conn');
    expect(onSearchChange).toHaveBeenLastCalledWith('group', 'Conn');

    const option = screen.getByTestId('assign-picker-option-g-1');
    expect(option).toHaveTextContent('Connectivity PMs');
    // A group entry carries only its name (no group-description line).
    expect(option.textContent?.trim()).toBe('Connectivity PMs');
    await user.click(option);
    expect(screen.getByTestId('assign-picker-selected-g-1')).toHaveTextContent('Connectivity PMs');

    await user.click(screen.getByTestId('assign-confirm'));
    await vi.waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith({ targetGroupId: 'g-1' });
    });
  });

  it('clears the selection when the target kind changes', async () => {
    const user = userEvent.setup();
    renderDialog({
      entries: [...PERSON_ENTRIES, ...GROUP_ENTRIES],
      allowGroupTarget: true,
    });
    await user.click(screen.getByTestId('assign-picker-option-pm-2'));
    expect(screen.getByTestId('assign-confirm')).toBeEnabled();
    await user.click(screen.getByTestId('assign-tab-group'));
    expect(screen.queryByTestId('assign-picker-selected-pm-2')).not.toBeInTheDocument();
    expect(screen.getByTestId('assign-confirm')).toBeDisabled();
    await user.click(screen.getByTestId('assign-tab-person'));
    expect(screen.getByTestId('assign-confirm')).toBeDisabled();
  });

  it('is axe-clean with the group tab offered and active', async () => {
    const user = userEvent.setup();
    renderDialog({
      entries: [...PERSON_ENTRIES, ...GROUP_ENTRIES],
      allowGroupTarget: true,
    });
    await expectNoViolations();
    await user.click(screen.getByTestId('assign-tab-group'));
    expect(screen.getByTestId('assign-picker-option-g-1')).toBeInTheDocument();
    await expectNoViolations();
  });
});

describe('portal__eligible_target_dialog__refusals', () => {
  it('renders the refusal notice and keeps the dialog open when the command is refused', async () => {
    const user = userEvent.setup();
    const refusal = refusalError(
      400,
      { code: '400', reason: 'InvalidTarget', message: "User 'pm-3' does not cover customer 'c-1'", status: '400' },
      'corr-7',
    );
    const { onSubmit, onOpenChange } = renderDialog({
      onSubmitImpl: async () => {
        throw refusal;
      },
    });
    await user.click(screen.getByTestId('assign-picker-option-pm-2'));
    await user.click(screen.getByTestId('assign-confirm'));
    await vi.waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith({ targetOwner: 'pm-2' });
    });
    expect(await screen.findByTestId('refusal-message')).toHaveTextContent(
      "User 'pm-3' does not cover customer 'c-1'",
    );
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('InvalidTarget');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-7');
    expect(screen.getByTestId('assign-dialog')).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    // The dialog is usable again after the refusal.
    expect(screen.getByTestId('assign-confirm')).toBeEnabled();
  });

  it('renders a 403 refusal as the access-refused variant', async () => {
    const user = userEvent.setup();
    const refusal = refusalError(
      403,
      { code: '403', reason: 'Forbidden', message: 'Access denied by policy', status: '403' },
      'corr-5',
    );
    renderDialog({
      onSubmitImpl: async () => {
        throw refusal;
      },
    });
    await user.click(screen.getByTestId('assign-picker-option-pm-2'));
    await user.click(screen.getByTestId('assign-confirm'));
    const notice = await screen.findByTestId('refusal-notice');
    expect(notice).toHaveAttribute('data-variant', 'access-refused');
    expect(notice).toHaveTextContent('Access refused');
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-5');
    expect(screen.getByTestId('assign-dialog')).toBeInTheDocument();
  });
});

describe('portal__eligible_target_dialog__no_dangerous_html', () => {
  it('never uses dangerouslySetInnerHTML', () => {
    const source = readFileSync(
      path.resolve(import.meta.dirname, '../components/EligibleTargetDialog.tsx'),
      'utf8',
    );
    expect(source).not.toContain('dangerouslySetInnerHTML');
  });
});
