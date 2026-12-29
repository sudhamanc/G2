/**
 * Task 3.2 — Portal live-events tests against the rebuilt ui-kit wrapper and
 * the shared transport shim (design LLD-D1/D2/D3/D8; threat-model S3, S4, I5,
 * I7, T5).
 *
 * Verifies:
 * - protocol conformance through the Portal transport shim: the constructor
 *   URL and the two AppSync Events subprotocols carrying the HTTP host and
 *   the caller JWT as an HTTP Bearer credential (`Authorization: Bearer
 *   <jwt>`), `connection_init` without a payload, `subscribe` `channel` +
 *   `authorization`, `data.event` JSON strings mapped to every additive
 *   `LiveEvent` field, the `ka` watchdog, connection-level close/error ⇒
 *   `onStateChange('disconnected')`, and LLD-D8 `subscribe_error`
 *   subscription-scoped behaviour (socket stays open, state stays connected,
 *   refused-id data ignored, healthy channel delivers, unknown/missing id
 *   ignored, refused channel re-subscribed once only on the next socket after
 *   a genuine close);
 * - the TM-1 security intent: no AppSync events API key exists anywhere in
 *   the portal source; the caller's JWT is the only credential presented to
 *   the authorizer;
 * - the Portal invalidation map and the ≥30 s fallback poll;
 * - the Portal wrapper: `/users/pm-1/followups` and `/projects/{projectId}`
 *   subscriptions, `projectId` passed to the invalidation context, and
 *   `projectIdFromPaths` ignoring non-project/invalid-segment paths.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import path from 'node:path';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import {
  createWebSocketTransport,
  type ConnectionState,
  type EventsTransport,
  type LiveEvent,
  type WebSocketLike,
} from '@/lib/events/transport';
import {
  EVENT_TYPES,
  FALLBACK_POLL_MS,
  applyEventToCache,
  queryKeysForEvent,
} from '@/lib/events/invalidation';
import {
  LiveEventsProvider,
  projectIdFromPaths,
  useLiveEvents,
} from '@/lib/events/LiveEventsProvider';
import {
  fakeTransport,
  liveEventFixture,
  milestoneFixture,
  siteFixture,
  type FakeTransport,
} from '@/test/helpers';

// Spy on the wrapper's invalidation call so tests can assert the exact
// context (`{ userId, projectId }`) the Portal wrapper passes.
vi.mock('@/lib/events/invalidation', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/events/invalidation')>();
  return { ...actual, applyEventToCache: vi.fn(actual.applyEventToCache) };
});

const SRC = path.resolve(import.meta.dirname, '..');
const WSS_ENDPOINT = 'wss://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime';
const HTTP_HOST = 'abc123.appsync-api.us-east-2.amazonaws.com';
const TOKEN = 'caller-cognito-jwt';
const BEARER_TOKEN = `Bearer ${TOKEN}`;

type SocketListener = (ev: { data?: string | ArrayBuffer }) => void;

/** Fake WebSocket driving the AppSync Events Event API frames. */
class FakeWebSocket implements WebSocketLike {
  static instances: FakeWebSocket[] = [];

  readonly url: string;
  readonly protocols: string[];
  readyState = 0;
  sent: string[] = [];
  closed = false;
  private readonly listeners: Record<'open' | 'message' | 'close' | 'error', SocketListener[]> = {
    open: [],
    message: [],
    close: [],
    error: [],
  };

  constructor(url: string, protocols?: string | string[]) {
    this.url = url;
    this.protocols = protocols === undefined ? [] : Array.isArray(protocols) ? [...protocols] : [protocols];
    FakeWebSocket.instances.push(this);
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    this.closed = true;
    this.readyState = 3;
    this.emit('close');
  }

  addEventListener(type: 'open' | 'message' | 'close' | 'error', listener: SocketListener): void {
    this.listeners[type].push(listener);
  }

  removeEventListener(type: 'open' | 'message' | 'close' | 'error', listener: SocketListener): void {
    this.listeners[type] = this.listeners[type].filter((entry) => entry !== listener);
  }

  emit(type: 'open' | 'message' | 'close' | 'error', ev: { data?: string | ArrayBuffer } = {}): void {
    for (const listener of [...this.listeners[type]]) listener(ev);
  }

  emitOpen(): void {
    this.readyState = 1;
    this.emit('open');
  }

  emitClose(): void {
    this.readyState = 3;
    this.emit('close');
  }

  emitError(): void {
    this.emit('error');
  }

  emitFrame(frame: unknown): void {
    this.emit('message', { data: JSON.stringify(frame) });
  }

  emitRaw(data: string): void {
    this.emit('message', { data });
  }

