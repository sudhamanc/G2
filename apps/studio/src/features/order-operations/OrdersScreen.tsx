/**
 * OrdersScreen — Studio `/operations/orders` (task 2.5; design › UI ›
 * OrdersScreen / States and data-testid conventions / Error model).
 *
 * The screen is role-gated (ORDER_OPERATIONS_VIEW_ROLES) so a caller without
 * `orderOperations` or `admin` sees the shared AccessRefused and no read is
 * issued. Gated content renders the plan-projection list from `useOrderPlans()`
 * with plan state/jeopardy badges and an open link that carries the product
 * order identifier as the router's `$orderId` param (never a hand-built URL).
 * A server 403 wins over other failures and renders AccessRefused with the TMF
 * reason and correlation id and no rows. The plan list has no live
 * subscription (LLD-D3): it converges on the 30 s projection poll.
 */
import { useState, type FormEvent } from 'react';
import {
  Link,
  useNavigate,
  type AnyRouter,
  type LinkOptions,
  type NavigateOptions,
} from '@tanstack/react-router';
import { AccessRefused, DataTable, EmptyState, StatusBadge, type ColumnDef } from '@galaxy/ui-kit';
import { RoleGate } from '@/components/RoleGate';
import { ORDER_OPERATIONS_VIEW_ROLES } from '@/lib/roles';
import { ApiError } from '@/lib/api/errors';
import { useOrderPlans, type OrderPlan } from './queries';

const ORDER_IDENTIFIER_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;
const ORDER_IDENTIFIER_ERROR =
  'Enter an order identifier of 1–128 letters, digits, hyphens or underscores only.';
const ORDER_DETAIL_PATH = '/operations/orders/$orderId';
const NO_VALUE = '—';

/**
 * The `/operations/orders/$orderId` route is registered in task 2.8. Until the
 * route exists in the shared route tree, the link options are typed against
 * `AnyRouter` so this screen compiles ahead of that wiring; navigation still
 * goes through the router's route path + params, never a hand-built URL.
 */
function orderDetailLinkOptions(orderId: string): LinkOptions<AnyRouter> {
  return { to: ORDER_DETAIL_PATH, params: { orderId } };
}

function orderDetailNavigateOptions(orderId: string): NavigateOptions<AnyRouter> {
  return { to: ORDER_DETAIL_PATH, params: { orderId } };
}

/** The order id to link to, only when it is a safe single path segment. */
function orderLinkTarget(plan: OrderPlan): string | null {
  const orderId = plan.productOrderId;
  if (!orderId || !ORDER_IDENTIFIER_PATTERN.test(orderId)) return null;
  return orderId;
}

