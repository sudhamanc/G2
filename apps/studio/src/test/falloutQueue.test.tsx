/**
 * Task 2.4 — reusable FalloutQueue component (design › UI › Fallout actions;
 * LLD-D5; threat-model T2, T3, R1, R2).
 *
 * Verifies:
 * - rows show order, plan item, step (from the plan-item projection job map),
 *   reason (plus failureCode), attempts and the Retry/Skip/Compensate triggers;
 * - Compensate is offered only when the job's `pastPONR === false` (fail
 *   closed when the job is missing, pending, or `pastPONR` is not false), and
 *   there is no cancel action;
 * - a missing job reads "Loading step…" while the job projection is pending
 *   and "—" once settled, with Compensate hidden;
 * - every trigger is a ConfirmAction with the exact design copy and test hooks;
 * - confirming posts `{ action }` with an `Idempotency-Key` header, closes the
 *   dialog, shows the status message and clears the banner on 200;
 * - the same confirmation resubmitted twice carries the same key, and a new
 *   confirmation gets a new key; dismissing sends no POST;
 * - 409/403 render the `fallout-action-error` banner with reason, message and
 *   correlation id, close the dialog and refresh the queue (a resolved task
 *   leaves the queue; a forbidden action leaves the item listed); a network
 *   error renders the same banner without a correlation id;
 * - axe (WCAG 2.2 AA tags) is clean with a confirmation dialog open.
 */
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import axe from 'axe-core';
import { describe, expect, it } from 'vitest';
import { FalloutQueue } from '@/features/order-operations/FalloutQueue';
import {
  useJobsByPlan,
  useOpenFalloutTasks,
  type FalloutTaskProjection,
  type PlanJob,
} from '@/features/order-operations/queries';
import { falloutTaskFixture, fakeStudioClients, jobFixture, type FakeClientOptions } from './helpers';
import { renderStudioProviders } from './studioRender';

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/* -------------------------------------------------------------------------- */
/* Fixtures                                                                   */
/* -------------------------------------------------------------------------- */

const FT2 = falloutTaskFixture({ id: 'ft-2' });
const FT4 = falloutTaskFixture({ id: 'ft-4' });
const FT6 = falloutTaskFixture({ id: 'ft-6' });

/** Seed jobs: pi-2 (pre-PONR), pi-4 (pre-PONR), pi-6 (past PONR). */
const ACTIVE_JOBS: PlanJob[] = [
  jobFixture({ id: 'pi-2' }),
  jobFixture({ id: 'pi-4' }),
  jobFixture({ id: 'pi-6' }),
];
const ACTIVE_JOB_MAP = new Map(ACTIVE_JOBS.map((job) => [job.id, job] as const));
const NO_JOBS = new Map<string, PlanJob>();

/* -------------------------------------------------------------------------- */
/* Helpers                                                                    */
/* -------------------------------------------------------------------------- */

interface QueueProps {
  tasks: readonly FalloutTaskProjection[];
  jobs?: ReadonlyMap<string, PlanJob> | readonly PlanJob[];
  jobsPending?: boolean;
}

/** Render the reusable queue directly with fake clients. */
function renderQueue(props: QueueProps, clients: FakeClientOptions = {}) {
  const fake = fakeStudioClients(clients);
  const rendered = renderStudioProviders(<FalloutQueue {...props} />, { endpoint: null, clients: fake });
  return { ...rendered, fake };
}

/** The global queue view wiring (useOpenFalloutTasks + useJobsByPlan). */
function GlobalQueueHarness() {
  const tasks = useOpenFalloutTasks();
  const planIds = (tasks.data ?? []).map((task) => task.planId);
  const jobs = useJobsByPlan(planIds);
  return <FalloutQueue tasks={tasks.data ?? []} jobs={jobs.jobs} jobsPending={jobs.isPending} />;
}

/** GET handler for the global queue harness: tasks + jobs filtered by planId. */
function queueGet(tasks: () => FalloutTaskProjection[]) {
  return async (path: string, query?: Record<string, unknown>) => {
    if (path === '/falloutTask') return { data: tasks() };
    if (path === '/job') {
      const planId = typeof query?.planId === 'string' ? query.planId : '';
      return { data: ACTIVE_JOBS.filter((job) => job.processFlowId === planId) };
    }
    return { data: [] };
  };
}

