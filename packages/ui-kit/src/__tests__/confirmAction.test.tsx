import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ConfirmAction } from '../ConfirmAction';

describe('ConfirmAction', () => {
  it('opens a dialog, confirms and closes on resolve', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn().mockResolvedValue(undefined);
    render(<ConfirmAction label="Claim" title="Claim project?" onConfirm={onConfirm} triggerTestId="t" confirmTestId="c" dialogTestId="d" />);
    await user.click(screen.getByTestId('t'));
    expect(screen.getByTestId('d')).toBeInTheDocument();
    await user.click(screen.getByTestId('c'));
    expect(onConfirm).toHaveBeenCalledOnce();
    await vi.waitFor(() => expect(screen.queryByTestId('d')).not.toBeInTheDocument());
  });

  it('gates the confirm button behind a mandatory reason', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn().mockResolvedValue(undefined);
    render(
      <ConfirmAction
        label="Bypass"
        title="Bypass task?"
        onConfirm={onConfirm}
        requireReason
        triggerTestId="t"
        confirmTestId="c"
        dialogTestId="d"
        reasonTestId="r"
      />,
    );
    await user.click(screen.getByTestId('t'));
    expect(screen.getByTestId('c')).toBeDisabled();
    await user.type(screen.getByTestId('r'), 'Blocked by vendor');
    expect(screen.getByTestId('c')).toBeEnabled();
    await user.click(screen.getByTestId('c'));
    expect(onConfirm).toHaveBeenCalledOnce();
  });

  it('stays open and surfaces the failure when the action throws', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn().mockRejectedValue(new Error('Access refused'));
    render(<ConfirmAction label="Go" title="Sure?" onConfirm={onConfirm} triggerTestId="t" confirmTestId="c" dialogTestId="d" />);
    await user.click(screen.getByTestId('t'));
    await user.click(screen.getByTestId('c'));
    await vi.waitFor(() => expect(screen.getByTestId('d-error')).toHaveTextContent('Access refused'));
    expect(screen.getByTestId('d')).toBeInTheDocument();
  });

  it('renders a disabled trigger when disabled', () => {
    render(<ConfirmAction label="Go" title="Sure?" onConfirm={() => {}} disabled triggerTestId="t" />);
    expect(screen.getByTestId('t')).toBeDisabled();
  });
});