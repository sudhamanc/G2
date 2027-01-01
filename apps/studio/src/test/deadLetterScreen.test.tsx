/**
 * Task 1.3 — DeadLetterScreen (/operations/dead-letter): dead-letter list,
 * message detail, confirmed idempotent redrive, role gate, not-configured
 * notice and the pinned state precedence (design › UI › Routes and screens /
 * States and data-testid conventions / Event-type parsing and body rendering /
 * Queries; threat-model S4, T3, T4, I1, I10, V-7, ADV-2 m-5308).
 *
 * Verifies S1–S17 of the studio spec delta plus the hostile `messageId` case
 * (ADV-2 m-5308), the 30 s fallback poll, zero reads on a role-gate miss or an
 * unconfigured address and axe (WCAG 2.2 AA tags) on every state and dialog.
 */
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { QueryClient } from '@tanstack/react-query';
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from '@tanstack/react-router';
import axe from 'axe-core';
import { describe, expect, it, vi } from 'vitest';
import { FALLBACK_POLL_MS } from '@galaxy/ui-kit';
import { DeadLetterScreen } from '@/features/order-operations/DeadLetterScreen';
import {
  deadLetterFixture,
  fakeStudioClients,
  redriveResultFixture,
  tmfError,
  type FakeClients,
  type FakeClientOptions,
} from './helpers';
import { renderStudioProviders, type StudioRenderOptions } from './studioRender';

const PATH = '/operations/dead-letter';
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const EVENT_OPERATOR = { sub: 'ev-1', groups: ['eventOperator'] };

const DL1 = deadLetterFixture({ id: 'dl-1' });
const DL2 = deadLetterFixture({ id: 'dl-2' });
const DL3 = deadLetterFixture({ id: 'dl-3' });

/* -------------------------------------------------------------------------- */
/* Helpers                                                                    */
/* -------------------------------------------------------------------------- */

/** A generated-client GET response shape with a raw `X-Total-Count` header. */
function responseWithTotal<T>(data: T[], total: number | null = data.length): { data: T[]; response: Response } {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  if (total !== null) headers.set('X-Total-Count', String(total));
  return { data, response: new Response(null, { status: 200, headers }) };
}

function createDeadLetterTestRouter(initialPath: string) {
  const root = createRootRoute({ component: Outlet });
  const deadLetterRoute = createRoute({
    getParentRoute: () => root,
    path: PATH,
    component: DeadLetterScreen,
  });
  return createRouter({
    routeTree: root.addChildren([deadLetterRoute]),
    history: createMemoryHistory({ initialEntries: [initialPath] }),
  });
}

interface RenderDeadLetterOptions extends StudioRenderOptions {
  path?: string;
}

async function renderDeadLetter(opts: RenderDeadLetterOptions = {}) {
  const { path, ...studioOpts } = opts;
  const router = createDeadLetterTestRouter(path ?? PATH);
  const rendered = renderStudioProviders(<RouterProvider router={router} />, {
    user: EVENT_OPERATOR,
    endpoint: null,
    ...studioOpts,
  });
  await vi.waitFor(() => {
    if (router.state.isLoading) throw new Error('router still loading');
  });
  return { ...rendered, router };
}

/** A fake Studio client set whose event-hub client is null (not configured). */
function unconfiguredClients(opts: FakeClientOptions = {}): FakeClients {
  const fake = fakeStudioClients(opts);
  return { clients: { ...fake.clients, eventHub: null }, calls: fake.calls };
}

function expectFallbackPoll(queryClient: QueryClient, queryKey: readonly unknown[]): void {
  const query = queryClient.getQueryCache().find({ queryKey, exact: true });
  expect(query).toBeDefined();
  const poll = query?.observers[0]?.options.refetchInterval;
  expect(poll).toBe(FALLBACK_POLL_MS);
  expect(poll).toBeGreaterThanOrEqual(30_000);
}

async function expectNoViolations(container: HTMLElement) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
}