/** Exact design copy for the three confirmations. */
const COPY = {
  retry: {
    title: 'Retry fallout for "Activate security"?',
    description:
      'Re-runs the failed step on a new attempt. The action is audited with you as the operator.',
    confirm: 'Retry item',
  },
  skip: {
    title: 'Skip "Activate security"?',
    description:
      'Marks the item skipped and releases its dependants. The projection reflects the result.',
    confirm: 'Skip item',
  },
  compensate: {
    title: 'Compensate "Activate security"?',
    description:
      "Runs the pattern's compensation steps in reverse order. Offered only before the point of no return; the server enforces it.",
    confirm: 'Compensate item',
  },
} as const;

/* -------------------------------------------------------------------------- */
/* Rows and columns                                                           */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_fallout__rows_and_columns', () => {
  it('lists order, plan item, step, reason, attempts and actions for each open task', () => {
    renderQueue({ tasks: [FT2, FT4], jobs: ACTIVE_JOB_MAP });

    expect(screen.getByRole('columnheader', { name: 'Order' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Plan item' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Step' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Reason' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Attempts' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Actions' })).toBeInTheDocument();

    expect(screen.getByTestId('fallout-row-ft-2')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-order-ft-2')).toHaveTextContent('po-1');
    expect(screen.getByTestId('fallout-item-ft-2')).toHaveTextContent('pi-2');
    expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security');
    expect(screen.getByTestId('fallout-reason-ft-2')).toHaveTextContent('adapter-timeout');
    expect(screen.getByTestId('fallout-attempts-ft-2')).toHaveTextContent('3');

    expect(screen.getByTestId('fallout-row-ft-4')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-order-ft-4')).toHaveTextContent('po-2');
    expect(screen.getByTestId('fallout-item-ft-4')).toHaveTextContent('pi-4');
    expect(screen.getByTestId('fallout-step-ft-4')).toHaveTextContent('Design connectivity');
    expect(screen.getByTestId('fallout-reason-ft-4')).toHaveTextContent('callback-timeout');
    expect(screen.getByTestId('fallout-attempts-ft-4')).toHaveTextContent('1');

    expect(screen.getByTestId('fallout-action-retry-ft-2')).toHaveTextContent('Retry');
    expect(screen.getByTestId('fallout-action-skip-ft-2')).toHaveTextContent('Skip');
    expect(screen.getByTestId('fallout-action-compensate-ft-2')).toHaveTextContent('Compensate');
  });

  it("accepts the order page's plan.job[] array for steps and PONR", () => {
    renderQueue({ tasks: [FT2], jobs: ACTIVE_JOBS });
    expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security');
    expect(screen.getByTestId('fallout-action-compensate-ft-2')).toBeInTheDocument();
  });

  it('shows the failure code alongside the failure reason when present', () => {
    const task = falloutTaskFixture({
      id: 'ft-x',
      failureReason: 'target-4xx',
      failureCode: 'http-4xx',
    });
    renderQueue({ tasks: [task], jobs: ACTIVE_JOB_MAP });
    const cell = screen.getByTestId('fallout-reason-ft-x');
    expect(cell).toHaveTextContent('target-4xx');
    expect(cell).toHaveTextContent('http-4xx');
  });

  it('renders an em dash for missing optional fields and a settled missing job', () => {
    const task = falloutTaskFixture({
      id: 'ft-9',
      productOrderId: undefined,
      attempts: undefined,
      failureReason: undefined,
      failureCode: undefined,
    });
    renderQueue({ tasks: [task], jobs: NO_JOBS, jobsPending: false });
    expect(screen.getByTestId('fallout-order-ft-9')).toHaveTextContent('—');
    expect(screen.getByTestId('fallout-item-ft-9')).toHaveTextContent('pi-2');
    expect(screen.getByTestId('fallout-step-ft-9')).toHaveTextContent('—');
    expect(screen.getByTestId('fallout-reason-ft-9')).toHaveTextContent('—');
    expect(screen.getByTestId('fallout-attempts-ft-9')).toHaveTextContent('—');
    expect(screen.queryByTestId('fallout-action-compensate-ft-9')).not.toBeInTheDocument();
    expect(screen.getByTestId('fallout-action-retry-ft-9')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-action-skip-ft-9')).toBeInTheDocument();
  });
});

/* -------------------------------------------------------------------------- */
/* PONR gating — Compensate offered only when job.pastPONR === false          */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_fallout__compensate_offered_pre_ponr_only', () => {
  it('offers Compensate only when the job pastPONR is explicitly false and never offers cancel', () => {
    renderQueue({ tasks: [FT2, FT6], jobs: ACTIVE_JOB_MAP });

    expect(screen.getByTestId('fallout-action-compensate-ft-2')).toBeInTheDocument();
    expect(screen.queryByTestId('fallout-action-compensate-ft-6')).not.toBeInTheDocument();

    for (const taskId of ['ft-2', 'ft-6']) {
      expect(screen.getByTestId(`fallout-action-retry-${taskId}`)).toBeInTheDocument();
      expect(screen.getByTestId(`fallout-action-skip-${taskId}`)).toBeInTheDocument();
      expect(screen.queryByTestId(`fallout-action-cancel-${taskId}`)).not.toBeInTheDocument();
    }
  });

  it('hides Compensate when pastPONR is not explicitly false (fail closed)', () => {
    const jobWithoutPastPonr: PlanJob = { ...jobFixture({ id: 'pi-2' }), pastPONR: undefined };
    renderQueue({ tasks: [FT2], jobs: new Map([['pi-2', jobWithoutPastPonr]]) });
    expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security');
    expect(screen.queryByTestId('fallout-action-compensate-ft-2')).not.toBeInTheDocument();
    expect(screen.getByTestId('fallout-action-retry-ft-2')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-action-skip-ft-2')).toBeInTheDocument();
  });

  it('shows "Loading step…" while jobs are pending, then "—" once settled, with Compensate hidden', async () => {
    let resolveJobs: ((value: { data?: unknown }) => void) | undefined;
    const jobsPromise = new Promise<{ data?: unknown }>((resolve) => {
      resolveJobs = resolve;
    });
    const fake = fakeStudioClients({
      GET: async (path) => {
        if (path === '/falloutTask') return { data: [FT2] };
        if (path === '/job') return jobsPromise;
        return { data: [] };
      },
    });
    renderStudioProviders(<GlobalQueueHarness />, { endpoint: null, clients: fake });

    await screen.findByTestId('fallout-row-ft-2');
    expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Loading step…');
    expect(screen.queryByTestId('fallout-action-compensate-ft-2')).not.toBeInTheDocument();
    expect(screen.getByTestId('fallout-action-retry-ft-2')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-action-skip-ft-2')).toBeInTheDocument();

    await act(async () => {
      resolveJobs?.({ data: [] });
    });
    await waitFor(() => expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('—'));
    expect(screen.queryByTestId('fallout-action-compensate-ft-2')).not.toBeInTheDocument();
    expect(screen.getByTestId('fallout-action-retry-ft-2')).toBeInTheDocument();
    expect(screen.getByTestId('fallout-action-skip-ft-2')).toBeInTheDocument();
  });
});

/* -------------------------------------------------------------------------- */
/* Exact copy and test hooks                                                  */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_fallout__copy_and_dialog_hooks', () => {
  it('opens ConfirmAction dialogs with the exact copy and test hooks', async () => {
    const user = userEvent.setup();
    renderQueue({ tasks: [FT2], jobs: ACTIVE_JOB_MAP });

    expect(screen.getByTestId('fallout-action-retry-ft-2')).toHaveTextContent('Retry');
    expect(screen.getByTestId('fallout-action-skip-ft-2')).toHaveTextContent('Skip');
    expect(screen.getByTestId('fallout-action-compensate-ft-2')).toHaveTextContent('Compensate');

    for (const action of ['retry', 'skip', 'compensate'] as const) {
      await user.click(screen.getByTestId(`fallout-action-${action}-ft-2`));
      const dialog = await screen.findByTestId(`fallout-action-dialog-${action}-ft-2`);
      expect(within(dialog).getByText(COPY[action].title)).toBeInTheDocument();
      expect(within(dialog).getByText(COPY[action].description)).toBeInTheDocument();
      expect(within(dialog).getByTestId(`fallout-action-confirm-${action}-ft-2`)).toHaveTextContent(
        COPY[action].confirm,
      );
      const dismiss = within(dialog).getByTestId(`fallout-action-dialog-${action}-ft-2-cancel`);
      expect(dismiss).toHaveTextContent('Cancel');
      await user.click(dismiss);
      await waitFor(() => expect(screen.queryByTestId(`fallout-action-dialog-${action}-ft-2`)).not.toBeInTheDocument());
    }
  });
});

/* -------------------------------------------------------------------------- */
/* Confirmed actions: POST body, Idempotency-Key, success flow                */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_fallout__retry_confirmed_once', () => {
  it('posts { action: "retry" } with Idempotency-Key, closes the dialog, shows status and refreshes the queue', async () => {
    const user = userEvent.setup();
    let listCalls = 0;
    const fake = fakeStudioClients({
      GET: async (path, query) => {
        if (path === '/falloutTask') {
          listCalls += 1;
          return { data: listCalls === 1 ? [FT2] : [] };
        }
        if (path === '/job') {
          const planId = typeof query?.planId === 'string' ? query.planId : '';
          return { data: ACTIVE_JOBS.filter((job) => job.processFlowId === planId) };
        }
        return { data: [] };
      },
      POST: async () => ({
        data: falloutTaskFixture({ id: 'ft-2', state: 'resolved', lastAction: 'retry' }),
      }),
    });
    renderStudioProviders(<GlobalQueueHarness />, { endpoint: null, clients: fake });

    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() => expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security'));

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-retry-ft-2'));

    await waitFor(() => expect(fake.calls.filter((call) => call.method === 'POST')).toHaveLength(1));
    const post = fake.calls.find((call) => call.method === 'POST');
    expect(post?.path).toBe('/falloutTask/{id}/actions');
    expect(post?.pathParams).toEqual({ id: 'ft-2' });
    expect(post?.body).toEqual({ action: 'retry' });
    expect(post?.headers?.['Idempotency-Key']).toMatch(UUID_RE);

    await waitFor(() => expect(screen.queryByTestId('fallout-action-dialog-retry-ft-2')).not.toBeInTheDocument());
    const status = await screen.findByTestId('fallout-action-status');
    expect(status).toHaveAttribute('role', 'status');
    expect(status).toHaveTextContent('Action applied — the projection is refreshing.');
    expect(screen.queryByTestId('fallout-action-error')).not.toBeInTheDocument();

    await waitFor(() => {
      const listGets = fake.calls.filter((call) => call.method === 'GET' && call.path === '/falloutTask');
      expect(listGets.length).toBeGreaterThanOrEqual(2);
    });
    await waitFor(() => expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument());
  });
});

