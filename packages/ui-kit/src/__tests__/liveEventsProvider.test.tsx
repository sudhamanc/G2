/**
 * Generic live-events provider, indicator and stale banner (design › UI ›
 * Shared live-events module, LLD-D2/D3; threat-model S3, S4, D1, I5, §6).
 */
import { StrictMode, useEffect } from 'react';
import { act, render, renderHook, screen } from '@testing-library/react';
import axe from 'axe-core';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  LiveEventsProvider,
  LiveIndicator,
  StaleBanner,
  useLiveEvents,
  type LiveEventsContextValue,
  type LiveEventsProviderProps,
} from '../live/LiveEvents';
import { createWebSocketTransport } from '../live/transport';
import type { ConnectionState, EventsTransport, LiveEvent, WebSocketLike } from '../live/types';

const ENDPOINT = 'wss://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime';
const NOT_CONFIGURED = 'Live updates are not configured — data refreshes at most every 30 seconds.';
const INTERRUPTED =
  'Live updates are interrupted — data may be up to 30 seconds stale. Reconnecting…';

interface FakeSubscription {
  paths: string[];
  onEvent: (event: LiveEvent) => void;
}

/** In-memory transport: each connect() stays pending until `ack` or `fail`. */
class FakeTransport implements EventsTransport {
  connects = 0;
  disconnects = 0;
  active: FakeSubscription[] = [];
  subscribeCalls: string[][] = [];
  unsubscribed: string[][] = [];
  private current: ConnectionState = 'disconnected';
  private readonly listeners = new Set<(state: ConnectionState) => void>();
  private settle: { resolve: () => void; reject: (reason: Error) => void } | null = null;

  connect(): Promise<void> {
    this.connects += 1;
    this.setState('connecting');
    return new Promise<void>((resolve, reject) => {
      this.settle = { resolve, reject };
    });
  }

  subscribe(paths: string[], onEvent: (event: LiveEvent) => void): () => void {
    const subscription = { paths, onEvent };
    this.subscribeCalls.push(paths);
    this.active.push(subscription);
    return () => {
      this.unsubscribed.push(paths);
      this.active = this.active.filter((entry) => entry !== subscription);
    };
  }

  disconnect(): void {
    this.disconnects += 1;
    this.active = [];
    this.setState('disconnected');
  }

  state(): ConnectionState {
    return this.current;
  }

