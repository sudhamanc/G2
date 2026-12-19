/**
 * DataTable — accessible table for the workspace's moderate-size collections
 * (queue, overdue, oversight). Loading skeleton, empty and error states are
 * built in; large virtualized grids (AG Grid) stay a Studio concern.
 */
import type { ReactNode } from 'react';
import { EmptyState } from './EmptyState';
import { ErrorState } from './ErrorState';
import { Skeleton } from './Skeleton';

export interface ColumnDef<T> {
  /** Column header text. */
  header: string;
  /** Cell renderer. */
  render: (row: T) => ReactNode;
  /** Optional stable per-column test hook prefix. */
  cellTestId?: string;
  /** Numeric columns render end-aligned with tabular figures. */
  align?: 'start' | 'end';
}

export interface DataTableProps<T> {
  caption: string;
  columns: ColumnDef<T>[];
  rows: T[];
  /** Stable unique key per row (used for React keys and row test ids). */
  rowKey: (row: T) => string;
  /** Optional prefix for per-row test ids: `{rowTestId}-{key}`. */
  rowTestId?: string;
  isLoading?: boolean;
  error?: Error | null;
  onRetry?: () => void;
  correlationId?: string | null;
  /** Rendered when `rows` is empty and nothing is loading/errored. */
  empty?: ReactNode;
  /** Extra content below the table (e.g. pagination). */
  footer?: ReactNode;
}

export function DataTable<T>({
  caption,
  columns,
  rows,
  rowKey,
  rowTestId,
  isLoading = false,
  error = null,
  onRetry,
  correlationId,
  empty,
  footer,
}: DataTableProps<T>) {
  if (error) {
    return <ErrorState error={error} onRetry={onRetry} correlationId={correlationId} />;
  }
  if (isLoading) {
    return (
      <div data-testid="table-loading" role="status" aria-label="Loading">
        <Skeleton className="h-9 w-full" />
        <Skeleton className="mt-2 h-9 w-full" />
        <Skeleton className="mt-2 h-9 w-2/3" />
      </div>
    );
  }
  if (rows.length === 0) {
    return <div data-testid="table-empty">{empty ?? <EmptyState title="Nothing here" />}</div>;
  }
  return (
    <div className="overflow-x-auto rounded-lg border border-border bg-card">
      <table className="w-full border-collapse text-sm">
        <caption className="sr-only">{caption}</caption>
        <thead>
          <tr className="border-b border-border bg-muted/60 text-start">
            {columns.map((col) => (
              <th
                key={col.header}
                scope="col"
                className={`px-3 py-2 font-semibold text-foreground ${col.align === 'end' ? 'text-end' : 'text-start'}`}
              >
                {col.header}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const key = rowKey(row);
            return (
              <tr
                key={key}
                data-testid={rowTestId ? `${rowTestId}-${key}` : undefined}
                className="border-b border-border last:border-b-0 hover:bg-muted/40"
              >
                {columns.map((col) => (
                  <td
                    key={col.header}
                    data-testid={col.cellTestId ? `${col.cellTestId}-${key}` : undefined}
                    className={`px-3 py-2 align-middle ${col.align === 'end' ? 'text-end tabular-nums' : ''}`}
                  >
                    {col.render(row)}
                  </td>
                ))}
              </tr>
            );
          })}
        </tbody>
      </table>
      {footer}
    </div>
  );
}