describe('studio__order_ops_fallout__skip_and_compensate_post_actions', () => {
  it('skip posts { action: "skip" } with an Idempotency-Key', async () => {
    const user = userEvent.setup();
    const fake = fakeStudioClients({
      POST: async () => ({
        data: falloutTaskFixture({ id: 'ft-2', state: 'resolved', lastAction: 'skip' }),
      }),
    });
    renderStudioProviders(<FalloutQueue tasks={[FT2]} jobs={ACTIVE_JOB_MAP} />, {
      endpoint: null,
      clients: fake,
    });

    await user.click(screen.getByTestId('fallout-action-skip-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-skip-ft-2'));

    await waitFor(() => expect(fake.calls.some((call) => call.method === 'POST')).toBe(true));
    const post = fake.calls.find((call) => call.method === 'POST');
    expect(post?.path).toBe('/falloutTask/{id}/actions');
    expect(post?.pathParams).toEqual({ id: 'ft-2' });
    expect(post?.body).toEqual({ action: 'skip' });
    expect(post?.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    await waitFor(() => expect(screen.queryByTestId('fallout-action-dialog-skip-ft-2')).not.toBeInTheDocument());
  });

  it('compensate posts { action: "compensate" } with an Idempotency-Key', async () => {
    const user = userEvent.setup();
    const fake = fakeStudioClients({
      POST: async () => ({
        data: falloutTaskFixture({ id: 'ft-2', state: 'resolved', lastAction: 'compensate' }),
      }),
    });
    renderStudioProviders(<FalloutQueue tasks={[FT2]} jobs={ACTIVE_JOB_MAP} />, {
      endpoint: null,
      clients: fake,
    });

    await user.click(screen.getByTestId('fallout-action-compensate-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-compensate-ft-2'));

    await waitFor(() => expect(fake.calls.some((call) => call.method === 'POST')).toBe(true));
    const post = fake.calls.find((call) => call.method === 'POST');
    expect(post?.path).toBe('/falloutTask/{id}/actions');
    expect(post?.pathParams).toEqual({ id: 'ft-2' });
    expect(post?.body).toEqual({ action: 'compensate' });
    expect(post?.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    await waitFor(() => expect(screen.queryByTestId('fallout-action-dialog-compensate-ft-2')).not.toBeInTheDocument());
  });
});

/* -------------------------------------------------------------------------- */
/* Idempotency key lifecycle                                                  */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_fallout__same_key_resubmitted_once', () => {
  it('the same confirmation resubmitted twice carries the same Idempotency-Key', async () => {
    const user = userEvent.setup();
    const fake = fakeStudioClients({
      POST: async () => ({
        data: falloutTaskFixture({ id: 'ft-2', state: 'resolved', lastAction: 'retry' }),
      }),
    });
    renderStudioProviders(<FalloutQueue tasks={[FT2]} jobs={ACTIVE_JOB_MAP} />, {
      endpoint: null,
      clients: fake,
    });

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    const confirm = await screen.findByTestId('fallout-action-confirm-retry-ft-2');

    // Two submit attempts for the same open confirmation dialog: both reuse
    // the dialog instance's key so the server applies the action once.
    act(() => {
      confirm.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
      confirm.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
    });

    await waitFor(() =>
      expect(fake.calls.filter((call) => call.method === 'POST')).toHaveLength(2),
    );
    const posts = fake.calls.filter((call) => call.method === 'POST');
    expect(posts[0]?.body).toEqual({ action: 'retry' });
    expect(posts[1]?.body).toEqual({ action: 'retry' });
    const firstKey = posts[0]?.headers?.['Idempotency-Key'];
    const secondKey = posts[1]?.headers?.['Idempotency-Key'];
    expect(firstKey).toMatch(UUID_RE);
    expect(secondKey).toBe(firstKey);

    await waitFor(() => expect(screen.queryByTestId('fallout-action-dialog-retry-ft-2')).not.toBeInTheDocument());
  });
});