/* -------------------------------------------------------------------------- */
/* S1/S2/S3 — list, unknown event type, empty state                           */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_list__shows_active_consumers', () => {
  it('lists dl-1 and dl-2 with consumer, message id, receive count, event type, Inspect and Redrive', async () => {
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1, DL2], 2) : { data: [] }),
      },
    });

    expect(await screen.findByTestId('dead-letter-screen')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Dead-letter queue' })).toBeInTheDocument();

    expect(await screen.findByTestId('dead-letter-row-dl-1')).toBeInTheDocument();
    expect(screen.getByTestId('dead-letter-row-dl-2')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-dl-3')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-other')).not.toBeInTheDocument();

    expect(screen.getByTestId('dead-letter-consumer-dl-1')).toHaveTextContent('walking-skeleton-demo');
    expect(screen.getByTestId('dead-letter-message-id-dl-1')).toHaveTextContent('dl-1');
    expect(screen.getByTestId('dead-letter-receive-count-dl-1')).toHaveTextContent('5');
    expect(screen.getByTestId('dead-letter-event-type-dl-1')).toHaveTextContent(
      'galaxy.product-ordering.ProductOrderStateChangeEvent',
    );

    expect(screen.getByTestId('dead-letter-consumer-dl-2')).toHaveTextContent('project-management');
    expect(screen.getByTestId('dead-letter-message-id-dl-2')).toHaveTextContent('dl-2');
    expect(screen.getByTestId('dead-letter-receive-count-dl-2')).toHaveTextContent('2');
    expect(screen.getByTestId('dead-letter-event-type-dl-2')).toHaveTextContent(
      'galaxy.orchestration.PlanItemFalloutEvent',
    );

    // Inspect links to the same route with the message id as the search param.
    const inspect = screen.getByTestId('dead-letter-open-dl-1');
    expect(inspect.tagName).toBe('A');
    expect(inspect.getAttribute('href')).toContain(`${PATH}?messageId=dl-1`);
    expect(screen.getByTestId('dead-letter-open-dl-2').getAttribute('href')).toContain(
      `${PATH}?messageId=dl-2`,
    );
    // Redrive triggers are keyboard-operable buttons.
    expect(screen.getByTestId('dead-letter-redrive-dl-1')).toHaveTextContent('Redrive');

    // Exactly one list read with limit 100; nothing else is called.
    const listGets = rendered.calls.filter((call) => call.path === '/deadLetter');
    expect(listGets).toHaveLength(1);
    expect(listGets[0]?.method).toBe('GET');
    expect(listGets[0]?.query).toEqual({ limit: 100 });
    expect(listGets[0]?.pathParams).toBeUndefined();
    expect(rendered.calls.every((call) => call.method === 'GET' && call.path === '/deadLetter')).toBe(true);

    // No footer when X-Total-Count equals the returned rows; the list polls at 30 s.
    expect(screen.queryByTestId('dead-letter-footer')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-not-configured')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-loading')).not.toBeInTheDocument();
    expectFallbackPoll(rendered.queryClient, ['deadLetters']);

    rendered.unmount();
  });

  it('shows the first-100 footer only when X-Total-Count exceeds the returned rows', async () => {
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1, DL2], 150) : { data: [] }),
      },
    });
    await screen.findByTestId('dead-letter-row-dl-1');
    expect(screen.getByTestId('dead-letter-footer')).toHaveTextContent(
      'Showing the first 100 of 150 dead-lettered messages.',
    );
    rendered.unmount();
  });
});

describe('studio__dead_letter_list__unparseable_body_unknown_type', () => {
  it('shows Unknown event type for dl-3 whose body is not a parseable envelope, with the request succeeding', async () => {
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL3], 1) : { data: [] }),
      },
    });

    expect(await screen.findByTestId('dead-letter-row-dl-3')).toBeInTheDocument();
    expect(screen.getByTestId('dead-letter-consumer-dl-3')).toHaveTextContent('walking-skeleton-demo');
    expect(screen.getByTestId('dead-letter-message-id-dl-3')).toHaveTextContent('dl-3');
    expect(screen.getByTestId('dead-letter-receive-count-dl-3')).toHaveTextContent('1');
    expect(screen.getByTestId('dead-letter-event-type-dl-3').textContent).toBe('Unknown event type');

    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-empty')).not.toBeInTheDocument();
    expect(rendered.calls.filter((call) => call.path === '/deadLetter')).toHaveLength(1);

    rendered.unmount();
  });
});