function OrdersScreenContent() {
  const plans = useOrderPlans();
  const rows = plans.data ?? [];
  const navigate = useNavigate();
  const [identifier, setIdentifier] = useState('');
  const [validationError, setValidationError] = useState<string | null>(null);

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = identifier.trim();
    if (!ORDER_IDENTIFIER_PATTERN.test(trimmed)) {
      setValidationError(ORDER_IDENTIFIER_ERROR);
      return;
    }
    setValidationError(null);
    void navigate(orderDetailNavigateOptions(trimmed));
  }

  const refusal = plans.error instanceof ApiError && plans.error.isAccessRefused ? plans.error : null;
  const correlationId = plans.error instanceof ApiError ? plans.error.parsed.correlationId : null;
  const displayError: Error | null =
    plans.error && !refusal
      ? plans.error instanceof ApiError
        ? plans.error
        : new Error('Could not reach the API.')
      : null;

  const columns: ColumnDef<OrderPlan>[] = [
    {
      header: 'Order',
      cellTestId: 'order-plan-order',
      render: (plan) => plan.productOrderId ?? NO_VALUE,
    },
    {
      header: 'Plan state',
      cellTestId: 'order-plan-state',
      render: (plan) => <StatusBadge status={plan.state} />,
    },
    {
      header: 'Jeopardy',
      cellTestId: 'order-plan-jeopardy',
      render: (plan) =>
        plan.jeopardy ? <StatusBadge status="jeopardy" label="In jeopardy" /> : NO_VALUE,
    },
    {
      header: 'Generation',
      cellTestId: 'order-plan-generation',
      render: (plan) => plan.generation ?? NO_VALUE,
    },
    {
      header: 'Open',
      render: (plan) => {
        const orderId = orderLinkTarget(plan);
        if (orderId === null) return NO_VALUE;
        return (
          <Link
            {...orderDetailLinkOptions(orderId)}
            data-testid={`order-plan-open-${orderId}`}
            aria-label={`Open order ${orderId}`}
            className="text-primary underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          >
            Open
          </Link>
        );
      },
    },
  ];

  return (
    <div data-testid="order-operations-screen" className="flex flex-col gap-4">
      <div>
        <h2 id="order-operations-heading" className="text-base font-semibold text-foreground">
          Order operations
        </h2>
        <p className="text-sm text-muted-foreground">
          Plans and orders read from the orchestration status projections. Data refreshes on the
          30-second projection poll.
        </p>
      </div>

      <section aria-labelledby="order-open-heading" className="flex flex-col gap-3">
        <h3 id="order-open-heading" className="text-sm font-semibold text-foreground">
          Open an order by identifier
        </h3>
        <form
          data-testid="order-open-form"
          onSubmit={handleSubmit}
          noValidate
          className="flex flex-wrap items-end gap-2"
        >
          <label htmlFor="order-open-id" className="flex flex-col gap-1 text-sm text-muted-foreground">
            Order identifier
            <input
              id="order-open-id"
              name="orderId"
              data-testid="order-open-input"
              type="text"
              value={identifier}
              onChange={(event) => {
                setIdentifier(event.target.value);
                setValidationError(null);
              }}
              aria-invalid={validationError ? true : undefined}
              aria-describedby={validationError ? 'order-open-error' : undefined}
              autoComplete="off"
              className="rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            />
          </label>
          <button
            type="submit"
            data-testid="order-open-submit"
            className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          >
            Open order
          </button>
        </form>
        {validationError ? (
          <p id="order-open-error" data-testid="order-open-error" role="alert" className="text-sm text-danger">
            {validationError}
          </p>
        ) : null}
      </section>

      <section aria-labelledby="order-plans-heading" className="flex flex-col gap-3">
        <h3 id="order-plans-heading" className="text-sm font-semibold text-foreground">
          Orders and plans
        </h3>

        {refusal ? (
          <AccessRefused
            message="You do not have permission to view order plans."
            reason={refusal.reason}
            correlationId={refusal.parsed.correlationId}
          />
        ) : (
          <div data-testid="order-plans-list">
            <DataTable
              caption="Order plans from the orchestration status projection"
              columns={columns}
              rows={rows}
              rowKey={(plan) => plan.id}
              rowTestId="order-plan-row"
              isLoading={plans.isLoading}
              error={displayError}
              onRetry={() => void plans.refetch()}
              correlationId={correlationId}
              empty={
                <EmptyState
                  testId="order-plans-empty"
                  title="No order plans yet"
                  description="Open an order by its identifier above, or wait for the next order to arrive — plans appear here once orchestration has built them."
                />
              }
              footer={
                plans.totalCount !== null && plans.totalCount > rows.length ? (
                  <p className="px-3 py-2 text-xs text-muted-foreground">
                    Showing the first 100 of {plans.totalCount} orders.
                  </p>
                ) : null
              }
            />
          </div>
        )}
      </section>
    </div>
  );
}

export function OrdersScreen() {
  return (
    <RoleGate roles={ORDER_OPERATIONS_VIEW_ROLES}>
      <OrdersScreenContent />
    </RoleGate>
  );
}
