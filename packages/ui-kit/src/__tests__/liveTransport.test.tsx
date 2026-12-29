/**
 * Protocol-conformance suite for the AppSync Events Event API WebSocket
 * transport (design LLD-D1; threat-model S3, S4, S6, I3, I5, I7, §6).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ConnectionState, EventsTransport, LiveEvent, WebSocketLike } from '../live/types';
import { createWebSocketTransport } from '../live/transport';

const WSS_ENDPOINT = 'wss://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime';
const HTTP_HOST = 'abc123.appsync-api.us-east-2.amazonaws.com';
const TOKEN = 'caller-cognito-jwt';

type SocketListener = (ev: { data?: string | ArrayBuffer }) => void;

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
}

function createTransport(endpoint: string = WSS_ENDPOINT, token: string | null = TOKEN): EventsTransport {
  return createWebSocketTransport({
    endpoint,
    getAccessToken: () => token,
    WebSocketCtor: FakeWebSocket,
  });
}

async function openAndAck(transport: EventsTransport, ack: Record<string, unknown> = { type: 'connection_ack', connectionTimeoutMs: 300_000 }): Promise<FakeWebSocket> {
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

function envelope(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: 'evt-1',
    type: 'galaxy.orchestration.PlanItemStateChangeEvent',
    subject: 'pi-2',
    correlationid: 'corr-1',
    orderid: 'po-1',
    data: {
      eventId: 'event-1',
      eventTime: '2026-12-26T00:00:00Z',
      eventType: 'PlanItemStateChangeEvent',
      correlationId: 'corr-1',
      event: {
        planItem: { id: 'pi-2', planId: 'plan-po-1', state: 'completed' },
      },
    },
    ...overrides,
  };
}

beforeEach(() => {
  FakeWebSocket.instances = [];
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe('createWebSocketTransport — endpoint and subprotocol (LLD-D1, threat-model I5, I7)', () => {
  it('opens a wss socket with the exact two AppSync Events subprotocols carrying the HTTP host and caller JWT', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);

    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(ws.url).toBe(WSS_ENDPOINT);
    expect(ws.protocols).toHaveLength(2);
    expect(ws.protocols[0]).toBe('aws-appsync-event-ws');

    const header = decodeHeaderProtocol(ws.protocols[1]);
    expect(header).toEqual({ host: HTTP_HOST, Authorization: TOKEN });
    expect(JSON.stringify(ws.protocols)).not.toMatch(/api[-_]?key/i);
    expect(transport.state()).toBe('connected');
  });

  it('derives the HTTP host by replacing appsync-realtime-api with appsync-api', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);
    const header = decodeHeaderProtocol(ws.protocols[1]);
    expect(header.host).toBe(HTTP_HOST);
    expect(String(header.host)).not.toContain('appsync-realtime-api');
  });

  it('keeps the HTTP host unchanged for a custom-domain real-time endpoint', async () => {
    const transport = createTransport('wss://api.example.com/event/realtime');
    const ws = await openAndAck(transport);
    const header = decodeHeaderProtocol(ws.protocols[1]);
    expect(header).toEqual({ host: 'api.example.com', Authorization: TOKEN });
  });

  it('rejects every non-wss endpoint without opening a socket', async () => {
    for (const endpoint of [
      'ws://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime',
      'https://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime',
      'http://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime',
      'not a url',
      '',
    ]) {
      const transport = createTransport(endpoint);
      await expect(transport.connect()).rejects.toThrow(/wss/i);
      expect(FakeWebSocket.instances, endpoint).toHaveLength(0);
      expect(transport.state()).toBe('disconnected');
    }
  });

  it('opens no socket when getAccessToken() returns null', async () => {
    const transport = createTransport(WSS_ENDPOINT, null);
    await expect(transport.connect()).rejects.toThrow(/token/i);
    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(transport.state()).toBe('disconnected');
  });
});

describe('createWebSocketTransport — handshake', () => {
  it('sends connection_init with no payload and resolves connect only after connection_ack', async () => {
    const transport = createTransport();
    const promise = transport.connect();
    const ws = FakeWebSocket.instances[0];

    expect(transport.state()).toBe('connecting');
    expect(ws.sent).toHaveLength(0);

    ws.emitOpen();
    expect(ws.frames()).toEqual([{ type: 'connection_init' }]);
    expect(JSON.stringify(ws.frames())).not.toContain(TOKEN);
    expect(transport.state()).toBe('connecting');

    let settled = false;
    void promise.then(() => {
      settled = true;
    });
    await Promise.resolve();
    expect(settled).toBe(false);

    ws.emitFrame({ type: 'connection_ack', connectionTimeoutMs: 300_000 });
    await promise;
    expect(settled).toBe(true);
    expect(transport.state()).toBe('connected');
  });

  it('rejects connect when connection_ack never arrives within the connection timeout', async () => {
    vi.useFakeTimers();
    const transport = createTransport();
    const promise = transport.connect();
    const ws = FakeWebSocket.instances[0];
    ws.emitOpen();

    const rejection = expect(promise).rejects.toThrow(/acknowledg/i);
    await vi.advanceTimersByTimeAsync(300_000);
    await rejection;

    expect(transport.state()).toBe('disconnected');
    expect(ws.closed).toBe(true);
  });

  it('reports connecting, connected and disconnected transitions to onStateChange listeners', async () => {
    const transport = createTransport();
    const states: ConnectionState[] = [];
    const off = transport.onStateChange?.((state) => states.push(state));
    expect(off).toBeDefined();

    const promise = transport.connect();
    expect(states).toEqual(['connecting']);
    const ws = FakeWebSocket.instances[0];
    ws.emitOpen();
    ws.emitFrame({ type: 'connection_ack', connectionTimeoutMs: 300_000 });
    await promise;
    expect(states).toEqual(['connecting', 'connected']);

    ws.emitClose();
    expect(states).toEqual(['connecting', 'connected', 'disconnected']);
    off?.();
  });

  it('rejects connect when the socket closes before connection_ack', async () => {
    const transport = createTransport();
    const promise = transport.connect();
    const ws = FakeWebSocket.instances[0];
    ws.emitOpen();
    ws.emitClose();
    await expect(promise).rejects.toThrow(/closed/i);
    expect(transport.state()).toBe('disconnected');
  });
});

describe('createWebSocketTransport — subscriptions', () => {
  it('sends one subscribe frame per channel after connection_ack with channel, id and authorization', async () => {
    const transport = createTransport();
    const received: LiveEvent[] = [];
    const unsubscribe = transport.subscribe(['/orders/po-1', '/ops/fallout'], (event) => received.push(event));
    expect(FakeWebSocket.instances).toHaveLength(0);

    const ws = await openAndAck(transport);
    const frames = ws.frames();
    expect(frames[0]).toEqual({ type: 'connection_init' });

    const subscribeFrames = frames.filter((frame) => frame.type === 'subscribe');
    expect(subscribeFrames).toHaveLength(2);
    const ids = subscribeFrames.map((frame) => frame.id as string);
    expect(new Set(ids).size).toBe(2);
    expect(subscribeFrames.map((frame) => frame.channel).sort()).toEqual(['/ops/fallout', '/orders/po-1']);

    for (const frame of subscribeFrames) {
      expect(frame.type).toBe('subscribe');
      expect(frame.id).toMatch(/^[a-zA-Z0-9-_+]{1,128}$/);
      expect(frame.authorization).toEqual({ host: HTTP_HOST, Authorization: TOKEN });
      expect(JSON.stringify(frame)).not.toMatch(/api[-_]?key/i);
    }
    expect(received).toEqual([]);
    unsubscribe();
  });

  it('sends subscribe frames immediately when already connected and unsubscribe sends unsubscribe {type, id}', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);
    const received: LiveEvent[] = [];
    const unsubscribe = transport.subscribe(['/orders/po-1'], (event) => received.push(event));

    const subscribeFrames = ws.frames().filter((frame) => frame.type === 'subscribe');
    expect(subscribeFrames).toHaveLength(1);
    const id = subscribeFrames[0].id as string;
    expect(subscribeFrames[0].channel).toBe('/orders/po-1');

    unsubscribe();
    const unsubscribeFrames = ws.frames().filter((frame) => frame.type === 'unsubscribe');
    expect(unsubscribeFrames).toEqual([{ type: 'unsubscribe', id }]);

    ws.emitFrame({ type: 'data', id, event: [JSON.stringify(envelope())] });
    expect(received).toEqual([]);
  });

  it('accepts subscribe_success and treats subscribe_error as subscription-scoped (LLD-D8)', async () => {
    const transport = createTransport();
    const states: ConnectionState[] = [];
    transport.onStateChange?.((state) => states.push(state));
    const refusedReceived: LiveEvent[] = [];
    const healthyReceived: LiveEvent[] = [];
    transport.subscribe(['/orders/po-1'], (event) => refusedReceived.push(event));
    transport.subscribe(['/ops/fallout'], (event) => healthyReceived.push(event));
    const ws = await openAndAck(transport);

    const subscribeFrames = ws.frames().filter((frame) => frame.type === 'subscribe');
    const refusedId = subscribeFrames.find((frame) => frame.channel === '/orders/po-1')?.id as string;
    const healthyId = subscribeFrames.find((frame) => frame.channel === '/ops/fallout')?.id as string;

    ws.emitFrame({ type: 'subscribe_success', id: refusedId });
    ws.emitFrame({ type: 'subscribe_success', id: healthyId });
    expect(transport.state()).toBe('connected');

    ws.emitFrame({
      type: 'subscribe_error',
      id: refusedId,
      errors: [{ errorType: 'SubscriptionProcessingError', message: 'refused' }],
    });
    expect(transport.state()).toBe('connected');
    expect(states).not.toContain('disconnected');
    expect(ws.closed).toBe(false);

    ws.emitFrame({ type: 'data', id: refusedId, event: [JSON.stringify(envelope())] });
    expect(refusedReceived).toEqual([]);
    ws.emitFrame({ type: 'data', id: healthyId, event: [JSON.stringify(envelope({ id: 'evt-2' }))] });
    expect(healthyReceived).toHaveLength(1);
    expect(healthyReceived[0]?.id).toBe('evt-2');

    ws.emitFrame({ type: 'subscribe_error', id: 'unknown-id', errors: [] });
    ws.emitFrame({ type: 'subscribe_error', errors: [] });
    expect(transport.state()).toBe('connected');
    expect(ws.closed).toBe(false);
    expect(states).toEqual(['connecting', 'connected']);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it('re-subscribes active channels on the new socket after a reconnect and re-subscribe does not duplicate', async () => {
    const transport = createTransport();
    const received: LiveEvent[] = [];
    transport.subscribe(['/orders/po-1'], (event) => received.push(event));

    const firstWs = await openAndAck(transport);
    expect(firstWs.frames().filter((frame) => frame.type === 'subscribe')).toHaveLength(1);

    firstWs.emitClose();
    expect(transport.state()).toBe('disconnected');

    const promise = transport.connect();
    expect(FakeWebSocket.instances).toHaveLength(2);
    const secondWs = FakeWebSocket.instances[1];
    secondWs.emitOpen();
    secondWs.emitFrame({ type: 'connection_ack', connectionTimeoutMs: 300_000 });
    await promise;
    expect(transport.state()).toBe('connected');

    const subscribeFrames = secondWs.frames().filter((frame) => frame.type === 'subscribe');
    expect(subscribeFrames).toHaveLength(1);
    expect(subscribeFrames[0].channel).toBe('/orders/po-1');
    expect(subscribeFrames[0].authorization).toEqual({ host: HTTP_HOST, Authorization: TOKEN });
    expect(subscribeFrames[0].id).toMatch(/^[a-zA-Z0-9-_+]{1,128}$/);

    secondWs.emitFrame({
      type: 'data',
      id: subscribeFrames[0].id as string,
      event: [JSON.stringify(envelope())],
    });
    expect(received).toHaveLength(1);

    transport.subscribe(['/orders/po-1'], (event) => received.push(event));
    expect(secondWs.frames().filter((frame) => frame.type === 'subscribe')).toHaveLength(1);
  });
});

describe('createWebSocketTransport — data frames', () => {
  it('maps data.event JSON strings to every additive LiveEvent field', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);
    const received: LiveEvent[] = [];
    transport.subscribe(['/orders/po-1'], (event) => received.push(event));
    const id = ws.frames().find((frame) => frame.type === 'subscribe')?.id as string;

    const first = envelope();
    const second = envelope({ id: 'evt-2', subject: 'pi-3', orderid: 'po-2' });
    ws.emitFrame({
      type: 'data',
      id,
      event: [JSON.stringify(first), 'not-json', JSON.stringify(second)],
    });

    expect(received).toHaveLength(2);
    expect(received[0]).toEqual({
      id: 'evt-1',
      type: 'galaxy.orchestration.PlanItemStateChangeEvent',
      subject: 'pi-2',
      data: { planItem: { id: 'pi-2', planId: 'plan-po-1', state: 'completed' } },
      correlationId: 'corr-1',
      orderId: 'po-1',
    });
    expect(received[1]).toEqual({
      id: 'evt-2',
      type: 'galaxy.orchestration.PlanItemStateChangeEvent',
      subject: 'pi-3',
      data: { planItem: { id: 'pi-2', planId: 'plan-po-1', state: 'completed' } },
      correlationId: 'corr-1',
      orderId: 'po-2',
    });
  });

  it('ignores data frames for unknown ids, non-JSON string events and malformed frames without throwing', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);
    const received: LiveEvent[] = [];
    transport.subscribe(['/orders/po-1'], (event) => received.push(event));
    const id = ws.frames().find((frame) => frame.type === 'subscribe')?.id as string;

    ws.emitFrame({ type: 'data', id: 'unknown-id', event: [JSON.stringify(envelope())] });
    ws.emitFrame({ type: 'data', id, event: 'not-an-array' });
    ws.emitRaw('{malformed');
    ws.emitRaw(JSON.stringify({ type: 'unknown_frame' }));
    ws.emitFrame({ type: 'data', id, event: [JSON.stringify({ type: 123 })] });

    expect(received).toEqual([]);
    expect(transport.state()).toBe('connected');
  });

  // DEPLOY-10: the live AppSync Events probe observed a data frame whose
  // `event` field is a single JSON string (one envelope), while the documented
  // form is an array of JSON strings. Both must deliver the same LiveEvent.
  it('accepts a data frame whose event is a single live JSON string (DEPLOY-10)', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);
    const received: LiveEvent[] = [];
    transport.subscribe(['/orders/po-1'], (event) => received.push(event));
    const id = ws.frames().find((frame) => frame.type === 'subscribe')?.id as string;

    ws.emitFrame({ type: 'data', id, event: JSON.stringify(envelope()) });

    expect(received).toEqual([
      {
        id: 'evt-1',
        type: 'galaxy.orchestration.PlanItemStateChangeEvent',
        subject: 'pi-2',
        data: { planItem: { id: 'pi-2', planId: 'plan-po-1', state: 'completed' } },
        correlationId: 'corr-1',
        orderId: 'po-1',
      },
    ]);
    expect(transport.state()).toBe('connected');
  });

  it('accepts a JSON string event that decodes to an array of envelopes', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);
    const received: LiveEvent[] = [];
    transport.subscribe(['/orders/po-1'], (event) => received.push(event));
    const id = ws.frames().find((frame) => frame.type === 'subscribe')?.id as string;

    ws.emitFrame({
      type: 'data',
      id,
      event: JSON.stringify([envelope(), envelope({ id: 'evt-2', subject: 'pi-3' })]),
    });

    expect(received.map((event) => event.id)).toEqual(['evt-1', 'evt-2']);
    expect(received[1]?.subject).toBe('pi-3');
    expect(transport.state()).toBe('connected');
  });

  it('defensively accepts already-parsed envelope objects and arrays of objects in event', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);
    const received: LiveEvent[] = [];
    transport.subscribe(['/orders/po-1'], (event) => received.push(event));
    const id = ws.frames().find((frame) => frame.type === 'subscribe')?.id as string;

    ws.emitFrame({ type: 'data', id, event: envelope() });
    ws.emitFrame({ type: 'data', id, event: [envelope({ id: 'evt-2' }), envelope({ id: 'evt-3' })] });

    expect(received.map((event) => event.id)).toEqual(['evt-1', 'evt-2', 'evt-3']);
    expect(transport.state()).toBe('connected');
  });

  it('ignores JSON string events that decode to neither an envelope object nor an array, without throwing', async () => {
    const transport = createTransport();
    const ws = await openAndAck(transport);
    const received: LiveEvent[] = [];
    transport.subscribe(['/orders/po-1'], (event) => received.push(event));
    const id = ws.frames().find((frame) => frame.type === 'subscribe')?.id as string;

    ws.emitFrame({ type: 'data', id, event: JSON.stringify('just a string') });
    ws.emitFrame({ type: 'data', id, event: JSON.stringify(42) });
    ws.emitFrame({ type: 'data', id, event: JSON.stringify(null) });
    ws.emitFrame({ type: 'data', id, event: JSON.stringify([]) });

    expect(received).toEqual([]);
    expect(transport.state()).toBe('connected');
  });
});

describe('createWebSocketTransport — keep-alive and connection loss', () => {
  it('treats ka frames as keep-alive and closes the socket when none arrives within connectionTimeoutMs', async () => {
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

  it('invokes onStateChange(disconnected) on close and error events', async () => {
    const transport = createTransport();
    const states: ConnectionState[] = [];
    transport.onStateChange?.((state) => states.push(state));
    const ws = await openAndAck(transport);

    ws.emitClose();
    expect(transport.state()).toBe('disconnected');
    expect(states.at(-1)).toBe('disconnected');

    const secondTransport = createTransport();
    const secondStates: ConnectionState[] = [];
    secondTransport.onStateChange?.((state) => secondStates.push(state));
    const secondWs = await openAndAck(secondTransport);

    secondWs.emitError();
    expect(secondTransport.state()).toBe('disconnected');
    expect(secondStates.at(-1)).toBe('disconnected');
    expect(secondWs.closed).toBe(true);
  });

  it('marks the connection lost on broadcast_error and connection_error frames', async () => {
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

  it('disconnect() unsubscribes every channel then closes the socket', async () => {
    const transport = createTransport();
    const states: ConnectionState[] = [];
    transport.onStateChange?.((state) => states.push(state));
    const ws = await openAndAck(transport);
    transport.subscribe(['/orders/po-1', '/ops/fallout'], () => {});

    const subIds = ws
      .frames()
      .filter((frame) => frame.type === 'subscribe')
      .map((frame) => frame.id as string);
    expect(subIds).toHaveLength(2);

    transport.disconnect();

    const unsubscribeFrames = ws.frames().filter((frame) => frame.type === 'unsubscribe');
    expect(unsubscribeFrames.map((frame) => frame.id).sort()).toEqual([...subIds].sort());
    expect(ws.closed).toBe(true);
    expect(transport.state()).toBe('disconnected');
    expect(states.at(-1)).toBe('disconnected');
  });
});

describe('createWebSocketTransport — no logging (threat-model I5, §6)', () => {
  it('never logs frames, headers, tokens or Authorization values', async () => {
    const spies = [
      vi.spyOn(console, 'log'),
      vi.spyOn(console, 'info'),
      vi.spyOn(console, 'warn'),
      vi.spyOn(console, 'error'),
      vi.spyOn(console, 'debug'),
    ];

    const transport = createTransport();
    transport.onStateChange?.(() => {});
    const ws = await openAndAck(transport);
    transport.subscribe(['/orders/po-1'], () => {});
    const id = ws.frames().find((frame) => frame.type === 'subscribe')?.id as string;

    ws.emitFrame({ type: 'ka' });
    ws.emitFrame({ type: 'data', id, event: [JSON.stringify(envelope())] });
    ws.emitRaw('{malformed');
    ws.emitFrame({ type: 'subscribe_error', id, errors: [] });
    transport.disconnect();

    for (const spy of spies) {
      expect(spy).not.toHaveBeenCalled();
    }
  });
});