describe('studio__dead_letter_list__empty_state', () => {
  it('shows dead-letter-empty naming the next action and no rows when the queue is empty', async () => {
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([], 0) : { data: [] }),
      },
    });

    const empty = await screen.findByTestId('dead-letter-empty');
    expect(empty).toHaveTextContent('No dead-lettered messages');
    expect(empty).toHaveTextContent("Nothing is waiting in any active consumer's dead-letter queue.");
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-footer')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-not-configured')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-loading')).not.toBeInTheDocument();
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* S4 — detail body as text                                                   */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_detail__body_as_text', () => {
  it('shows detail consumer, message id, receive count, event type and the body as a React text node', async () => {
    const rendered = await renderDeadLetter({
      path: `${PATH}?messageId=dl-1`,
      clients: {
        GET: async (path, _query, pathParams) => {
          if (path === '/deadLetter') return responseWithTotal([DL1, DL2], 2);
          if (path === '/deadLetter/{id}') {
            expect(pathParams).toEqual({ id: 'dl-1' });
            return { data: DL1 };
          }
          return { data: [] };
        },
      },
    });

    const detail = await screen.findByTestId('dead-letter-detail');
    expect(within(detail).getByTestId('dead-letter-detail-consumer')).toHaveTextContent('walking-skeleton-demo');
    expect(within(detail).getByTestId('dead-letter-detail-message-id')).toHaveTextContent('dl-1');
    expect(within(detail).getByTestId('dead-letter-detail-receive-count')).toHaveTextContent('5');
    expect(within(detail).getByTestId('dead-letter-detail-event-type')).toHaveTextContent(
      'galaxy.product-ordering.ProductOrderStateChangeEvent',
    );

    const body = within(detail).getByTestId('dead-letter-detail-body');
    expect(body.tagName).toBe('PRE');
    expect(body.textContent).toBe(JSON.stringify(DL1.body, null, 2));
    expect(within(detail).getByTestId('dead-letter-detail-close')).toBeInTheDocument();

    // One detail read with the id as params.path.id; both queries poll at 30 s.
    const detailGets = rendered.calls.filter((call) => call.path === '/deadLetter/{id}');
    expect(detailGets).toHaveLength(1);
    expect(detailGets[0]?.pathParams).toEqual({ id: 'dl-1' });
    expect(rendered.calls.filter((call) => call.path === '/deadLetter')).toHaveLength(1);
    expectFallbackPoll(rendered.queryClient, ['deadLetters']);
    expectFallbackPoll(rendered.queryClient, ['deadLetter', 'dl-1']);

    // Close clears the messageId search param and hides the detail section.
    await userEvent.click(within(detail).getByTestId('dead-letter-detail-close'));
    await waitFor(() => expect(screen.queryByTestId('dead-letter-detail')).not.toBeInTheDocument());
    expect((rendered.router.state.location.search as Record<string, unknown>).messageId).toBeUndefined();
    expect(screen.getByTestId('dead-letter-row-dl-1')).toBeInTheDocument();

    rendered.unmount();
  });

  it('renders HTML/script markup in the body as plain text with no markup interpreted and no link derived from it', async () => {
    const markupBody = {
      detail: { type: '<script>alert(1)</script>' },
      raw: '<img src=x onerror="alert(1)"><a href="https://evil.test/steal">click</a>',
    };
    const markup = deadLetterFixture({
      id: 'dl-markup',
      consumerId: 'walking-skeleton-demo',
      approximateReceiveCount: 3,
      body: markupBody,
    });

    const rendered = await renderDeadLetter({
      path: `${PATH}?messageId=dl-markup`,
      clients: {
        GET: async (path) => {
          if (path === '/deadLetter') return responseWithTotal([markup], 1);
          if (path === '/deadLetter/{id}') return { data: markup };
          return { data: [] };
        },
      },
    });

    const detail = await screen.findByTestId('dead-letter-detail');
    const body = within(detail).getByTestId('dead-letter-detail-body');
    expect(body.textContent).toBe(JSON.stringify(markupBody, null, 2));
    expect(body.querySelector('img')).toBeNull();
    expect(body.querySelector('script')).toBeNull();
    expect(body.querySelector('a')).toBeNull();
    expect(detail.querySelectorAll('a')).toHaveLength(0);
    expect(rendered.container.querySelector('a[href*="evil.test"]')).toBeNull();

    // The event type value is a text node too — no script element is rendered for it.
    expect(screen.getByTestId('dead-letter-detail-event-type').textContent).toBe('<script>alert(1)</script>');
    expect(screen.getByTestId('dead-letter-event-type-dl-markup').textContent).toBe(
      '<script>alert(1)</script>',
    );
    expect(rendered.container.querySelectorAll('script')).toHaveLength(0);
    expect(rendered.container.querySelectorAll('img')).toHaveLength(0);

    rendered.unmount();
  });

  it('keeps the message id trimmed when the search value carries surrounding whitespace', async () => {
    const rendered = await renderDeadLetter({
      path: `${PATH}?messageId=%20dl-1%20`,
      clients: {
        GET: async (path, _query, pathParams) => {
          if (path === '/deadLetter') return responseWithTotal([DL1], 1);
          if (path === '/deadLetter/{id}') {
            expect(pathParams).toEqual({ id: 'dl-1' });
            return { data: DL1 };
          }
          return { data: [] };
        },
      },
    });

    const detail = await screen.findByTestId('dead-letter-detail');
    expect(within(detail).getByTestId('dead-letter-detail-message-id')).toHaveTextContent('dl-1');
    const detailGets = rendered.calls.filter((call) => call.path === '/deadLetter/{id}');
    expect(detailGets).toHaveLength(1);
    expect(detailGets[0]?.pathParams).toEqual({ id: 'dl-1' });

    rendered.unmount();
  });

  it('opens the detail when the Inspect link is followed', async () => {
    const user = userEvent.setup();
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path, _query, pathParams) => {
          if (path === '/deadLetter') return responseWithTotal([DL1, DL2], 2);
          if (path === '/deadLetter/{id}') {
            expect(pathParams).toEqual({ id: 'dl-1' });
            return { data: DL1 };
          }
          return { data: [] };
        },
      },
    });

    await screen.findByTestId('dead-letter-row-dl-1');
    await user.click(screen.getByTestId('dead-letter-open-dl-1'));

    const detail = await screen.findByTestId('dead-letter-detail');
    expect(within(detail).getByTestId('dead-letter-detail-body').textContent).toBe(
      JSON.stringify(DL1.body, null, 2),
    );
    expect((rendered.router.state.location.search as Record<string, unknown>).messageId).toBe('dl-1');

    rendered.unmount();
  });
});