describe('studio__order_ops_fallout__new_confirmation_new_key', () => {
  it('a new confirmation creates a new key and a 200 clears the previous error banner', async () => {
    const user = userEvent.setup();
    let postCalls = 0;
    const fake = fakeStudioClients({
      POST: async () => {
        postCalls += 1;
        if (postCalls === 1) {
          return {
            error: {
              status: 403,
              code: 'Forbidden',
              reason: 'Forbidden',
              message: 'Caller lacks orchestrationCommand.',
              correlationId: 'corr-5',
            },
          };
        }
        return { data: falloutTaskFixture({ id: 'ft-2', state: 'resolved', lastAction: 'retry' }) };
      },
    });
    renderStudioProviders(<FalloutQueue tasks={[FT2]} jobs={ACTIVE_JOB_MAP} />, {
      endpoint: null,
      clients: fake,
    });

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-retry-ft-2'));
    await screen.findByTestId('fallout-action-error');
    await waitFor(() => expect(screen.queryByTestId('fallout-action-dialog-retry-ft-2')).not.toBeInTheDocument());

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-retry-ft-2'));

    await waitFor(() => expect(fake.calls.filter((call) => call.method === 'POST')).toHaveLength(2));
    const posts = fake.calls.filter((call) => call.method === 'POST');
    const firstKey = posts[0]?.headers?.['Idempotency-Key'];
    const secondKey = posts[1]?.headers?.['Idempotency-Key'];
    expect(firstKey).toMatch(UUID_RE);
    expect(secondKey).toMatch(UUID_RE);
    expect(secondKey).not.toBe(firstKey);

    await waitFor(() =>
      expect(screen.getByTestId('fallout-action-status')).toHaveTextContent(
        'Action applied — the projection is refreshing.',
      ),
    );
    expect(screen.queryByTestId('fallout-action-error')).not.toBeInTheDocument();
  });
});