  onStateChange(listener: (state: ConnectionState) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  setState(next: ConnectionState): void {
    this.current = next;
    for (const listener of [...this.listeners]) listener(next);
  }

  async ack(): Promise<void> {
    await act(async () => {
      this.settle?.resolve();
      this.setState('connected');
    });
  }

  async fail(): Promise<void> {
    await act(async () => {
      this.settle?.reject(new Error('refused'));
      this.setState('disconnected');
    });
  }

  /** Socket close, error or keep-alive timeout. */
  async drop(): Promise<void> {
    await act(async () => {
      this.active = [];
      this.setState('disconnected');
    });
  }

  emit(path: string, event: LiveEvent): void {
    act(() => {
      for (const entry of [...this.active]) {
        if (entry.paths.includes(path)) entry.onEvent(event);
      }
    });
  }
}

function liveEvent(overrides: Partial<LiveEvent> = {}): LiveEvent {
  return {
    id: 'evt-1',
    type: 'galaxy.orchestration.PlanItemStateChangeEvent',
    subject: 'pi-2',
    orderId: 'po-1',
    ...overrides,
  };
}

function envelopeJson(id: string): string {
  return JSON.stringify({
    id,
    type: 'galaxy.orchestration.PlanItemStateChangeEvent',
    subject: 'pi-2',
    correlationid: 'corr-1',
    orderid: 'po-1',
    data: {
      eventId: id,
      eventTime: '2026-12-27T00:00:00Z',
      eventType: 'PlanItemStateChangeEvent',
      correlationId: 'corr-1',
      event: {},
    },
  });
}

let transport: FakeTransport;
let factory: ReturnType<typeof vi.fn<NonNullable<LiveEventsProviderProps['transportFactory']>>>;
let live: LiveEventsContextValue;

function Probe() {
  live = useLiveEvents();
  return null;
}

function tree(props: Partial<LiveEventsProviderProps> = {}) {
  return (
    <LiveEventsProvider
      endpoint={ENDPOINT}
      enabled
      getAccessToken={() => 'jwt'}
      transportFactory={factory}
      reconnectDelaysMs={[0]}
      {...props}
    >
      <LiveIndicator />
      <StaleBanner />
      <Probe />
      {props.children}
    </LiveEventsProvider>
  );
}

async function advance(ms: number): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  transport = new FakeTransport();
  factory = vi.fn(() => transport);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('LiveEventsProvider — no live connection', () => {
  it.each([null, ''])('endpoint %j: banner on first render, no transport, not configured', (endpoint) => {
    const states: ConnectionState[] = [];
    function FirstRender() {
      states.push(useLiveEvents().connectionState);
      return null;
    }
    render(tree({ endpoint, children: <FirstRender /> }));

    expect(factory).not.toHaveBeenCalled();
    expect(states[0]).toBe('disconnected');
    expect(live.configured).toBe(false);
    const banner = screen.getByTestId('live-stale-banner');
    expect(banner).toHaveAttribute('data-reason', 'not-configured');
    expect(banner).toHaveAttribute('role', 'status');
    expect(banner).toHaveTextContent(NOT_CONFIGURED);
    expect(screen.getByTestId('live-indicator')).toHaveTextContent('Offline — polling every 30 s');
  });

  it('creates no transport while signed out even when an endpoint is configured', () => {
    render(tree({ enabled: false }));
    expect(factory).not.toHaveBeenCalled();
    expect(live.connectionState).toBe('disconnected');
    expect(live.configured).toBe(true);
  });
});

describe('LiveEventsProvider — connection states', () => {
  it('moves connecting → connected and drives the indicator and banner', async () => {
    render(tree());
    const indicator = screen.getByTestId('live-indicator');
    expect(indicator).toHaveAttribute('aria-live', 'polite');
    expect(indicator).toHaveAttribute('data-state', 'connecting');
    expect(indicator).toHaveTextContent('Connecting…');

    await transport.ack();
    expect(indicator).toHaveAttribute('data-state', 'connected');
    expect(indicator).toHaveTextContent('Live');
    expect(screen.queryByTestId('live-stale-banner')).toBeNull();

    await transport.drop();
    expect(indicator).toHaveAttribute('data-state', 'disconnected');
    expect(indicator).toHaveTextContent('Offline — polling every 30 s');
    expect(screen.getByTestId('live-stale-banner')).toHaveAttribute('data-reason', 'disconnected');
    expect(screen.getByTestId('live-stale-banner')).toHaveTextContent(INTERRUPTED);

    await advance(0);
    await transport.ack();
    expect(indicator).toHaveAttribute('data-state', 'connected');
    expect(screen.queryByTestId('live-stale-banner')).toBeNull();
  });

  it('reads the latest access token at connect time', () => {
    const { rerender } = render(tree({ getAccessToken: () => 'old' }));
    rerender(tree({ getAccessToken: () => 'renewed' }));
    expect(factory).toHaveBeenCalledTimes(1);
    expect(factory.mock.calls[0][0].endpoint).toBe(ENDPOINT);
    expect(factory.mock.calls[0][0].getAccessToken()).toBe('renewed');
  });

  it('connects a transport that has no onStateChange support', async () => {
    const subscribe = vi.fn(() => () => {});
    render(
      tree({
        transportFactory: () => ({
          connect: async () => {},
          subscribe,
          disconnect: () => {},
          state: () => 'connected',
        }),
      }),
    );
    await advance(0);
    expect(live.connectionState).toBe('connected');
    act(() => {
      live.subscribe(['/orders/po-1']);
    });
    expect(subscribe).toHaveBeenCalledTimes(1);
  });

  it('disconnects on unmount and never reconnects', async () => {
    const { unmount } = render(tree());
    await transport.ack();
    unmount();
    expect(transport.disconnects).toBe(1);
    await advance(120_000);
    expect(transport.connects).toBe(1);
  });

  it('cancels a pending reconnect on unmount', async () => {
    const { unmount } = render(tree({ reconnectDelaysMs: [1000] }));
    await transport.ack();
    await transport.drop();
    unmount();
    await advance(120_000);
    expect(transport.connects).toBe(1);
  });

  it('disconnects on sign-out and restores open subscriptions on the next session', async () => {
    const { rerender } = render(tree());
    act(() => {
      live.subscribe(['/orders/po-1']);
    });
    await transport.ack();

    rerender(tree({ enabled: false }));
    expect(transport.disconnects).toBe(1);
    expect(live.connectionState).toBe('disconnected');
    await advance(120_000);
    expect(transport.connects).toBe(1);

    transport = new FakeTransport();
    rerender(tree());
    await transport.ack();
    expect(transport.active.map((entry) => entry.paths)).toEqual([['/orders/po-1']]);
  });

  it('connects and subscribes under StrictMode effect replay', async () => {
    function OpenOrder() {
      const { subscribe } = useLiveEvents();
      useEffect(() => subscribe(['/orders/po-1']), [subscribe]);
      return null;
    }
    const created: FakeTransport[] = [];
    factory = vi.fn(() => {
      transport = new FakeTransport();
      created.push(transport);
      return transport;
    });
    render(<StrictMode>{tree({ children: <OpenOrder /> })}</StrictMode>);
    await transport.ack();
    expect(live.connectionState).toBe('connected');
    expect(transport.active.map((entry) => entry.paths)).toEqual([['/orders/po-1']]);
    for (const stale of created.slice(0, -1)) expect(stale.disconnects).toBe(1);
  });
});

describe('LiveEventsProvider — reconnect backoff (threat-model D1)', () => {
  it('doubles from 1 s, caps at 30 s and resets after a successful connect', async () => {
    vi.spyOn(Math, 'random').mockReturnValue(0.5); // zero jitter
    render(tree({ reconnectDelaysMs: undefined }));
    await transport.fail();

    let connects = 1;
    for (const delay of [1000, 2000, 4000, 8000, 16_000, 30_000, 30_000]) {
      await advance(delay - 1);
      expect(transport.connects, `before ${delay}`).toBe(connects);
      await advance(1);
      connects += 1;
      expect(transport.connects, `after ${delay}`).toBe(connects);
      await transport.fail();
    }

    await advance(30_000);
    await transport.ack();
    await transport.drop();
    connects = transport.connects;
    await advance(999);
    expect(transport.connects).toBe(connects);
    await advance(1);
    expect(transport.connects).toBe(connects + 1);
  });

  it.each([
    [0, 800],
    [1, 1200],
  ])('applies ±20 %% jitter (random %d → %d ms)', async (random, delay) => {
    vi.spyOn(Math, 'random').mockReturnValue(random);
    render(tree({ reconnectDelaysMs: undefined }));
    await transport.fail();
    await advance(delay - 1);
    expect(transport.connects).toBe(1);
    await advance(1);
    expect(transport.connects).toBe(2);
  });

  it('uses injected delays exactly and repeats the last one', async () => {
    render(tree({ reconnectDelaysMs: [10, 50] }));
    await transport.fail();
    await advance(10);
    expect(transport.connects).toBe(2);
    await transport.fail();
    await advance(50);
    expect(transport.connects).toBe(3);
    await transport.fail();
    await advance(49);
    expect(transport.connects).toBe(3);
    await advance(1);
    expect(transport.connects).toBe(4);
  });
});

describe('LiveEventsProvider — subscriptions', () => {
  it('records a subscription before the socket connects and re-registers it on each reconnect', async () => {
    const handler = vi.fn();
    render(tree());
    act(() => {
      live.subscribe(['/orders/po-1'], handler);
    });
    expect(transport.subscribeCalls).toEqual([]);

    await transport.ack();
    expect(transport.subscribeCalls).toEqual([['/orders/po-1']]);

    await transport.drop();
    await advance(0);
    await transport.ack();
    expect(transport.subscribeCalls).toEqual([['/orders/po-1'], ['/orders/po-1']]);
    expect(transport.active).toHaveLength(1);

    transport.emit('/orders/po-1', liveEvent());
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it('subscribes at once while connected; unsubscribe reaches the transport and is not re-registered', async () => {
    render(tree());
    await transport.ack();
    let unsubscribe = () => {};
    act(() => {
      unsubscribe = live.subscribe(['/orders/po-1']);
    });
    expect(transport.active).toHaveLength(1);

    act(() => {
      unsubscribe();
      unsubscribe();
    });
    expect(transport.unsubscribed).toEqual([['/orders/po-1']]);

    await transport.drop();
    await advance(0);
    await transport.ack();
    expect(transport.active).toEqual([]);
  });

  it('keeps a shared channel open until its last subscriber leaves', async () => {
    const first = vi.fn();
    const second = vi.fn();
    render(tree());
    await transport.ack();
    let leaveFirst = () => {};
    let leaveSecond = () => {};
    act(() => {
      leaveFirst = live.subscribe(['/ops/fallout'], first);
      leaveSecond = live.subscribe(['/ops/fallout'], second);
    });
    expect(transport.subscribeCalls).toEqual([['/ops/fallout']]);

    transport.emit('/ops/fallout', liveEvent({ id: 'evt-1' }));
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);

    act(() => leaveFirst());
    expect(transport.unsubscribed).toEqual([]);
    transport.emit('/ops/fallout', liveEvent({ id: 'evt-2' }));
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(2);

    act(() => leaveSecond());
    expect(transport.unsubscribed).toEqual([['/ops/fallout']]);
  });
});

describe('LiveEventsProvider — events', () => {
  it('calls onEvent with the subscription paths, then the handler, and updates lastEventAt', async () => {
    vi.setSystemTime(new Date('2026-12-27T10:00:00Z'));
    const order: string[] = [];
    const onEvent = vi.fn(() => {
      order.push('onEvent');
    });
    render(tree({ onEvent }));
    act(() => {
      live.subscribe(['/orders/po-1', '/ops/fallout'], () => {
        order.push('handler');
      });
    });
    await transport.ack();
    expect(live.lastEventAt).toBeNull();

    transport.emit('/orders/po-1', liveEvent());
    expect(onEvent).toHaveBeenCalledWith(liveEvent(), { paths: ['/orders/po-1', '/ops/fallout'] });
    expect(order).toEqual(['onEvent', 'handler']);
    expect(live.lastEventAt).toBe(Date.parse('2026-12-27T10:00:00Z'));
  });

  it('applies a repeated event id once across channels and reconnects', async () => {
    const onEvent = vi.fn();
    const handler = vi.fn();
    render(tree({ onEvent }));
    act(() => {
      live.subscribe(['/orders/po-1', '/ops/fallout'], handler);
    });
    await transport.ack();
    transport.emit('/orders/po-1', liveEvent());
    const acceptedAt = live.lastEventAt;
    await advance(5000);
    transport.emit('/ops/fallout', liveEvent());
    expect(live.lastEventAt).toBe(acceptedAt);

    await transport.drop();
    await advance(0);
    await transport.ack();
    transport.emit('/orders/po-1', liveEvent());

    expect(onEvent).toHaveBeenCalledTimes(1);
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it('does not dedupe events without an id', async () => {
    const onEvent = vi.fn();
    render(tree({ onEvent }));
    act(() => {
      live.subscribe(['/orders/po-1']);
    });
    await transport.ack();
    transport.emit('/orders/po-1', liveEvent({ id: undefined }));
    transport.emit('/orders/po-1', liveEvent({ id: undefined }));
    expect(onEvent).toHaveBeenCalledTimes(2);
  });

  it('bounds the seen ids with seenLimit', async () => {
    const onEvent = vi.fn();
    render(tree({ onEvent, seenLimit: 1 }));
    act(() => {
      live.subscribe(['/orders/po-1']);
    });
    await transport.ack();
    for (const id of ['evt-1', 'evt-2', 'evt-1']) transport.emit('/orders/po-1', liveEvent({ id }));
    expect(onEvent).toHaveBeenCalledTimes(3);
  });

  it('starts a new session with an empty seen-id set', async () => {
    const onEvent = vi.fn();
    const { rerender } = render(tree({ onEvent }));
    act(() => {
      live.subscribe(['/orders/po-1']);
    });
    await transport.ack();
    transport.emit('/orders/po-1', liveEvent());
    rerender(tree({ onEvent, enabled: false }));
    rerender(tree({ onEvent }));
    await transport.ack();
    transport.emit('/orders/po-1', liveEvent());
    expect(onEvent).toHaveBeenCalledTimes(2);
  });
});

describe('LiveEventsProvider — with the AppSync Events transport', () => {
  type SocketEvent = 'open' | 'message' | 'close' | 'error';
  type SocketListener = (ev: { data?: string | ArrayBuffer }) => void;

  class FakeWebSocket implements WebSocketLike {
    static instances: FakeWebSocket[] = [];
    readyState = 0;
    readonly frames: Array<Record<string, unknown>> = [];
    private readonly listeners: Array<[SocketEvent, SocketListener]> = [];

    constructor() {
      FakeWebSocket.instances.push(this);
    }

    send(data: string): void {
      this.frames.push(JSON.parse(data) as Record<string, unknown>);
    }

    close(): void {
      this.readyState = 3;
    }

    addEventListener(type: SocketEvent, listener: SocketListener): void {
      this.listeners.push([type, listener]);
    }

    removeEventListener(): void {}

    emit(type: SocketEvent, frame?: Record<string, unknown>): void {
      const ev = frame ? { data: JSON.stringify(frame) } : {};
      for (const [name, listener] of [...this.listeners]) if (name === type) listener(ev);
    }

    subscribed(): unknown[] {
      return this.frames.filter((frame) => frame.type === 'subscribe').map((frame) => frame.channel);
    }
  }

  async function openLatest(): Promise<FakeWebSocket> {
    const socket = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
    await act(async () => {
      socket.emit('open');
      socket.emit('message', { type: 'connection_ack', connectionTimeoutMs: 5000 });
    });
    return socket;
  }

  it('keeps the session connected on a refused subscription, then re-subscribes both channels after a keep-alive timeout', async () => {
    const consoleSpies = (['log', 'info', 'warn', 'error', 'debug'] as const).map((method) =>
      vi.spyOn(console, method),
    );
    FakeWebSocket.instances = [];
    const healthyHandler = vi.fn();
    const refusedHandler = vi.fn();
    render(
      tree({
        transportFactory: (opts) =>
          createWebSocketTransport({ ...opts, WebSocketCtor: FakeWebSocket }),
      }),
    );
    act(() => {
      live.subscribe(['/orders/po-1'], healthyHandler);
      live.subscribe(['/ops/fallout'], refusedHandler);
    });
    const first = await openLatest();
    expect(first.subscribed()).toEqual(['/orders/po-1', '/ops/fallout']);

    const indicator = screen.getByTestId('live-indicator');
    expect(indicator).toHaveAttribute('data-state', 'connected');
    expect(screen.queryByTestId('live-stale-banner')).toBeNull();

    const refused = first.frames.find((frame) => frame.channel === '/ops/fallout');
    const healthy = first.frames.find((frame) => frame.channel === '/orders/po-1');
    await act(async () => {
      first.emit('message', { type: 'subscribe_error', id: refused?.id, errors: [] });
    });
    expect(live.connectionState).toBe('connected');
    expect(indicator).toHaveAttribute('data-state', 'connected');
    expect(screen.queryByTestId('live-stale-banner')).toBeNull();

    // No reconnect is scheduled while the socket stays open.
    await advance(1_000);
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(first.subscribed()).toEqual(['/orders/po-1', '/ops/fallout']);

    // The healthy channel still delivers; the refused channel's frames are ignored.
    await act(async () => {
      first.emit('message', {
        type: 'data',
        id: healthy?.id,
        event: [envelopeJson('evt-1')],
      });
      first.emit('message', {
        type: 'data',
        id: refused?.id,
        event: [envelopeJson('evt-2')],
      });
    });
    expect(healthyHandler).toHaveBeenCalledTimes(1);
    expect(refusedHandler).not.toHaveBeenCalled();

    // A keep-alive timeout is a genuine connection loss: reconnect and re-subscribe both once.
    await advance(4_000);
    expect(live.connectionState).toBe('disconnected');
    expect(indicator).toHaveAttribute('data-state', 'disconnected');
    await advance(1);
    const second = await openLatest();
    expect(second).not.toBe(first);
    expect(second.subscribed()).toEqual(['/orders/po-1', '/ops/fallout']);
    expect(second.frames.filter((frame) => frame.type === 'unsubscribe')).toEqual([]);
    expect(live.connectionState).toBe('connected');
    for (const spy of consoleSpies) expect(spy).not.toHaveBeenCalled();
  });

  it('opens no socket without an access token', async () => {
    FakeWebSocket.instances = [];
    const getAccessToken = vi.fn(() => null);
    render(
      tree({
        getAccessToken,
        reconnectDelaysMs: [1000],
        transportFactory: (opts) =>
          createWebSocketTransport({ ...opts, WebSocketCtor: FakeWebSocket }),
      }),
    );
    await advance(0);
    expect(getAccessToken).toHaveBeenCalledTimes(1);
    expect(live.connectionState).toBe('disconnected');
    await advance(1000);
    expect(getAccessToken).toHaveBeenCalledTimes(2);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });
});

describe('useLiveEvents', () => {
  it('throws outside the provider', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    expect(() => renderHook(() => useLiveEvents())).toThrow(/LiveEventsProvider/);
  });
});

describe('accessibility (axe)', () => {
  async function expectNoViolations(container: HTMLElement): Promise<void> {
    vi.useRealTimers();
    const results = await axe.run(container, {
      runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
    });
    expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
  }

  it('indicator and not-configured banner are axe-clean', async () => {
    const { container } = render(tree({ endpoint: null }));
    expect(screen.getByTestId('live-stale-banner')).toBeInTheDocument();
    await expectNoViolations(container);
  });

  it('indicator and disconnected banner are axe-clean', async () => {
    const { container } = render(tree({ enabled: false }));
    expect(screen.getByTestId('live-stale-banner')).toHaveAttribute('data-reason', 'disconnected');
    await expectNoViolations(container);
  });
});
