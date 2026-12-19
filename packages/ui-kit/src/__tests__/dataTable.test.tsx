import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { DataTable } from '../DataTable';

interface Row {
  id: string;
  name: string;
}

const columns = [
  { header: 'Name', render: (r: Row) => r.name, cellTestId: 'cell-name' },
  { header: 'Age', render: (r: Row) => r.id, align: 'end' as const },
];

describe('DataTable', () => {
  it('renders rows with stable per-row and per-cell test ids', () => {
    render(
      <DataTable
        caption="Projects"
        columns={columns}
        rows={[{ id: 'p-1', name: 'Acme rollout' }]}
        rowKey={(r) => r.id}
        rowTestId="row"
      />,
    );
    expect(screen.getByTestId('row-p-1')).toBeInTheDocument();
    expect(screen.getByTestId('cell-name-p-1')).toHaveTextContent('Acme rollout');
    expect(screen.getByRole('table')).toHaveAccessibleName('Projects');
  });

  it('shows a loading skeleton while isLoading', () => {
    render(<DataTable caption="c" columns={columns} rows={[]} rowKey={(r) => r.id} isLoading />);
    expect(screen.getByTestId('table-loading')).toBeInTheDocument();
  });

  it('shows the empty state with its next-action content', () => {
    render(
      <DataTable
        caption="c"
        columns={columns}
        rows={[]}
        rowKey={(r) => r.id}
        empty={<p>Queue is clear — nothing to claim.</p>}
      />,
    );
    expect(screen.getByTestId('table-empty')).toHaveTextContent('Queue is clear');
  });

  it('shows the error state with retry and correlation id', () => {
    const onRetry = vi.fn();
    render(
      <DataTable
        caption="c"
        columns={columns}
        rows={[]}
        rowKey={(r) => r.id}
        error={new Error('boom')}
        onRetry={onRetry}
        correlationId="corr-9"
      />,
    );
    expect(screen.getByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-9');
    screen.getByTestId('error-retry').click();
    expect(onRetry).toHaveBeenCalledOnce();
  });
});