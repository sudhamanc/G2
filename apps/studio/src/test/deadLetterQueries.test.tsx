/**
 * Task 1.2 — dead-letter helpers and TanStack Query hooks over the generated
 * event-hub client (design › UI › Event-type parsing and body rendering /
 * Queries; threat-model T3, T4, T5, D1, V-2, V-3).
 *
 * Verifies:
 * - `deadLetterEventType` reads `body.detail.type` only when `body` and
 *   `body.detail` are non-null objects and the type is a non-empty string,
 *   with no fallback to `detail-type` or the row id and nothing fabricated;
 * - `UNKNOWN_EVENT_TYPE` is the explicit placeholder; `deadLetterBodyText`
 *   serializes with 2-space indent and falls back to `String(body)`;
 * - `useDeadLetterList` reads `GET /deadLetter` with `{ limit: 100 }`, key
 *   `['deadLetters']`, surfaces `X-Total-Count` (null when absent/malformed),
 *   rethrows the `ApiError` unchanged and polls at `FALLBACK_POLL_MS` (30 s,
 *   never faster), one read per load and one per retry;
 * - `useDeadLetterDetail` reads `GET /deadLetter/{id}` with the id as
 *   `params.path.id` (hostile ids are never interpolated into a path), key
 *   `['deadLetter', messageId]`, maps a 404 to `data: null` and rethrows every
 *   other failure unchanged;
 * - `useRedriveDeadLetter` posts to `/deadLetter/{id}/redrive` with the
 *   `Idempotency-Key` header and no body, key `['redriveDeadLetter']`, and
 *   invalidates `['deadLetters']` and `['deadLetter', messageId]` on every
 *   settle (success, 403, 404, 5xx, network);
 * - every hook is disabled when the `eventHub` client is null (zero requests).
 */