describe('studio__dead_letter_detail__loading_and_not_found', () => {
  it('shows dead-letter-detail-loading while the detail query is pending', async () => {
    let resolveDetail: ((value: { data?: unknown }) => void) | undefined;
    const pendingDetail = new Promise<{ data?: unknown }>((resolve) => {
      resolveDetail = resolve;
    });
    const rendered = await renderDeadLetter({
      path: `${PATH}?messageId=dl-1`,
      clients: {
        GET: async (path) => {
          if (path === '/deadLetter') return responseWithTotal([DL1], 1);
          if (path === '/deadLetter/{id}') return pendingDetail;
          return { data: [] };
        },
      },
    });

    expect(await screen.findByTestId('dead-letter-row-dl-1')).toBeInTheDocument();
    expect(screen.getByTestId('dead-letter-detail-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-detail-body')).not.toBeInTheDocument();

    await act(async () => {
      resolveDetail?.({ data: DL1 });
    });
    expect(await screen.findByTestId('dead-letter-detail-body')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-detail-loading')).not.toBeInTheDocument();

    rendered.unmount();
  });

  it('S7 — a detail 404 renders dead-letter-not-found naming the id and no body', async () => {
    const rendered = await renderDeadLetter({
      path: `${PATH}?messageId=dl-404`,
      clients: {
        GET: async (path, _query, pathParams) => {
          if (path === '/deadLetter') return responseWithTotal([DL1, DL2], 2);
          if (path === '/deadLetter/{id}') {
            expect(pathParams).toEqual({ id: 'dl-404' });
            return tmfError(404, 'NotFound', 'Dead-lettered message not found', 'corr-404');
          }
          return { data: [] };
        },
      },
    });

    const notFound = await screen.findByTestId('dead-letter-not-found');
    expect(notFound).toHaveTextContent('dl-404');
    expect(notFound).toHaveTextContent('Dead-lettered message dl-404 was not found.');
    expect(screen.queryByTestId('dead-letter-detail-body')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-detail')).not.toBeInTheDocument();
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    expect(screen.queryByTestId('access-refused')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-empty')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* S5/S6 — failure, refusal and loading states                                */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_states__list_503_retry', () => {
  it('shows error-state with corr-9 on a 503 and Retry re-reads the list', async () => {
    let listGets = 0;
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => {
          if (path !== '/deadLetter') return { data: [] };
          listGets += 1;
          return listGets === 1
            ? tmfError(503, 'ServiceUnavailable', 'The event hub is unavailable.', 'corr-9')
            : responseWithTotal([DL1], 1);
        },
      },
    });

    const errorState = await screen.findByTestId('error-state');
    expect(errorState).toHaveAttribute('role', 'alert');
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-9');
    expect(screen.getByTestId('error-retry')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('access-refused')).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId('error-retry'));

    expect(await screen.findByTestId('dead-letter-row-dl-1')).toBeInTheDocument();
    expect(listGets).toBe(2);
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();

    rendered.unmount();
  });

  it('a detail failure renders error-state with its correlation id and Retry refetches only the failed detail query', async () => {
    let listGets = 0;
    let detailGets = 0;
    const rendered = await renderDeadLetter({
      path: `${PATH}?messageId=dl-1`,
      clients: {
        GET: async (path, _query, pathParams) => {
          if (path === '/deadLetter') {
            listGets += 1;
            return responseWithTotal([DL1], 1);
          }
          if (path === '/deadLetter/{id}') {
            detailGets += 1;
            expect(pathParams).toEqual({ id: 'dl-1' });
            return detailGets === 1
              ? tmfError(503, 'ServiceUnavailable', 'The event hub is unavailable.', 'corr-11')
              : { data: DL1 };
          }
          return { data: [] };
        },
      },
    });

    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-11');
    expect(screen.queryByTestId('dead-letter-detail-body')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId('error-retry'));

    expect(await screen.findByTestId('dead-letter-detail-body')).toBeInTheDocument();
    expect(detailGets).toBe(2);
    expect(listGets).toBe(1);
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();

    rendered.unmount();
  });

  it('a network failure renders Could not reach the API. with no correlation id and a Retry', async () => {
    const rendered = await renderDeadLetter({
      clients: {
        GET: async () => {
          throw new TypeError('Failed to fetch');
        },
      },
    });

    const errorState = await screen.findByTestId('error-state');
    expect(errorState).toHaveTextContent('Could not reach the API.');
    expect(screen.queryByTestId('error-correlation-id')).not.toBeInTheDocument();
    expect(screen.getByTestId('error-retry')).toBeInTheDocument();

    rendered.unmount();
  });

  it('shows dead-letter-loading while the list query is pending and the list once it resolves', async () => {
    let resolveList: ((value: { data?: unknown; response?: Response }) => void) | undefined;
    const pendingList = new Promise<{ data?: unknown; response?: Response }>((resolve) => {
      resolveList = resolve;
    });
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? pendingList : { data: [] }),
      },
    });

    const loading = screen.getByTestId('dead-letter-loading');
    expect(loading).toHaveAttribute('role', 'status');
    expect(screen.queryByTestId('dead-letter-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-not-configured')).not.toBeInTheDocument();

    await act(async () => {
      resolveList?.(responseWithTotal([DL1], 1));
    });
    expect(await screen.findByTestId('dead-letter-row-dl-1')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-loading')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

describe('studio__dead_letter_states__403_access_refused', () => {
  it('renders access-refused with Forbidden and corr-3 on a 403 list refusal and no rows', async () => {
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) =>
          path === '/deadLetter'
            ? tmfError(403, 'Forbidden', 'Cedar denied listDeadLetter.', 'corr-3')
            : { data: [] },
      },
    });

    expect(await screen.findByTestId('access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-message')).toHaveTextContent(
      'You do not have permission to view the dead-letter queue.',
    );
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-3');
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();

    rendered.unmount();
  });

  it('a 403 on the detail renders access-refused with reason and correlation id and no body', async () => {
    const rendered = await renderDeadLetter({
      path: `${PATH}?messageId=dl-1`,
      clients: {
        GET: async (path) => {
          if (path === '/deadLetter') return responseWithTotal([DL1], 1);
          if (path === '/deadLetter/{id}') {
            return tmfError(403, 'Forbidden', 'Cedar denied retrieveDeadLetter.', 'corr-3');
          }
          return { data: [] };
        },
      },
    });

    expect(await screen.findByTestId('access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-3');
    expect(screen.queryByTestId('dead-letter-detail-body')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-detail')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* S8/S9 — role gate                                                          */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_gate__non_role_refused_no_reads', () => {
  it('refuses a caller without eventOperator or admin, names the roles and issues zero reads', async () => {
    const rendered = await renderDeadLetter({
      user: { sub: 'u-2', groups: ['orderOperations', 'catalogManager'] },
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1], 1) : { data: [] }),
      },
    });

    expect(screen.getByTestId('access-refused')).toBeInTheDocument();
    const message = screen.getByTestId('access-refused-message');
    expect(message).toHaveTextContent(/eventOperator/);
    expect(message).toHaveTextContent(/admin/);
    expect(screen.queryByTestId('dead-letter-screen')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-not-configured')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);

    rendered.unmount();
  });

  it.each(['catalogManager', 'integrationEngineer', 'customerProjectManager'])(
    'refuses %s with zero reads',
    async (group) => {
      const rendered = await renderDeadLetter({
        user: { sub: 'u-2', groups: [group] },
        clients: {
          GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1], 1) : { data: [] }),
        },
      });
      expect(screen.getByTestId('access-refused')).toBeInTheDocument();
      expect(rendered.calls).toHaveLength(0);
      rendered.unmount();
    },
  );
});