  frames(): Array<Record<string, unknown>> {
    return this.sent.map((raw) => JSON.parse(raw) as Record<string, unknown>);
  }

  subscribedChannels(): string[] {
    return this.frames()
      .filter((frame) => frame.type === 'subscribe')
      .map((frame) => frame.channel as string);
  }
}

function createTransport(endpoint: string = WSS_ENDPOINT, token: string | null = TOKEN): EventsTransport {
  return createWebSocketTransport({
    endpoint,
    getAccessToken: () => token,
    WebSocketCtor: FakeWebSocket,
  });
}

async function openAndAck(
  transport: EventsTransport,
  ack: Record<string, unknown> = { type: 'connection_ack', connectionTimeoutMs: 300_000 },
): Promise<FakeWebSocket> {
  const promise = transport.connect();
  const ws = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
  ws.emitOpen();
  ws.emitFrame(ack);
  await promise;
  return ws;
}

function decodeHeaderProtocol(protocol: string): Record<string, unknown> {
  expect(protocol.startsWith('header-')).toBe(true);
  const encoded = protocol.slice('header-'.length);
  const base64 = encoded.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(encoded.length / 4) * 4, '=');
  return JSON.parse(atob(base64)) as Record<string, unknown>;
}

/** Serialize a `LiveEvent` into the CloudEvents channel envelope a data frame carries. */
function envelopeJson(event: LiveEvent): string {
  return JSON.stringify({
    id: event.id,
    type: event.type,
    subject: event.subject,
    correlationid: event.correlationId,
    orderid: event.orderId,
    data: {
      eventId: event.id ?? 'event-x',
      eventTime: '2026-12-27T00:00:00Z',
      eventType: event.type.split('.').at(-1) ?? 'Event',
      correlationId: event.correlationId ?? 'corr-x',
      event: event.data ?? {},
    },
  });
}

function walk(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir)) {
    const full = path.join(dir, entry);
    if (statSync(full).isDirectory()) out.push(...walk(full));
    else if (/\.(ts|tsx)$/.test(entry)) out.push(full);
  }
  return out;
}

function renderPortalLive(options: { fake?: FakeTransport } = {}) {
  const fake = options.fake ?? fakeTransport(() => 'jwt');
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>
      <LiveEventsProvider
        userId="pm-1"
        endpoint="wss://events.test"
        getAccessToken={() => 'jwt'}
        transportFactory={() => fake.transport}
      >
        {children}
      </LiveEventsProvider>
    </QueryClientProvider>
  );
  const view = renderHook(() => useLiveEvents(), { wrapper });
  return { ...view, fake, queryClient };
}

beforeEach(() => {
  FakeWebSocket.instances = [];
  vi.mocked(applyEventToCache).mockClear();
});

afterEach(() => {
  vi.useRealTimers();
  FakeWebSocket.instances = [];
});

describe('fakeTransport helpers (task 3.2)', () => {
  it('supports onStateChange and emitState transitions', () => {
    const fake = fakeTransport();
    expect(fake.transport.onStateChange).toBeTypeOf('function');
    const seen: ConnectionState[] = [];
    const off = fake.transport.onStateChange?.((state) => seen.push(state));
    fake.emitState('disconnected');
    fake.emitState('connected');
    expect(seen).toEqual(['disconnected', 'connected']);
    expect(fake.transport.state()).toBe('connected');
    off?.();
    fake.emitState('disconnected');
    expect(seen).toEqual(['disconnected', 'connected']);
  });

  it('can omit the optional onStateChange hook', () => {
    const fake = fakeTransport(undefined, { onStateChange: false });
    expect(fake.transport.onStateChange).toBeUndefined();
  });

  it('failNextConnect rejects the next connect only', async () => {
    const fake = fakeTransport(() => 'jwt');
    fake.failNextConnect();
    await expect(fake.transport.connect()).rejects.toThrow(/connect failed/);
    expect(fake.transport.state()).toBe('disconnected');
    await expect(fake.transport.connect()).resolves.toBeUndefined();
    expect(fake.state.connects).toBe(2);
    expect(fake.state.tokens).toEqual(['jwt', 'jwt']);
    expect(fake.transport.state()).toBe('connected');
  });

  it('emit delivers to active subscriptions and unsubscribe removes them', () => {
    const fake = fakeTransport();
    const received: LiveEvent[] = [];
    const off = fake.transport.subscribe(['/projects/proj-1'], (event) => received.push(event));
    const event = liveEventFixture({ type: EVENT_TYPES.projectAssignmentChange, subject: 'proj-1' });
    fake.emit(event);
    expect(received).toEqual([event]);
    off();
    fake.emit(event);
    expect(received).toEqual([event]);
  });
});