import type { ReactElement } from 'react';
import type { QueryClient, UseQueryResult } from '@tanstack/react-query';
import { waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { FALLBACK_POLL_MS } from '@galaxy/ui-kit';
import { ApiError } from '@/lib/api/errors';
import type { EventHubClient, GalaxyStudioClients } from '@/lib/api/clients';
import {
  deadLetterFixture,
  fakeStudioClients,
  redriveResultFixture,
  tmfError,
  type FakeCall,
  type FakeClientOptions,
  type FakeClients,
} from './helpers';
import { renderStudioProviders } from './studioRender';
import { deadLetterBodyText, deadLetterEventType, UNKNOWN_EVENT_TYPE } from '@/features/order-operations/deadLetterFormat';
import {
  useDeadLetterDetail,
  useDeadLetterList,
  useRedriveDeadLetter,
  type DeadLetterListResult,
  type DeadLetterMessageProjection,
} from '@/features/order-operations/deadLetterQueries';

const DL1 = deadLetterFixture({ id: 'dl-1' });
const DL2 = deadLetterFixture({ id: 'dl-2' });
const DL3 = deadLetterFixture({ id: 'dl-3' });

/* -------------------------------------------------------------------------- */
/* Fixtures and helpers                                                       */
/* -------------------------------------------------------------------------- */

/** A generated-client GET response shape with a raw `X-Total-Count` header. */
function responseWithTotal<T>(data: T[], total: number | null): { data: T[]; response: Response } {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  if (total !== null) headers.set('X-Total-Count', String(total));
  return { data, response: new Response(null, { status: 200, headers }) };
}

/** A generated-client GET response shape with a raw `X-Total-Count` header of an arbitrary value. */
function responseWithRawTotal<T>(data: T[], rawTotal: string): { data: T[]; response: Response } {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  headers.set('X-Total-Count', rawTotal);
  return { data, response: new Response(null, { status: 200, headers }) };
}

function asApiError(error: unknown): ApiError {
  expect(error).toBeInstanceOf(ApiError);
  if (!(error instanceof ApiError)) throw new Error('expected an ApiError');
  return error;
}

/* -------------------------------------------------------------------------- */
/* deadLetterFormat                                                           */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_format__event_type', () => {
  it('reads body.detail.type from a parseable CloudEvents envelope', () => {
    expect(deadLetterEventType(DL1.body)).toBe('galaxy.product-ordering.ProductOrderStateChangeEvent');
    expect(deadLetterEventType(DL2.body)).toBe('galaxy.orchestration.PlanItemFalloutEvent');
    expect(deadLetterEventType({ detail: { type: 'galaxy.x.YEvent' } })).toBe('galaxy.x.YEvent');
  });

  it('returns null when the body is not a parseable envelope and never falls back to detail-type or the row id', () => {
    // dl-3: {"raw": "not-json"} — no detail object, nothing fabricated.
    expect(deadLetterEventType(DL3.body)).toBeNull();
    // A top-level `detail-type` alone is NOT the pinned path.
    expect(deadLetterEventType({ 'detail-type': 'galaxy.orchestration.PlanItemFalloutEvent' })).toBeNull();
    // id and type at the top level are not the pinned path either.
    expect(deadLetterEventType({ id: 'dl-1', type: 'galaxy.x.YEvent' })).toBeNull();
  });

  it('returns null for missing, null or non-object bodies and detail objects', () => {
    expect(deadLetterEventType(null)).toBeNull();
    expect(deadLetterEventType(undefined)).toBeNull();
    expect(deadLetterEventType('string body')).toBeNull();
    expect(deadLetterEventType(42)).toBeNull();
    expect(deadLetterEventType(true)).toBeNull();
    expect(deadLetterEventType({ detail: null })).toBeNull();
    expect(deadLetterEventType({ detail: 'not-an-object' })).toBeNull();
    expect(deadLetterEventType({ detail: [] })).toBeNull();
    expect(deadLetterEventType({ detail: {} })).toBeNull();
    expect(deadLetterEventType({ detail: { type: '' } })).toBeNull();
    expect(deadLetterEventType({ detail: { type: 42 } })).toBeNull();
    expect(deadLetterEventType({ detail: { type: null } })).toBeNull();
    expect(deadLetterEventType({ detail: { type: ['galaxy.x.YEvent'] } })).toBeNull();
  });

  it('exposes the explicit unknown placeholder', () => {
    expect(UNKNOWN_EVENT_TYPE).toBe('Unknown event type');
    expect(UNKNOWN_EVENT_TYPE.length).toBeGreaterThan(0);
  });
});

describe('studio__dead_letter_format__body_text', () => {
  it('serializes the body with a stable 2-space indent and preserves the parsed key order', () => {
    expect(deadLetterBodyText(DL3.body)).toBe('{\n  "raw": "not-json"\n}');
    expect(deadLetterBodyText({ detail: { type: 'galaxy.x.YEvent' } })).toBe(
      '{\n  "detail": {\n    "type": "galaxy.x.YEvent"\n  }\n}',
    );
    // Key order preserved: b before a.
    expect(deadLetterBodyText({ b: 1, a: 2 })).toBe('{\n  "b": 1,\n  "a": 2\n}');
  });

  it('serializes null and undefined as null', () => {
    expect(deadLetterBodyText(null)).toBe('null');
    expect(deadLetterBodyText(undefined)).toBe('null');
  });

  it('keeps markup in the body verbatim as text (no transformation)', () => {
    const hostile = { detail: { type: '<img src=x onerror=alert(1)>', note: '<script>alert(1)</script>' } };
    const text = deadLetterBodyText(hostile);
    expect(typeof text).toBe('string');
    expect(text).toBe(JSON.stringify(hostile, null, 2));
    expect(text).toContain('<img src=x onerror=alert(1)>');
    expect(text).toContain('<script>alert(1)</script>');
  });

  it('falls back to String(body) when JSON.stringify throws', () => {
    const circular: Record<string, unknown> = {};
    circular.self = circular;
    expect(deadLetterBodyText(circular)).toBe(String(circular));
    expect(deadLetterBodyText(1n)).toBe('1');
  });
});