describe('studio__dead_letter_gate__order_operations_refused', () => {
  it('refuses ops-1 holding only orderOperations with access-refused and zero reads', async () => {
    const rendered = await renderDeadLetter({
      user: { sub: 'ops-1', groups: ['orderOperations'] },
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1], 1) : { data: [] }),
      },
    });

    expect(screen.getByTestId('access-refused')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-screen')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);

    rendered.unmount();
  });

  it.each(['eventOperator', 'admin'])('renders the list for %s', async (group) => {
    const rendered = await renderDeadLetter({
      user: { sub: 'ev-1', groups: [group] },
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1], 1) : { data: [] }),
      },
    });
    expect(await screen.findByTestId('dead-letter-row-dl-1')).toBeInTheDocument();
    expect(rendered.calls.length).toBeGreaterThan(0);
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* S10–S15 — confirmed idempotent redrive                                    */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_redrive__confirmed_once_and_refreshed', () => {
  it('submits one redrive POST with an Idempotency-Key and no body, reports the result and refreshes the list', async () => {
    const user = userEvent.setup();
    let listGets = 0;
    let resolveRefresh: ((value: { data?: unknown; response?: Response }) => void) | undefined;
    const pendingRefresh = new Promise<{ data?: unknown; response?: Response }>((resolve) => {
      resolveRefresh = resolve;
    });

    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => {
          if (path !== '/deadLetter') return { data: [] };
          listGets += 1;
          return listGets === 1 ? responseWithTotal([DL1, DL2], 2) : pendingRefresh;
        },
        POST: async () => ({ data: redriveResultFixture() }),
      },
    });

    await screen.findByTestId('dead-letter-row-dl-1');
    await user.click(screen.getByTestId('dead-letter-redrive-dl-1'));

    const dialog = await screen.findByTestId('dead-letter-redrive-dialog-dl-1');
    expect(dialog).toHaveTextContent('Redrive dead-lettered message "dl-1"?');
    expect(dialog).toHaveTextContent(
      "Moves the message back to the consumer's queue. The action is audited with you as the operator.",
    );
    expect(within(dialog).getByTestId('dead-letter-redrive-confirm-dl-1')).toHaveTextContent('Redrive message');
    expect(within(dialog).getByTestId('dead-letter-redrive-dialog-dl-1-cancel')).toHaveTextContent('Cancel');

    await user.click(within(dialog).getByTestId('dead-letter-redrive-confirm-dl-1'));

    const status = await screen.findByTestId('dead-letter-redrive-status');
    expect(status).toHaveAttribute('role', 'status');
    expect(status).toHaveTextContent(
      'Redriven message dl-1 to walking-skeleton-demo (event evt-1) at 2026-12-18T10:05:00Z.',
    );
    expect(screen.queryByTestId('dead-letter-redrive-error')).not.toBeInTheDocument();

    // Exactly one POST carrying the dialog's Idempotency-Key and no body.
    const posts = rendered.calls.filter((call) => call.method === 'POST');
    expect(posts).toHaveLength(1);
    expect(posts[0]?.path).toBe('/deadLetter/{id}/redrive');
    expect(posts[0]?.pathParams).toEqual({ id: 'dl-1' });
    expect(posts[0]?.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(posts[0]?.body).toBeUndefined();

    // No optimistic removal: dl-1 stays listed until the refresh resolves.
    expect(screen.getByTestId('dead-letter-row-dl-1')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByTestId('dead-letter-redrive-dialog-dl-1')).not.toBeInTheDocument());

    await act(async () => {
      resolveRefresh?.(responseWithTotal([DL2], 1));
    });
    await waitFor(() => expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument());
    expect(screen.getByTestId('dead-letter-row-dl-2')).toBeInTheDocument();
    expect(listGets).toBeGreaterThanOrEqual(2);

    rendered.unmount();
  });

  it('reports the result without the event suffix when the response carries no eventId', async () => {
    const user = userEvent.setup();
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1], 1) : { data: [] }),
        POST: async () => ({ data: redriveResultFixture({ eventId: null }) }),
      },
    });

    await screen.findByTestId('dead-letter-row-dl-1');
    await user.click(screen.getByTestId('dead-letter-redrive-dl-1'));
    await user.click(await screen.findByTestId('dead-letter-redrive-confirm-dl-1'));

    const status = await screen.findByTestId('dead-letter-redrive-status');
    expect(status.textContent).toBe(
      'Redriven message dl-1 to walking-skeleton-demo at 2026-12-18T10:05:00Z.',
    );

    rendered.unmount();
  });
});