/* -------------------------------------------------------------------------- */
/* Dismiss                                                                    */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_fallout__dismiss_sends_nothing', () => {
  it('dismissing the confirmation sends no POST and keeps the item listed', async () => {
    const user = userEvent.setup();
    const fake = fakeStudioClients({});
    renderStudioProviders(<FalloutQueue tasks={[FT2]} jobs={ACTIVE_JOB_MAP} />, {
      endpoint: null,
      clients: fake,
    });

    await user.click(screen.getByTestId('fallout-action-skip-ft-2'));
    const dismiss = await screen.findByTestId('fallout-action-dialog-skip-ft-2-cancel');
    await user.click(dismiss);

    await waitFor(() => expect(screen.queryByTestId('fallout-action-dialog-skip-ft-2')).not.toBeInTheDocument());
    expect(fake.calls.filter((call) => call.method === 'POST')).toHaveLength(0);
    expect(screen.getByTestId('fallout-row-ft-2')).toBeInTheDocument();
  });
});

/* -------------------------------------------------------------------------- */
/* Refusals and errors                                                        */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_fallout__conflict_shown_queue_refreshed', () => {
  it('a 409 Conflict renders reason and correlation id, closes the dialog and refreshes the queue', async () => {
    const user = userEvent.setup();
    let listCalls = 0;
    const fake = fakeStudioClients({
      GET: async (path, query) => {
        if (path === '/falloutTask') {
          listCalls += 1;
          return { data: listCalls === 1 ? [FT2] : [] };
        }
        if (path === '/job') {
          const planId = typeof query?.planId === 'string' ? query.planId : '';
          return { data: ACTIVE_JOBS.filter((job) => job.processFlowId === planId) };
        }
        return { data: [] };
      },
      POST: async () => ({
        error: {
          status: 409,
          code: 'Conflict',
          reason: 'Conflict',
          message: 'The task is already resolved.',
          correlationId: 'corr-4',
        },
      }),
    });
    renderStudioProviders(<GlobalQueueHarness />, { endpoint: null, clients: fake });

    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() => expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security'));

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-retry-ft-2'));

    const banner = await screen.findByTestId('fallout-action-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('fallout-action-error-reason')).toHaveTextContent('Conflict');
    expect(within(banner).getByTestId('fallout-action-error-message')).toHaveTextContent(
      'The task is already resolved.',
    );
    expect(within(banner).getByTestId('fallout-action-error-correlation-id')).toHaveTextContent('corr-4');

    const post = fake.calls.find((call) => call.method === 'POST');
    expect(post?.body).toEqual({ action: 'retry' });
    expect(post?.headers?.['Idempotency-Key']).toMatch(UUID_RE);

    await waitFor(() => expect(screen.queryByTestId('fallout-action-dialog-retry-ft-2')).not.toBeInTheDocument());
    await waitFor(() => {
      const listGets = fake.calls.filter((call) => call.method === 'GET' && call.path === '/falloutTask');
      expect(listGets.length).toBeGreaterThanOrEqual(2);
    });
    await waitFor(() => expect(screen.queryByTestId('fallout-row-ft-2')).not.toBeInTheDocument());
  });
});