describe('portal status fixtures (task 3.2)', () => {
  it('siteFixture seeds proj-1 site-a and site-b with the spec services', () => {
    const siteA = siteFixture({ id: 'site-a' });
    expect(siteA.customerProjectId).toBe('proj-1');
    expect(siteA.rolledUpStatus).toBe('inProgress');
    expect(siteA.services).toEqual([
      { orderItemId: 'oi-1', orderId: 'po-1', name: 'OTT Security', fulfillmentStatus: 'completed' },
      { orderItemId: 'oi-2', orderId: 'po-1', name: 'DIA', fulfillmentStatus: 'inProgress' },
    ]);
    const siteB = siteFixture({ id: 'site-b' });
    expect(siteB.customerProjectId).toBe('proj-1');
    expect(siteB.rolledUpStatus).toBe('pending');
    expect(siteB.services).toEqual([
      { orderItemId: 'oi-9', orderId: 'po-2', name: 'OTT Security', fulfillmentStatus: 'pending' },
    ]);
    expect(siteFixture({ id: 'site-a', rolledUpStatus: 'completed' }).rolledUpStatus).toBe('completed');
  });

  it('milestoneFixture seeds ms-2 pending in jeopardy and ms-1 achieved', () => {
    const ms2 = milestoneFixture({ id: 'ms-2' });
    expect(ms2.customerProjectId).toBe('proj-1');
    expect(ms2.dueDate).toBe('2027-03-31T00:00:00Z');
    expect(ms2.state).toBe('pending');
    expect(ms2.jeopardy).toBe(true);
    expect(ms2.jeopardyReason).toBe('Order item oi-9 is in jeopardy');
    expect(ms2.achievedDate).toBeUndefined();
    const ms1 = milestoneFixture({ id: 'ms-1' });
    expect(ms1.state).toBe('achieved');
    expect(ms1.achievedDate).toBe('2027-02-20T10:00:00Z');
    expect(ms1.jeopardy).toBe(false);
  });

  it('liveEventFixture builds every additive LiveEvent field and omits absent ones', () => {
    const event = liveEventFixture({
      id: 'evt-1',
      type: EVENT_TYPES.projectStateChange,
      subject: 'proj-1',
      orderId: 'po-1',
      correlationId: 'corr-1',
      data: { customerProjectId: 'proj-1' },
    });
    expect(event).toEqual({
      id: 'evt-1',
      type: EVENT_TYPES.projectStateChange,
      subject: 'proj-1',
      orderId: 'po-1',
      correlationId: 'corr-1',
      data: { customerProjectId: 'proj-1' },
    });
    expect(liveEventFixture({ type: 'galaxy.test.Event' })).toEqual({ type: 'galaxy.test.Event' });
  });
});

describe('projectIdFromPaths (task 3.2)', () => {
  it('derives the project id only from an exact /projects/{valid segment} path', () => {
    expect(projectIdFromPaths(['/projects/proj-9'])).toBe('proj-9');
    expect(projectIdFromPaths(['/users/pm-1/followups', '/projects/proj-9'])).toBe('proj-9');
    expect(projectIdFromPaths(['/projects/3f2a8c1e-4b5d-4a6f-9c7d-0123456789ab'])).toBe(
      '3f2a8c1e-4b5d-4a6f-9c7d-0123456789ab',
    );
    expect(projectIdFromPaths(['/users/pm-1/followups'])).toBeNull();
    expect(projectIdFromPaths(['/orders/po-1'])).toBeNull();
    expect(projectIdFromPaths(['/ops/fallout'])).toBeNull();
    expect(projectIdFromPaths(['/projects/-leading'])).toBeNull();
    expect(projectIdFromPaths(['/projects/trailing-'])).toBeNull();
    expect(projectIdFromPaths(['/projects/-'])).toBeNull();
    expect(projectIdFromPaths(['/projects/'])).toBeNull();
    expect(projectIdFromPaths(['/projects/proj-9/extra'])).toBeNull();
    expect(projectIdFromPaths(['/projects/proj-9?x=1'])).toBeNull();
    expect(projectIdFromPaths(['/projects/proj.9'])).toBeNull();
    expect(projectIdFromPaths(['/projects/*'])).toBeNull();
    expect(projectIdFromPaths([`/projects/${'a'.repeat(51)}`])).toBeNull();
    expect(projectIdFromPaths([])).toBeNull();
  });
});