describe('studio__dead_letter_redrive__dismiss_sends_nothing', () => {
  it('dismissing the confirmation sends no redrive and leaves dl-1 listed', async () => {
    const user = userEvent.setup();
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1, DL2], 2) : { data: [] }),
        POST: async () => ({ data: redriveResultFixture() }),
      },
    });

    await screen.findByTestId('dead-letter-row-dl-1');
    await user.click(screen.getByTestId('dead-letter-redrive-dl-1'));
    await screen.findByTestId('dead-letter-redrive-dialog-dl-1');
    await user.click(screen.getByTestId('dead-letter-redrive-dialog-dl-1-cancel'));

    await waitFor(() => expect(screen.queryByTestId('dead-letter-redrive-dialog-dl-1')).not.toBeInTheDocument());
    expect(rendered.calls.filter((call) => call.method === 'POST')).toHaveLength(0);
    expect(screen.getByTestId('dead-letter-row-dl-1')).toBeInTheDocument();
    expect(rendered.calls.filter((call) => call.path === '/deadLetter')).toHaveLength(1);

    rendered.unmount();
  });
});

describe('studio__dead_letter_redrive__404_not_found_banner_and_refresh', () => {
  it('renders the refusal banner (not the detail not-found state) for a 404 NotFound and refreshes dl-1 out of the list', async () => {
    const user = userEvent.setup();
    let listGets = 0;
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => {
          if (path !== '/deadLetter') return { data: [] };
          listGets += 1;
          return listGets === 1 ? responseWithTotal([DL1, DL2], 2) : responseWithTotal([DL2], 1);
        },
        POST: async () => tmfError(404, 'NotFound', 'Dead-lettered message not found', 'corr-4'),
      },
    });

    await screen.findByTestId('dead-letter-row-dl-1');
    await user.click(screen.getByTestId('dead-letter-redrive-dl-1'));
    await user.click(await screen.findByTestId('dead-letter-redrive-confirm-dl-1'));

    const banner = await screen.findByTestId('dead-letter-redrive-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('dead-letter-redrive-error-reason')).toHaveTextContent('NotFound');
    expect(within(banner).getByTestId('dead-letter-redrive-error-message')).toHaveTextContent(
      'Dead-lettered message not found',
    );
    expect(within(banner).getByTestId('dead-letter-redrive-error-correlation-id')).toHaveTextContent('corr-4');

    // The redrive 404 is a refusal banner, never the detail not-found state.
    expect(screen.queryByTestId('dead-letter-not-found')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-redrive-status')).not.toBeInTheDocument();

    await waitFor(() => expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument());
    expect(screen.getByTestId('dead-letter-row-dl-2')).toBeInTheDocument();
    expect(listGets).toBeGreaterThanOrEqual(2);
    expect(screen.getByTestId('dead-letter-redrive-error')).toBeInTheDocument();

    rendered.unmount();
  });
});

describe('studio__dead_letter_redrive__403_leaves_message_listed', () => {
  it('renders the refusal banner with Forbidden and corr-5 and dl-1 remains listed after refresh', async () => {
    const user = userEvent.setup();
    let listGets = 0;
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => {
          if (path !== '/deadLetter') return { data: [] };
          listGets += 1;
          return responseWithTotal([DL1], 1);
        },
        POST: async () => tmfError(403, 'Forbidden', 'Cedar denied redriveDeadLetter.', 'corr-5'),
      },
    });

    await screen.findByTestId('dead-letter-row-dl-1');
    await user.click(screen.getByTestId('dead-letter-redrive-dl-1'));
    await user.click(await screen.findByTestId('dead-letter-redrive-confirm-dl-1'));

    const banner = await screen.findByTestId('dead-letter-redrive-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('dead-letter-redrive-error-reason')).toHaveTextContent('Forbidden');
    expect(within(banner).getByTestId('dead-letter-redrive-error-message')).toHaveTextContent(
      'Cedar denied redriveDeadLetter.',
    );
    expect(within(banner).getByTestId('dead-letter-redrive-error-correlation-id')).toHaveTextContent('corr-5');
    expect(screen.queryByTestId('dead-letter-redrive-status')).not.toBeInTheDocument();

    await waitFor(() => expect(listGets).toBeGreaterThanOrEqual(2));
    expect(screen.getByTestId('dead-letter-row-dl-1')).toBeInTheDocument();

    // The refusal keeps the dialog open with its own error message.
    const dialog = screen.getByTestId('dead-letter-redrive-dialog-dl-1');
    expect(within(dialog).getByTestId('dead-letter-redrive-dialog-dl-1-error')).toHaveTextContent(
      'Cedar denied redriveDeadLetter.',
    );

    rendered.unmount();
  });
});