describe('studio__order_ops_fallout__forbidden_shown_item_stays', () => {
  it('a 403 Forbidden renders the banner and leaves the item in the open queue', async () => {
    const user = userEvent.setup();
    const fake = fakeStudioClients({
      GET: queueGet(() => [FT2]),
      POST: async () => ({
        error: {
          status: 403,
          code: 'Forbidden',
          reason: 'Forbidden',
          message: 'Caller lacks orchestrationCommand.',
          correlationId: 'corr-5',
        },
      }),
    });
    renderStudioProviders(<GlobalQueueHarness />, { endpoint: null, clients: fake });

    await screen.findByTestId('fallout-row-ft-2');
    await waitFor(() => expect(screen.getByTestId('fallout-step-ft-2')).toHaveTextContent('Activate security'));

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-retry-ft-2'));

    const banner = await screen.findByTestId('fallout-action-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('fallout-action-error-reason')).toHaveTextContent('Forbidden');
    expect(within(banner).getByTestId('fallout-action-error-message')).toHaveTextContent(
      'Caller lacks orchestrationCommand.',
    );
    expect(within(banner).getByTestId('fallout-action-error-correlation-id')).toHaveTextContent('corr-5');

    await waitFor(() => expect(screen.queryByTestId('fallout-action-dialog-retry-ft-2')).not.toBeInTheDocument());
    await waitFor(() => {
      const listGets = fake.calls.filter((call) => call.method === 'GET' && call.path === '/falloutTask');
      expect(listGets.length).toBeGreaterThanOrEqual(2);
    });
    expect(screen.getByTestId('fallout-row-ft-2')).toBeInTheDocument();
  });
});

describe('studio__order_ops_fallout__network_error_banner', () => {
  it('a network error renders the banner without a correlation id and closes the dialog', async () => {
    const user = userEvent.setup();
    const fake = fakeStudioClients({
      POST: async () => {
        throw new Error('Failed to fetch');
      },
    });
    renderStudioProviders(<FalloutQueue tasks={[FT2]} jobs={ACTIVE_JOB_MAP} />, {
      endpoint: null,
      clients: fake,
    });

    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await user.click(await screen.findByTestId('fallout-action-confirm-retry-ft-2'));

    const banner = await screen.findByTestId('fallout-action-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('fallout-action-error-message')).toHaveTextContent(
      'Could not reach the API.',
    );
    expect(within(banner).queryByTestId('fallout-action-error-reason')).not.toBeInTheDocument();
    expect(within(banner).queryByTestId('fallout-action-error-correlation-id')).not.toBeInTheDocument();
    await waitFor(() => expect(screen.queryByTestId('fallout-action-dialog-retry-ft-2')).not.toBeInTheDocument());
  });
});

/* -------------------------------------------------------------------------- */
/* Accessibility (axe, WCAG 2.2 AA)                                           */
/* -------------------------------------------------------------------------- */

describe('studio__order_ops_fallout__keyboard_navigation', () => {
  it('opens with the keyboard and closes on Escape without sending a POST', async () => {
    const user = userEvent.setup();
    const fake = fakeStudioClients({});
    renderStudioProviders(<FalloutQueue tasks={[FT2]} jobs={ACTIVE_JOB_MAP} />, {
      endpoint: null,
      clients: fake,
    });

    const trigger = screen.getByTestId('fallout-action-skip-ft-2');
    trigger.focus();
    await user.keyboard('{Enter}');
    const dialog = await screen.findByTestId('fallout-action-dialog-skip-ft-2');
    expect(within(dialog).getByTestId('fallout-action-confirm-skip-ft-2')).toBeInTheDocument();
    expect(within(dialog).getByTestId('fallout-action-dialog-skip-ft-2-cancel')).toBeInTheDocument();

    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByTestId('fallout-action-dialog-skip-ft-2')).not.toBeInTheDocument());
    expect(fake.calls.filter((call) => call.method === 'POST')).toHaveLength(0);
  });
});

describe('studio__order_ops_fallout__accessibility', () => {
  it('is axe-clean with a confirmation dialog open', async () => {
    const user = userEvent.setup();
    renderQueue({ tasks: [FT2, FT6], jobs: ACTIVE_JOB_MAP });
    await user.click(screen.getByTestId('fallout-action-retry-ft-2'));
    await screen.findByTestId('fallout-action-dialog-retry-ft-2');

    const results = await axe.run(document.body, {
      runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
    });
    expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
  });
});
