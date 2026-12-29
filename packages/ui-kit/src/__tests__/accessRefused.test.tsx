import { render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { AccessRefused } from '../AccessRefused';

describe('AccessRefused', () => {
  it('renders an alert with the title and a default message', () => {
    render(<AccessRefused />);
    const root = screen.getByTestId('access-refused');
    expect(root).toHaveAttribute('role', 'alert');
    expect(root).toHaveTextContent('Access refused');
    expect(screen.getByTestId('access-refused-message')).toHaveTextContent(
      'You do not have permission to view this content.',
    );
    expect(screen.queryByTestId('access-refused-reason')).not.toBeInTheDocument();
    expect(screen.queryByTestId('access-refused-correlation-id')).not.toBeInTheDocument();
  });

  it('renders the caller message, reason and correlation id', () => {
    render(
      <AccessRefused
        message="Order operations requires the orderOperations or admin role."
        reason="Forbidden"
        correlationId="corr-3"
      />,
    );
    expect(screen.getByTestId('access-refused-message')).toHaveTextContent(
      'Order operations requires the orderOperations or admin role.',
    );
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-3');
  });

  it('omits an absent reason or correlation id and honours a custom test id', () => {
    render(
      <AccessRefused
        testId="portal-access-refused"
        message="Not assigned to this customer."
        correlationId="corr-3"
      />,
    );
    const root = screen.getByTestId('portal-access-refused');
    expect(root).toHaveAttribute('role', 'alert');
    expect(within(root).getByTestId('access-refused-message')).toHaveTextContent(
      'Not assigned to this customer.',
    );
    expect(screen.queryByTestId('access-refused-reason')).not.toBeInTheDocument();
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-3');
  });
});