describe('studio__dead_letter_redrive__same_key_resubmitted_once', () => {
  it('reuses the same Idempotency-Key when the same confirmation is submitted again', async () => {
    const user = userEvent.setup();
    let posts = 0;
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1], 1) : { data: [] }),
        POST: async () => {
          posts += 1;
          if (posts === 1) {
            return tmfError(503, 'ServiceUnavailable', 'The event hub is unavailable.', 'corr-14');
          }
          return { data: redriveResultFixture() };
        },
      },
    });

    await screen.findByTestId('dead-letter-row-dl-1');
    await user.click(screen.getByTestId('dead-letter-redrive-dl-1'));
    const dialog = await screen.findByTestId('dead-letter-redrive-dialog-dl-1');

    // First attempt is refused: the dialog stays open showing its error.
    await user.click(within(dialog).getByTestId('dead-letter-redrive-confirm-dl-1'));
    await waitFor(() =>
      expect(within(dialog).getByTestId('dead-letter-redrive-dialog-dl-1-error')).toHaveTextContent(
        'The event hub is unavailable.',
      ),
    );
    expect(screen.getByTestId('dead-letter-redrive-error')).toBeInTheDocument();

    // Resubmit the same confirmation: the same key is carried, no body either time.
    await user.click(within(dialog).getByTestId('dead-letter-redrive-confirm-dl-1'));
    await screen.findByTestId('dead-letter-redrive-status');

    const postCalls = rendered.calls.filter((call) => call.method === 'POST');
    expect(postCalls).toHaveLength(2);
    expect(posts).toBe(2);
    const keys = postCalls.map((call) => call.headers?.['Idempotency-Key']);
    expect(keys[0]).toMatch(UUID_RE);
    expect(keys[1]).toBe(keys[0]);
    expect(
      postCalls.every(
        (call) =>
          call.path === '/deadLetter/{id}/redrive' &&
          call.pathParams?.id === 'dl-1' &&
          call.body === undefined,
      ),
    ).toBe(true);
    expect(screen.queryByTestId('dead-letter-redrive-error')).not.toBeInTheDocument();

    rendered.unmount();
  });
});

describe('studio__dead_letter_redrive__network_failure_no_correlation', () => {
  it('renders Could not reach the API. with no correlation id, refreshes the list and keeps the dialog error', async () => {
    const user = userEvent.setup();
    let listGets = 0;
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => {
          if (path !== '/deadLetter') return { data: [] };
          listGets += 1;
          return listGets === 1 ? responseWithTotal([DL1], 1) : responseWithTotal([], 0);
        },
        POST: async () => {
          throw new TypeError('Failed to fetch');
        },
      },
    });

    await screen.findByTestId('dead-letter-row-dl-1');
    await user.click(screen.getByTestId('dead-letter-redrive-dl-1'));
    await user.click(await screen.findByTestId('dead-letter-redrive-confirm-dl-1'));

    const banner = await screen.findByTestId('dead-letter-redrive-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('dead-letter-redrive-error-message')).toHaveTextContent(
      'Could not reach the API.',
    );
    expect(within(banner).queryByTestId('dead-letter-redrive-error-correlation-id')).not.toBeInTheDocument();
    expect(within(banner).queryByTestId('dead-letter-redrive-error-reason')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-redrive-status')).not.toBeInTheDocument();

    // The list is refreshed after the failure and the banner stays alongside the empty state.
    await waitFor(() => expect(listGets).toBeGreaterThanOrEqual(2));
    expect(await screen.findByTestId('dead-letter-empty')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();
    expect(screen.getByTestId('dead-letter-redrive-error')).toBeInTheDocument();

    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* S16/S17 — not-configured notice                                            */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_notice__unconfigured_no_reads', () => {
  it('shows only the not-configured notice with zero requests and no empty list', async () => {
    const clients = unconfiguredClients({
      GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1], 1) : { data: [] }),
    });
    const rendered = await renderDeadLetter({ clients });

    const notice = await screen.findByTestId('dead-letter-not-configured');
    expect(notice).toHaveAttribute('role', 'status');
    expect(notice.textContent).toBe(
      'The dead-letter view is not configured — set VITE_EVENT_HUB_API_BASE_URL for this app.',
    );
    expect(screen.queryByTestId('dead-letter-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-loading')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-detail')).not.toBeInTheDocument();
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);

    rendered.unmount();
  });

  it('keeps the notice and zero requests even when a messageId is in the search', async () => {
    const clients = unconfiguredClients({
      GET: async () => responseWithTotal([DL1], 1),
    });
    const rendered = await renderDeadLetter({ path: `${PATH}?messageId=dl-1`, clients });

    expect(await screen.findByTestId('dead-letter-not-configured')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-detail')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-detail-body')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);

    rendered.unmount();
  });

  it('a caller without the role sees access-refused before the notice and issues zero reads', async () => {
    const clients = unconfiguredClients({
      GET: async () => responseWithTotal([DL1], 1),
    });
    const rendered = await renderDeadLetter({
      user: { sub: 'u-2', groups: ['catalogManager'] },
      clients,
    });

    expect(screen.getByTestId('access-refused')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-not-configured')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);

    rendered.unmount();
  });
});