describe('transport shim — AppSync Events protocol conformance (LLD-D1)', () => {
  it('opens a wss socket with the exact two subprotocols carrying the HTTP host and caller JWT', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);

    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(ws.url).toBe(WSS_ENDPOINT);
    expect(ws.protocols).toHaveLength(2);
    expect(ws.protocols[0]).toBe('aws-appsync-event-ws');
    const header = decodeHeaderProtocol(ws.protocols[1]);
    expect(header).toEqual({ host: HTTP_HOST, Authorization: BEARER_TOKEN });
    expect(String(header.host)).not.toContain('appsync-realtime-api');
    expect(JSON.stringify(ws.protocols)).not.toMatch(/api[-_]?key/i);
    expect(transport.state()).toBe('connected');
  });

  it('sends connection_init with no payload and keeps the JWT out of frames', async () => {
    const transport = createTransport();
    const promise = transport.connect();
    const ws = FakeWebSocket.instances[0];
    ws.emitOpen();
    expect(ws.frames()).toEqual([{ type: 'connection_init' }]);
    expect(JSON.stringify(ws.frames())).not.toContain(TOKEN);
    expect(JSON.stringify(ws.frames())).not.toMatch(/api[-_]?key/i);
    ws.emitFrame({ type: 'connection_ack', connectionTimeoutMs: 300_000 });
    await promise;
    expect(transport.state()).toBe('connected');
  });

  it('presents the caller JWT as an HTTP Bearer credential on subscribe and never an AppSync API key', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);
    transport.subscribe(['/projects/proj-1'], () => {});

    const subscribeFrame = ws.frames().find((frame) => frame.type === 'subscribe');
    expect(subscribeFrame?.channel).toBe('/projects/proj-1');
    expect(subscribeFrame?.authorization).toEqual({ host: HTTP_HOST, Authorization: BEARER_TOKEN });
    expect(JSON.stringify(ws.frames())).not.toMatch(/api[-_]?key/i);
  });

  it('does not double-prefix an access token that already carries the Bearer scheme', async () => {
    const transport = createTransport(WSS_ENDPOINT, BEARER_TOKEN);
    const ws = await openAndAck(transport);
    const header = decodeHeaderProtocol(ws.protocols[1]);
    expect(header).toEqual({ host: HTTP_HOST, Authorization: BEARER_TOKEN });
    transport.subscribe(['/projects/proj-1'], () => {});
    const subscribeFrame = ws.frames().find((frame) => frame.type === 'subscribe');
    expect(subscribeFrame?.authorization).toEqual({ host: HTTP_HOST, Authorization: BEARER_TOKEN });
  });

  it('sends one subscribe frame per channel with channel, a unique id and authorization', async () => {
    const transport = createTransport();
    const received: LiveEvent[] = [];
    const unsubscribe = transport.subscribe(
      ['/projects/proj-1', '/users/pm-1/followups'],
      (event) => received.push(event),
    );
    const ws = await openAndAck(transport);
    const frames = ws.frames();
    expect(frames[0]).toEqual({ type: 'connection_init' });

    const subscribeFrames = frames.filter((frame) => frame.type === 'subscribe');
    expect(subscribeFrames).toHaveLength(2);
    const ids = subscribeFrames.map((frame) => frame.id as string);
    expect(new Set(ids).size).toBe(2);
    expect(subscribeFrames.map((frame) => frame.channel as string).sort()).toEqual([
      '/projects/proj-1',
      '/users/pm-1/followups',
    ]);
    for (const frame of subscribeFrames) {
      expect(frame.id).toMatch(/^[a-zA-Z0-9-_+]{1,128}$/);
      expect(frame.authorization).toEqual({ host: HTTP_HOST, Authorization: BEARER_TOKEN });
      expect(JSON.stringify(frame)).not.toMatch(/api[-_]?key/i);
    }
    expect(received).toEqual([]);
    unsubscribe();
  });

  it('maps data.event JSON strings to every additive LiveEvent field', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);
    const received: LiveEvent[] = [];
    transport.subscribe(['/projects/proj-1'], (event) => received.push(event));
    const id = ws.frames().find((frame) => frame.type === 'subscribe')?.id as string;

    const first = liveEventFixture({
      id: 'evt-1',
      type: 'galaxy.product-ordering.ProductOrderStateChangeEvent',
      subject: 'po-1',
      orderId: 'po-1',
      correlationId: 'corr-1',
      data: { productOrder: { id: 'po-1', state: 'inProgress' } },
    });
    const second = liveEventFixture({
      id: 'evt-2',
      type: 'galaxy.product-ordering.ProductOrderStateChangeEvent',
      subject: 'po-2',
      orderId: 'po-2',
      correlationId: 'corr-2',
      data: { productOrder: { id: 'po-2', state: 'completed' } },
    });
    ws.emitFrame({
      type: 'data',
      id,
      event: [envelopeJson(first), 'not-json', envelopeJson(second)],
    });

    expect(received).toEqual([first, second]);
  });

  it('ignores data frames for unknown ids, non-array events and malformed frames without throwing', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);
    const received: LiveEvent[] = [];
    transport.subscribe(['/projects/proj-1'], (event) => received.push(event));
    const id = ws.frames().find((frame) => frame.type === 'subscribe')?.id as string;
    const event = liveEventFixture({ id: 'evt-1', type: EVENT_TYPES.projectStateChange });

    ws.emitFrame({ type: 'data', id: 'unknown-id', event: [envelopeJson(event)] });
    ws.emitFrame({ type: 'data', id, event: 'not-an-array' });
    ws.emitRaw('{malformed');
    ws.emitFrame({ type: 'unknown_frame' });

    expect(received).toEqual([]);
    expect(transport.state()).toBe('connected');
  });

  it('rejects non-wss endpoints without opening a socket and opens no socket without a token', async () => {
    for (const endpoint of [
      'ws://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime',
      'https://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime',
      'not a url',
    ]) {
      const transport = createTransport(endpoint);
      await expect(transport.connect()).rejects.toThrow(/wss/i);
      expect(FakeWebSocket.instances, endpoint).toHaveLength(0);
    }
    const noToken = createTransport(WSS_ENDPOINT, null);
    await expect(noToken.connect()).rejects.toThrow(/token/i);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it('closes the socket and reports disconnected when no ka arrives within connectionTimeoutMs', async () => {
    vi.useFakeTimers();
    const transport = createTransport();
    const states: ConnectionState[] = [];
    transport.onStateChange?.((state) => states.push(state));

    const promise = transport.connect();
    const ws = FakeWebSocket.instances[0];
    ws.emitOpen();
    ws.emitFrame({ type: 'connection_ack', connectionTimeoutMs: 5_000 });
    await promise;
    expect(transport.state()).toBe('connected');

    await vi.advanceTimersByTimeAsync(4_000);
    expect(transport.state()).toBe('connected');
    ws.emitFrame({ type: 'ka' });
    await vi.advanceTimersByTimeAsync(4_000);
    expect(transport.state()).toBe('connected');
    expect(ws.closed).toBe(false);

    await vi.advanceTimersByTimeAsync(1_000);
    expect(transport.state()).toBe('disconnected');
    expect(ws.closed).toBe(true);
    expect(states).toContain('disconnected');
  });

  it('connection-level close and error invoke onStateChange(disconnected)', async () => {
    const closeTransport = createTransport();
    const closeStates: ConnectionState[] = [];
    closeTransport.onStateChange?.((state) => closeStates.push(state));
    const closeWs = await openAndAck(closeTransport);
    closeWs.emitClose();
    expect(closeTransport.state()).toBe('disconnected');
    expect(closeStates.at(-1)).toBe('disconnected');

    const errorTransport = createTransport();
    const errorStates: ConnectionState[] = [];
    errorTransport.onStateChange?.((state) => errorStates.push(state));
    const errorWs = await openAndAck(errorTransport);
    errorWs.emitError();
    expect(errorTransport.state()).toBe('disconnected');
    expect(errorStates.at(-1)).toBe('disconnected');
    expect(errorWs.closed).toBe(true);
  });

  it('treats broadcast_error and connection_error as connection-level failures', async () => {
    for (const frameType of ['broadcast_error', 'connection_error']) {
      const transport = createTransport();
      const states: ConnectionState[] = [];
      transport.onStateChange?.((state) => states.push(state));
      const ws = await openAndAck(transport);

      ws.emitFrame({
        type: frameType,
        id: 'sub1',
        errors: [{ errorType: 'MessageProcessingError', message: 'lost' }],
      });

      expect(transport.state(), frameType).toBe('disconnected');
      expect(states, frameType).toContain('disconnected');
      expect(ws.closed, frameType).toBe(true);
    }
  });

  it('treats subscribe_error as subscription-scoped (LLD-D8)', async () => {
    const transport = createTransport();
    const states: ConnectionState[] = [];
    transport.onStateChange?.((state) => states.push(state));
    const refusedReceived: LiveEvent[] = [];
    const healthyReceived: LiveEvent[] = [];
    transport.subscribe(['/projects/proj-1'], (event) => refusedReceived.push(event));
    transport.subscribe(['/users/pm-1/followups'], (event) => healthyReceived.push(event));
    const ws = await openAndAck(transport);

    const subscribeFrames = ws.frames().filter((frame) => frame.type === 'subscribe');
    const refusedId = subscribeFrames.find((frame) => frame.channel === '/projects/proj-1')?.id as string;
    const healthyId = subscribeFrames.find((frame) => frame.channel === '/users/pm-1/followups')?.id as string;
    ws.emitFrame({ type: 'subscribe_success', id: refusedId });
    ws.emitFrame({ type: 'subscribe_success', id: healthyId });

    ws.emitFrame({
      type: 'subscribe_error',
      id: refusedId,
      errors: [{ errorType: 'SubscriptionProcessingError', message: 'refused' }],
    });
    expect(transport.state()).toBe('connected');
    expect(states).not.toContain('disconnected');
    expect(ws.closed).toBe(false);
    expect(ws.frames().filter((frame) => frame.type === 'subscribe')).toHaveLength(2);

    ws.emitFrame({ type: 'data', id: refusedId, event: [envelopeJson(liveEventFixture({ id: 'evt-refused', type: EVENT_TYPES.projectStateChange }))] });
    expect(refusedReceived).toEqual([]);
    ws.emitFrame({ type: 'data', id: healthyId, event: [envelopeJson(liveEventFixture({ id: 'evt-healthy', type: EVENT_TYPES.projectAssignmentChange }))] });
    expect(healthyReceived).toHaveLength(1);
    expect(healthyReceived[0]?.id).toBe('evt-healthy');

    ws.emitFrame({ type: 'subscribe_error', id: 'unknown-id', errors: [] });
    ws.emitFrame({ type: 'subscribe_error', errors: [] });
    expect(transport.state()).toBe('connected');
    expect(ws.closed).toBe(false);
    expect(states).toEqual(['connecting', 'connected']);
  });

  it('re-subscribes a refused channel once only on the next socket after a genuine close (LLD-D8)', async () => {
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <LiveEventsProvider
          userId="pm-1"
          endpoint={WSS_ENDPOINT}
          getAccessToken={() => TOKEN}
          transportFactory={(opts) => createWebSocketTransport({ ...opts, WebSocketCtor: FakeWebSocket })}
        >
          {children}
        </LiveEventsProvider>
      </QueryClientProvider>
    );
    const view = renderHook(() => useLiveEvents(), { wrapper });
    expect(FakeWebSocket.instances).toHaveLength(1);
    const first = FakeWebSocket.instances[0];

    act(() => {
      first.emitOpen();
      first.emitFrame({ type: 'connection_ack', connectionTimeoutMs: 300_000 });
    });
    await act(async () => {
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
    expect(view.result.current.connectionState).toBe('connected');
    expect(first.subscribedChannels()).toEqual(['/users/pm-1/followups']);

    let unsubscribe = () => {};
    act(() => {
      unsubscribe = view.result.current.subscribeProject('proj-1');
    });
    expect(first.subscribedChannels()).toEqual(['/users/pm-1/followups', '/projects/proj-1']);
    const frames = first.frames();
    const refusedId = frames.find(
      (frame) => frame.type === 'subscribe' && frame.channel === '/projects/proj-1',
    )?.id as string;
    const healthyId = frames.find(
      (frame) => frame.type === 'subscribe' && frame.channel === '/users/pm-1/followups',
    )?.id as string;

    act(() => {
      first.emitFrame({ type: 'subscribe_error', id: refusedId, errors: [] });
    });
    expect(view.result.current.connectionState).toBe('connected');
    expect(view.result.current.transport?.state()).toBe('connected');
    expect(first.closed).toBe(false);

    // No reconnect is scheduled and the refused channel is not retried while
    // the socket stays open.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(first.subscribedChannels()).toEqual(['/users/pm-1/followups', '/projects/proj-1']);
    expect(first.frames().filter((frame) => frame.type === 'unsubscribe')).toEqual([]);

    // The refused channel's data frames are ignored; the healthy channel delivers.
    vi.mocked(applyEventToCache).mockClear();
    const refusedEvent = liveEventFixture({
      id: 'evt-refused',
      type: EVENT_TYPES.projectStateChange,
      subject: 'proj-1',
      data: { customerProjectId: 'proj-1' },
    });
    const healthyEvent = liveEventFixture({
      id: 'evt-healthy',
      type: EVENT_TYPES.projectAssignmentChange,
      subject: 'proj-1',
      data: { customerProjectId: 'proj-1', assignment: { ownerUserId: 'pm-1' } },
    });
    act(() => {
      first.emitFrame({ type: 'data', id: refusedId, event: [envelopeJson(refusedEvent)] });
      first.emitFrame({ type: 'data', id: healthyId, event: [envelopeJson(healthyEvent)] });
    });
    expect(view.result.current.lastEventAt).toBeTypeOf('number');
    const applied = vi.mocked(applyEventToCache).mock.calls.map((call) => call[0]);
    expect(applied).toEqual([healthyEvent]);
    expect(applied).not.toContainEqual(refusedEvent);

    // Unknown and missing subscription ids are ignored without touching the connection.
    act(() => {
      first.emitFrame({ type: 'subscribe_error', id: 'unknown-id', errors: [] });
      first.emitFrame({ type: 'subscribe_error', errors: [] });
    });
    expect(view.result.current.connectionState).toBe('connected');
    expect(first.closed).toBe(false);

    // A genuine connection loss (close) reconnects and re-subscribes each
    // active channel exactly once on the new socket.
    act(() => {
      first.emitClose();
    });
    expect(view.result.current.connectionState).toBe('disconnected');
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);
    const second = FakeWebSocket.instances[1];

    act(() => {
      second.emitOpen();
      second.emitFrame({ type: 'connection_ack', connectionTimeoutMs: 300_000 });
    });
    await act(async () => {
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
    expect(view.result.current.connectionState).toBe('connected');
    expect(second.subscribedChannels().sort()).toEqual(['/projects/proj-1', '/users/pm-1/followups']);
    expect(second.frames().filter((frame) => frame.type === 'subscribe')).toHaveLength(2);
    expect(second.frames().filter((frame) => frame.type === 'unsubscribe')).toEqual([]);
    // The old socket saw no retry of the refused channel.
    expect(first.subscribedChannels()).toEqual(['/users/pm-1/followups', '/projects/proj-1']);

    unsubscribe();
  });
});

describe('AppSync subscription wiring (TM-1, task 3.2)', () => {
  it('no AppSync events API key exists anywhere in the portal source', () => {
    const files = walk(SRC);
    expect(files.length).toBeGreaterThan(0);
    for (const file of files) {
      const content = readFileSync(file, 'utf8');
      // No key assignment/identifier in any form (comments may mention the
      // policy in prose — the words "API key" are fine; a key assignment is not).
      expect(content, `API key material in ${file}`).not.toMatch(/api[_-]?key\s*[:=]/i);
      expect(content, `API key material in ${file}`).not.toMatch(/VITE_APPSYNC[A-Z_]*KEY/i);
    }
  });

  it('the invalidation map covers every event type per the design', () => {
    const ctx = { userId: 'pm-1' };

    // assignment → queue rows + owner display + BOTH users' follow-ups.
    const assignment = queryKeysForEvent(
      {
        type: EVENT_TYPES.projectAssignmentChange,
        subject: 'proj-1',
        data: {
          customerProjectId: 'proj-1',
          assignment: { previousOwnerUserId: 'pm-1', ownerUserId: 'pm-2', mode: 'claim', actorUserId: 'pm-2' },
        },
      },
      ctx,
    );
    expect(assignment).toContainEqual(['queue']);
    expect(assignment).toContainEqual(['project', 'proj-1']);
    expect(assignment).toContainEqual(['followUps', 'pm-1']);
    expect(assignment).toContainEqual(['followUps', 'pm-2']);

    // task assignment → the two users' follow-ups + the project's task list.
    const taskEvent = queryKeysForEvent(
      {
        type: EVENT_TYPES.taskAssignmentChange,
        subject: 't-1',
        data: { projectTaskId: 't-1', customerProjectId: 'proj-1', action: 'transferred', previousOwnerUserId: 'pm-1', ownerUserId: 'pm-2' },
      },
      ctx,
    );
    expect(taskEvent).toContainEqual(['projectTasks', 'proj-1']);
    expect(taskEvent).toContainEqual(['followUps', 'pm-1']);
    expect(taskEvent).toContainEqual(['followUps', 'pm-2']);

    // checklist → the project's checklist panel + gate indication via refetch.
    const checklistEvent = queryKeysForEvent(
      {
        type: EVENT_TYPES.checklistStateChange,
        subject: 'cl-1',
        data: { projectChecklistId: 'cl-1', customerProjectId: 'proj-1', kind: 'handoff', projectChecklistItemId: 'ci-1', state: 'complete', completedByUserId: 'pm-1' },
      },
      ctx,
    );
    expect(checklistEvent).toContainEqual(['checklists', 'proj-1']);
    expect(checklistEvent).toContainEqual(['project', 'proj-1']);
  });

  it('applyEventToCache invalidates the mapped queries', async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    queryClient.setQueryData(['queue'], [{ id: 'proj-1' }]);
    applyEventToCache(
      { type: EVENT_TYPES.projectAssignmentChange, subject: 'proj-1', data: { customerProjectId: 'proj-1', assignment: { ownerUserId: 'pm-2', actorUserId: 'pm-2' } } },
      queryClient,
      { userId: 'pm-1' },
    );
    expect(invalidateSpy).toHaveBeenCalled();
    const keys = invalidateSpy.mock.calls.map((c) => (c[0] as { queryKey?: string[] }).queryKey);
    expect(keys).toContainEqual(['queue']);
    invalidateSpy.mockRestore();
  });

  it('the fallback poll is never faster than 30 s (O-1)', () => {
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });
});

describe('Portal LiveEventsProvider wrapper (LLD-D2)', () => {
  it('subscribes /users/pm-1/followups and /projects/proj-9 and passes the caller JWT', async () => {
    const { result, fake } = renderPortalLive();
    await waitFor(() => expect(result.current.connectionState).toBe('connected'));
    // The user's own channel is subscribed at connect.
    expect(fake.state.subscriptions.some((s) => s.paths.includes('/users/pm-1/followups'))).toBe(true);
    // The JWT reached the transport's connect (authorizer input).
    expect(fake.state.tokens).toContain('jwt');

    // A project subscription rides the same transport.
    const unsubscribe = result.current.subscribeProject('proj-9');
    expect(fake.state.subscriptions.some((s) => s.paths.includes('/projects/proj-9'))).toBe(true);
    unsubscribe();

    // Invalid project segments produce no subscription (fail closed).
    const before = fake.state.subscriptions.length;
    result.current.subscribeProject('-bad');
    result.current.subscribeProject('proj-9/extra');
    result.current.subscribeProject('');
    expect(fake.state.subscriptions).toHaveLength(before);
  });

  it('hands the transport the caller JWT as an HTTP Bearer credential (m-3562)', async () => {
    const captured: (string | null)[] = [];
    const fake = fakeTransport(() => 'jwt');
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <LiveEventsProvider
          userId="pm-1"
          endpoint="wss://events.test"
          getAccessToken={() => 'jwt'}
          transportFactory={(opts) => {
            captured.push(opts.getAccessToken());
            return fake.transport;
          }}
        >
          {children}
        </LiveEventsProvider>
      </QueryClientProvider>
    );
    renderHook(() => useLiveEvents(), { wrapper });
    await waitFor(() => expect(captured.length).toBeGreaterThan(0));
    expect(captured[0]).toBe('Bearer jwt');
    expect(captured[0]).not.toMatch(/api[-_]?key/i);
  });

  it('applies delivered events and records lastEventAt', async () => {
    const { result, fake } = renderPortalLive();
    await waitFor(() => expect(result.current.connectionState).toBe('connected'));

    const unsubscribe = result.current.subscribeProject('proj-9');
    const event = liveEventFixture({
      type: EVENT_TYPES.projectAssignmentChange,
      subject: 'proj-1',
      data: { customerProjectId: 'proj-1' },
    });
    act(() => {
      fake.emit(event);
    });
    expect(result.current.lastEventAt).toBeTypeOf('number');
    unsubscribe();
  });

  it('passes the derived projectId to the invalidation context and null for non-project paths', async () => {
    const { result, fake } = renderPortalLive();
    await waitFor(() => expect(result.current.connectionState).toBe('connected'));
    const unsubscribe = result.current.subscribeProject('proj-9');
    vi.mocked(applyEventToCache).mockClear();

    const event = liveEventFixture({
      type: EVENT_TYPES.projectStateChange,
      subject: 'proj-9',
      data: { customerProjectId: 'proj-9' },
    });
    act(() => {
      fake.emit(event);
    });

    const contexts = vi.mocked(applyEventToCache).mock.calls.map(
      (call) => call[2] as unknown as { userId: string; projectId: string | null },
    );
    expect(contexts).toContainEqual({ userId: 'pm-1', projectId: 'proj-9' });
    expect(contexts).toContainEqual({ userId: 'pm-1', projectId: null });
    expect(contexts).toHaveLength(2);
    unsubscribe();
  });

  it('reflects a transport connection loss through emitState', async () => {
    const { result, fake } = renderPortalLive();
    await waitFor(() => expect(result.current.connectionState).toBe('connected'));
    act(() => {
      fake.emitState('disconnected');
    });
    expect(result.current.connectionState).toBe('disconnected');
  });

  it('reports disconnected when the first connect fails', async () => {
    const fake = fakeTransport(() => 'jwt');
    fake.failNextConnect();
    const { result, unmount } = renderPortalLive({ fake });
    await waitFor(() => {
      expect(fake.state.connects).toBe(1);
      expect(result.current.connectionState).toBe('disconnected');
    });
    unmount();
  });

  it('connects a transport without the optional onStateChange hook', async () => {
    const fake = fakeTransport(() => 'jwt', { onStateChange: false });
    const { result } = renderPortalLive({ fake });
    await waitFor(() => expect(result.current.connectionState).toBe('connected'));
    expect(fake.state.connects).toBe(1);
  });
});