/* -------------------------------------------------------------------------- */
/* Query probes and helpers                                                   */
/* -------------------------------------------------------------------------- */

/** Fake Studio clients with the event-hub client replaced (null = unconfigured). */
function fakeClientsWithEventHub(eventHub: EventHubClient | null, opts: FakeClientOptions = {}): FakeClients {
  const fake = fakeStudioClients(opts);
  const clients: GalaxyStudioClients = { ...fake.clients, eventHub };
  return { clients, calls: fake.calls };
}

function ListProbe({
  enabled,
  capture,
}: {
  enabled: boolean;
  capture: (result: DeadLetterListResult) => void;
}) {
  capture(useDeadLetterList(enabled));
  return null;
}

function DetailProbe({
  messageId,
  enabled,
  capture,
}: {
  messageId: string;
  enabled: boolean;
  capture: (result: UseQueryResult<DeadLetterMessageProjection | null>) => void;
}) {
  capture(useDeadLetterDetail(messageId, enabled));
  return null;
}

function RedriveProbe({ capture }: { capture: (result: ReturnType<typeof useRedriveDeadLetter>) => void }) {
  capture(useRedriveDeadLetter());
  return null;
}

interface CapturedHandle<T> {
  latest: () => T | undefined;
  calls: FakeCall[];
  queryClient: QueryClient;
}

function renderCaptured<T>(
  element: (capture: (value: T) => void) => ReactElement,
  clients: FakeClientOptions | FakeClients = {},
): CapturedHandle<T> {
  let latest: T | undefined;
  const rendered = renderStudioProviders(element((value) => {
    latest = value;
  }), { endpoint: null, clients });
  return { latest: () => latest, calls: rendered.calls, queryClient: rendered.queryClient };
}

function expectFallbackPoll(queryClient: QueryClient, queryKey: readonly unknown[]): void {
  const query = queryClient.getQueryCache().find({ queryKey, exact: true });
  expect(query).toBeDefined();
  const poll = query?.observers[0]?.options.refetchInterval;
  expect(poll).toBe(FALLBACK_POLL_MS);
  expect(poll).toBe(30_000);
  expect(poll).toBeGreaterThanOrEqual(30_000);
}

function expectKeys(actual: readonly unknown[], expected: readonly unknown[]): void {
  const normalize = (keys: readonly unknown[]) => keys.map((key) => JSON.stringify(key)).sort();
  expect(normalize([...actual])).toEqual(normalize([...expected]));
}

function invalidatedQueryKeys(calls: readonly unknown[][]): unknown[] {
  return calls.map((call) => (call[0] as { queryKey?: unknown } | undefined)?.queryKey);
}

type RedriveMutation = ReturnType<typeof useRedriveDeadLetter>;

/* -------------------------------------------------------------------------- */
/* Fallback poll bound                                                        */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_queries__fallback_poll', () => {
  it('uses the 30 s fallback poll constant and never polls faster', () => {
    expect(FALLBACK_POLL_MS).toBe(30_000);
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });
});