describe('studio__dead_letter_notice__configured_replaces_notice', () => {
  it('shows the list and no notice when the event-hub client is present', async () => {
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1], 1) : { data: [] }),
      },
    });

    expect(await screen.findByTestId('dead-letter-row-dl-1')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-not-configured')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('shows the empty state and no notice when the configured queue is empty', async () => {
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([], 0) : { data: [] }),
      },
    });

    expect(await screen.findByTestId('dead-letter-empty')).toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-not-configured')).not.toBeInTheDocument();
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* ADV-2 m-5308 — hostile messageId stays a params.path.id value              */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_detail__hostile_message_id', () => {
  const cases: [string, string][] = [
    ['..%2Fx', '../x'],
    ['a%2Fb', 'a/b'],
    ['%252F', '%2F'],
    ['a%3Fb', 'a?b'],
    ['a%23b', 'a#b'],
  ];

  it.each(cases)(
    'passes ?messageId=%s only as params.path.id, calls no other operation and renders not-found without data',
    async (queryValue, decoded) => {
      const rendered = await renderDeadLetter({
        path: `${PATH}?messageId=${queryValue}`,
        clients: {
          GET: async (path, _query, pathParams) => {
            if (path === '/deadLetter') return responseWithTotal([DL1], 1);
            if (path === '/deadLetter/{id}') {
              expect(pathParams).toEqual({ id: decoded });
              return tmfError(404, 'NotFound', 'Dead-lettered message not found', 'corr-404');
            }
            return { data: [] };
          },
        },
      });

      const notFound = await screen.findByTestId('dead-letter-not-found');
      expect(notFound).toHaveTextContent(decoded);
      expect(screen.queryByTestId('dead-letter-detail-body')).not.toBeInTheDocument();
      expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();

      // The value only travels as the generated client's params.path.id: the
      // recorded paths are the unchanged operation patterns, nothing else runs.
      const listGets = rendered.calls.filter((call) => call.path === '/deadLetter');
      const detailGets = rendered.calls.filter((call) => call.path === '/deadLetter/{id}');
      expect(listGets).toHaveLength(1);
      expect(detailGets).toHaveLength(1);
      expect(detailGets[0]?.pathParams).toEqual({ id: decoded });
      expect(
        rendered.calls.every(
          (call) =>
            call.method === 'GET' &&
            (call.path === '/deadLetter' || call.path === '/deadLetter/{id}'),
        ),
      ).toBe(true);

      rendered.unmount();
    },
  );
});

/* -------------------------------------------------------------------------- */
/* Accessibility (axe, WCAG 2.2 AA)                                           */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_screen__accessibility', () => {
  it('is axe-clean with the loaded list', async () => {
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1, DL2], 2) : { data: [] }),
      },
    });
    await screen.findByTestId('dead-letter-row-dl-1');
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with a message detail open', async () => {
    const rendered = await renderDeadLetter({
      path: `${PATH}?messageId=dl-1`,
      clients: {
        GET: async (path) => {
          if (path === '/deadLetter') return responseWithTotal([DL1, DL2], 2);
          if (path === '/deadLetter/{id}') return { data: DL1 };
          return { data: [] };
        },
      },
    });
    await screen.findByTestId('dead-letter-detail-body');
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the refusal state', async () => {
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) =>
          path === '/deadLetter'
            ? tmfError(403, 'Forbidden', 'Cedar denied listDeadLetter.', 'corr-3')
            : { data: [] },
      },
    });
    await screen.findByTestId('access-refused');
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the error state', async () => {
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) =>
          path === '/deadLetter'
            ? tmfError(503, 'ServiceUnavailable', 'The event hub is unavailable.', 'corr-9')
            : { data: [] },
      },
    });
    await screen.findByTestId('error-state');
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the not-configured notice', async () => {
    const clients = unconfiguredClients({
      GET: async () => responseWithTotal([DL1], 1),
    });
    const rendered = await renderDeadLetter({ clients });
    await screen.findByTestId('dead-letter-not-configured');
    await expectNoViolations(rendered.container);
    rendered.unmount();
  });

  it('is axe-clean with the redrive dialog open', async () => {
    const user = userEvent.setup();
    const rendered = await renderDeadLetter({
      clients: {
        GET: async (path) => (path === '/deadLetter' ? responseWithTotal([DL1, DL2], 2) : { data: [] }),
      },
    });
    await screen.findByTestId('dead-letter-row-dl-1');
    await user.click(screen.getByTestId('dead-letter-redrive-dl-1'));
    await screen.findByTestId('dead-letter-redrive-dialog-dl-1');
    await expectNoViolations(document.body);
    rendered.unmount();
  });
});
