import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { Modal } from '../Modal';

describe('Modal', () => {
  it('renders content when open and reports close via the close button', async () => {
    const user = userEvent.setup();
    const onOpenChange = vi.fn();
    render(
      <Modal open onOpenChange={onOpenChange} title="Upload document" testId="m">
        <p>Body</p>
      </Modal>,
    );
    expect(screen.getByTestId('m')).toBeInTheDocument();
    expect(screen.getByText('Body')).toBeInTheDocument();
    await user.click(screen.getByTestId('m-close'));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('renders nothing when closed', () => {
    render(
      <Modal open={false} onOpenChange={() => {}} title="Upload document" testId="m">
        <p>Body</p>
      </Modal>,
    );
    expect(screen.queryByTestId('m')).not.toBeInTheDocument();
  });

  it('exposes the title as the accessible name', () => {
    render(
      <Modal open onOpenChange={() => {}} title="Upload document" testId="m">
        <p>Body</p>
      </Modal>,
    );
    expect(screen.getByRole('dialog', { name: 'Upload document' })).toBeInTheDocument();
  });
});