/* -------------------------------------------------------------------------- */
/* useDeadLetterList                                                          */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_queries__list', () => {
  it('lists GET /deadLetter with limit 100, preserves order, surfaces X-Total-Count and polls at 30 s', async () => {
    const handle = renderCaptured<DeadLetterListResult>(
      (capture) => <ListProbe enabled capture={capture} />,
      { GET: async () => responseWithTotal([DL1, DL2], 150) },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    const result = handle.latest();

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe('/deadLetter');
    expect(handle.calls[0]?.query).toEqual({ limit: 100 });
    expect(handle.calls[0]?.pathParams).toBeUndefined();

    expect(result?.data?.map((message) => message.id)).toEqual(['dl-1', 'dl-2']);
    expect(result?.data?.map((message) => message.messageId)).toEqual(['dl-1', 'dl-2']);
    expect(result?.totalCount).toBe(150);

    const query = handle.queryClient.getQueryCache().find({ queryKey: ['deadLetters'], exact: true });
    expect(query?.queryKey).toEqual(['deadLetters']);
    expectFallbackPoll(handle.queryClient, ['deadLetters']);
  });

  it('reports totalCount null when X-Total-Count is absent or malformed', async () => {
    const absent = renderCaptured<DeadLetterListResult>(
      (capture) => <ListProbe enabled capture={capture} />,
      { GET: async () => ({ data: [DL1] }) },
    );
    await waitFor(() => expect(absent.latest()?.isSuccess).toBe(true));
    expect(absent.latest()?.data).toEqual([DL1]);
    expect(absent.latest()?.totalCount).toBeNull();

    const malformed = renderCaptured<DeadLetterListResult>(
      (capture) => <ListProbe enabled capture={capture} />,
      { GET: async () => responseWithRawTotal([DL1], 'not-a-number') },
    );
    await waitFor(() => expect(malformed.latest()?.isSuccess).toBe(true));
    expect(malformed.latest()?.totalCount).toBeNull();

    const negative = renderCaptured<DeadLetterListResult>(
      (capture) => <ListProbe enabled capture={capture} />,
      { GET: async () => responseWithRawTotal([DL1], '-3') },
    );
    await waitFor(() => expect(negative.latest()?.isSuccess).toBe(true));
    expect(negative.latest()?.totalCount).toBeNull();
  });

  it('rethrows a 403 ApiError unchanged with its status, reason, message and correlation id', async () => {
    const handle = renderCaptured<DeadLetterListResult>(
      (capture) => <ListProbe enabled capture={capture} />,
      {
        GET: async () =>
          tmfError(
            403,
            'Forbidden',
            'You do not have permission to view the dead-letter queue.',
            'corr-3',
          ),
      },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = asApiError(handle.latest()?.error);
    expect(error.status).toBe(403);
    expect(error.reason).toBe('Forbidden');
    expect(error.parsed.message).toBe('You do not have permission to view the dead-letter queue.');
    expect(error.parsed.correlationId).toBe('corr-3');
    expect(error.isAccessRefused).toBe(true);
    expect(handle.latest()?.data).toBeUndefined();
  });

  it('rethrows a 503 ApiError unchanged with corr-9 and retry re-reads the list once more', async () => {
    let attempts = 0;
    const handle = renderCaptured<DeadLetterListResult>(
      (capture) => <ListProbe enabled capture={capture} />,
      {
        GET: async () => {
          attempts += 1;
          if (attempts === 1) {
            return tmfError(503, 'ServiceUnavailable', 'Dead-letter listing failed', 'corr-9');
          }
          return responseWithTotal([DL1], 1);
        },
      },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = asApiError(handle.latest()?.error);
    expect(error.status).toBe(503);
    expect(error.reason).toBe('ServiceUnavailable');
    expect(error.parsed.correlationId).toBe('corr-9');
    expect(handle.calls).toHaveLength(1);

    await handle.latest()?.refetch();
    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    expect(handle.calls).toHaveLength(2);
    expect(handle.calls.every((call) => call.path === '/deadLetter')).toBe(true);
    expect(handle.latest()?.data?.map((message) => message.id)).toEqual(['dl-1']);
  });

  it('rethrows a network failure unchanged (not an ApiError)', async () => {
    const networkFailure = new TypeError('Failed to fetch');
    const handle = renderCaptured<DeadLetterListResult>(
      (capture) => <ListProbe enabled capture={capture} />,
      {
        GET: async () => {
          throw networkFailure;
        },
      },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = handle.latest()?.error;
    expect(error).toBeInstanceOf(TypeError);
    expect(error).not.toBeInstanceOf(ApiError);
    expect(error?.message).toBe('Failed to fetch');
    expect(handle.latest()?.data).toBeUndefined();
  });

  it('is disabled when enabled is false and issues no request', async () => {
    const handle = renderCaptured<DeadLetterListResult>(
      (capture) => <ListProbe enabled={false} capture={capture} />,
      { GET: async () => responseWithTotal([DL1], 1) },
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.isPending).toBe(true);
  });

  it('issues zero requests when the eventHub client is null (unconfigured)', async () => {
    const handle = renderCaptured<DeadLetterListResult>(
      (capture) => <ListProbe enabled capture={capture} />,
      fakeClientsWithEventHub(null, { GET: async () => responseWithTotal([DL1], 1) }),
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.isPending).toBe(true);
    expect(handle.latest()?.data).toBeUndefined();
  });
});

/* -------------------------------------------------------------------------- */
/* useDeadLetterDetail                                                        */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_queries__detail', () => {
  it('reads GET /deadLetter/{id} with the id as params.path.id, key [deadLetter, id] and the 30 s poll', async () => {
    const handle = renderCaptured<UseQueryResult<DeadLetterMessageProjection | null>>(
      (capture) => <DetailProbe messageId="dl-1" enabled capture={capture} />,
      { GET: async () => ({ data: DL1 }) },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));

    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.method).toBe('GET');
    expect(handle.calls[0]?.path).toBe('/deadLetter/{id}');
    expect(handle.calls[0]?.pathParams).toEqual({ id: 'dl-1' });
    expect(handle.calls[0]?.query).toBeUndefined();
    expect(handle.latest()?.data).toEqual(DL1);

    const query = handle.queryClient.getQueryCache().find({ queryKey: ['deadLetter', 'dl-1'], exact: true });
    expect(query?.queryKey).toEqual(['deadLetter', 'dl-1']);
    expectFallbackPoll(handle.queryClient, ['deadLetter', 'dl-1']);
  });

  it('maps a 404 NotFound to data null, not an error', async () => {
    const handle = renderCaptured<UseQueryResult<DeadLetterMessageProjection | null>>(
      (capture) => <DetailProbe messageId="dl-404" enabled capture={capture} />,
      { GET: async () => tmfError(404, 'NotFound', 'Dead-lettered message not found', 'corr-4') },
    );

    await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
    expect(handle.latest()?.data).toBeNull();
    expect(handle.latest()?.error).toBeNull();
    expect(handle.latest()?.isError).toBe(false);
    expect(handle.calls).toHaveLength(1);
    expect(handle.calls[0]?.pathParams).toEqual({ id: 'dl-404' });
  });

  it('rethrows a 403 ApiError unchanged with its correlation id', async () => {
    const handle = renderCaptured<UseQueryResult<DeadLetterMessageProjection | null>>(
      (capture) => <DetailProbe messageId="dl-1" enabled capture={capture} />,
      { GET: async () => tmfError(403, 'Forbidden', 'Denied', 'corr-3') },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = asApiError(handle.latest()?.error);
    expect(error.status).toBe(403);
    expect(error.reason).toBe('Forbidden');
    expect(error.parsed.correlationId).toBe('corr-3');
    expect(error.isAccessRefused).toBe(true);
    expect(handle.latest()?.data).toBeUndefined();
  });

  it('rethrows a 503 ApiError unchanged with its correlation id', async () => {
    const handle = renderCaptured<UseQueryResult<DeadLetterMessageProjection | null>>(
      (capture) => <DetailProbe messageId="dl-1" enabled capture={capture} />,
      { GET: async () => tmfError(503, 'ServiceUnavailable', 'Dead-letter detail failed', 'corr-9') },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = asApiError(handle.latest()?.error);
    expect(error.status).toBe(503);
    expect(error.reason).toBe('ServiceUnavailable');
    expect(error.parsed.correlationId).toBe('corr-9');
  });

  it('rethrows a network failure unchanged (not an ApiError)', async () => {
    const networkFailure = new TypeError('Failed to fetch');
    const handle = renderCaptured<UseQueryResult<DeadLetterMessageProjection | null>>(
      (capture) => <DetailProbe messageId="dl-1" enabled capture={capture} />,
      {
        GET: async () => {
          throw networkFailure;
        },
      },
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = handle.latest()?.error;
    expect(error).toBeInstanceOf(TypeError);
    expect(error).not.toBeInstanceOf(ApiError);
    expect(error?.message).toBe('Failed to fetch');
  });

  it('is disabled when enabled is false and issues no request', async () => {
    const handle = renderCaptured<UseQueryResult<DeadLetterMessageProjection | null>>(
      (capture) => <DetailProbe messageId="dl-1" enabled={false} capture={capture} />,
      { GET: async () => ({ data: DL1 }) },
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.isPending).toBe(true);
  });

  it('is disabled without a messageId and issues no request', async () => {
    const handle = renderCaptured<UseQueryResult<DeadLetterMessageProjection | null>>(
      (capture) => <DetailProbe messageId="" enabled capture={capture} />,
      { GET: async () => ({ data: DL1 }) },
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.isPending).toBe(true);
  });

  it('issues zero requests when the eventHub client is null (unconfigured)', async () => {
    const handle = renderCaptured<UseQueryResult<DeadLetterMessageProjection | null>>(
      (capture) => <DetailProbe messageId="dl-1" enabled capture={capture} />,
      fakeClientsWithEventHub(null, { GET: async () => ({ data: DL1 }) }),
    );

    await waitFor(() => expect(handle.latest()?.fetchStatus).toBe('idle'));
    expect(handle.calls).toHaveLength(0);
    expect(handle.latest()?.isPending).toBe(true);
    expect(handle.latest()?.data).toBeUndefined();
  });

  it.each(['../x', 'a/b', '%2F', 'a?b', 'a#b'])(
    'passes a hostile messageId %s only as params.path.id (no interpolation, no other operation)',
    async (hostileId) => {
      const handle = renderCaptured<UseQueryResult<DeadLetterMessageProjection | null>>(
        (capture) => <DetailProbe messageId={hostileId} enabled capture={capture} />,
        { GET: async () => tmfError(404, 'NotFound', 'Dead-lettered message not found', 'corr-4') },
      );

      await waitFor(() => expect(handle.latest()?.isSuccess).toBe(true));
      expect(handle.calls).toHaveLength(1);
      expect(handle.calls[0]?.method).toBe('GET');
      // The generated client's operation path is fixed; the id travels as a path param.
      expect(handle.calls[0]?.path).toBe('/deadLetter/{id}');
      expect(handle.calls[0]?.pathParams).toEqual({ id: hostileId });
      expect(handle.calls[0]?.path).not.toContain(hostileId);
      expect(handle.latest()?.data).toBeNull();
    },
  );
});

/* -------------------------------------------------------------------------- */
/* useRedriveDeadLetter                                                       */
/* -------------------------------------------------------------------------- */

describe('studio__dead_letter_queries__redrive', () => {
  it('posts to /deadLetter/{id}/redrive with the Idempotency-Key header and no body', async () => {
    const handle = renderCaptured<RedriveMutation>(
      (capture) => <RedriveProbe capture={capture} />,
      { POST: async () => ({ data: redriveResultFixture() }) },
    );

    const result = await handle.latest()?.mutateAsync({ messageId: 'dl-1', key: 'key-1' });
    expect(result).toEqual(redriveResultFixture());
    expect(handle.queryClient.getMutationCache().find({ mutationKey: ['redriveDeadLetter'] })).toBeDefined();

    expect(handle.calls).toHaveLength(1);
    const post = handle.calls[0];
    expect(post?.method).toBe('POST');
    expect(post?.path).toBe('/deadLetter/{id}/redrive');
    expect(post?.pathParams).toEqual({ id: 'dl-1' });
    expect(post?.body).toBeUndefined();
    expect(post?.headers).toEqual({ 'Idempotency-Key': 'key-1' });
  });

  it('invalidates [deadLetters] and [deadLetter, messageId] on settle after success', async () => {
    const handle = renderCaptured<RedriveMutation>(
      (capture) => <RedriveProbe capture={capture} />,
      { POST: async () => ({ data: redriveResultFixture() }) },
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');

    await handle.latest()?.mutateAsync({ messageId: 'dl-1', key: 'key-1' });

    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(2));
    const keys = invalidatedQueryKeys(invalidateSpy.mock.calls);
    expectKeys(keys, [['deadLetters'], ['deadLetter', 'dl-1']]);
    const listCall = invalidateSpy.mock.calls.find(
      (call) =>
        JSON.stringify((call[0] as { queryKey?: unknown } | undefined)?.queryKey) ===
        JSON.stringify(['deadLetters']),
    );
    // Prefix invalidation (no exact: true) so the cached list entry refreshes.
    expect(listCall?.[0]).toEqual({ queryKey: ['deadLetters'] });
  });

  it.each([
    { status: 403, reason: 'Forbidden', correlationId: 'corr-5' },
    { status: 404, reason: 'NotFound', correlationId: 'corr-4' },
    { status: 503, reason: 'ServiceUnavailable', correlationId: 'corr-9' },
  ])(
    'rethrows a $status $reason ApiError unchanged and still invalidates both keys on settle',
    async ({ status, reason, correlationId }) => {
      const handle = renderCaptured<RedriveMutation>(
        (capture) => <RedriveProbe capture={capture} />,
        { POST: async () => tmfError(status, reason, `${reason} from event hub`, correlationId) },
      );
      const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');

      let caught: unknown;
      try {
        await handle.latest()?.mutateAsync({ messageId: 'dl-1', key: 'key-1' });
      } catch (error) {
        caught = error;
      }

      const apiError = asApiError(caught);
      expect(apiError.status).toBe(status);
      expect(apiError.reason).toBe(reason);
      expect(apiError.parsed.correlationId).toBe(correlationId);

      const post = handle.calls.find((call) => call.method === 'POST');
      expect(post?.path).toBe('/deadLetter/{id}/redrive');
      expect(post?.pathParams).toEqual({ id: 'dl-1' });
      expect(post?.body).toBeUndefined();
      expect(post?.headers).toEqual({ 'Idempotency-Key': 'key-1' });

      await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(2));
      expectKeys(invalidatedQueryKeys(invalidateSpy.mock.calls), [
        ['deadLetters'],
        ['deadLetter', 'dl-1'],
      ]);
    },
  );

  it('rethrows a network failure unchanged and still invalidates both keys on settle', async () => {
    const networkFailure = new TypeError('Failed to fetch');
    const handle = renderCaptured<RedriveMutation>(
      (capture) => <RedriveProbe capture={capture} />,
      {
        POST: async () => {
          throw networkFailure;
        },
      },
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');

    let caught: unknown;
    try {
      await handle.latest()?.mutateAsync({ messageId: 'dl-1', key: 'key-1' });
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(TypeError);
    expect(caught).not.toBeInstanceOf(ApiError);

    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(2));
    expectKeys(invalidatedQueryKeys(invalidateSpy.mock.calls), [
      ['deadLetters'],
      ['deadLetter', 'dl-1'],
    ]);
  });

  it('fails without calling any client when the eventHub client is null', async () => {
    const handle = renderCaptured<RedriveMutation>(
      (capture) => <RedriveProbe capture={capture} />,
      fakeClientsWithEventHub(null, { POST: async () => ({ data: redriveResultFixture() }) }),
    );

    let caught: unknown;
    try {
      await handle.latest()?.mutateAsync({ messageId: 'dl-1', key: 'key-1' });
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(Error);
    expect(caught).not.toBeInstanceOf(ApiError);
    expect(handle.calls).toHaveLength(0);
    expect(handle.queryClient.getMutationCache().find({ mutationKey: ['redriveDeadLetter'] })).toBeDefined();
  });
});
