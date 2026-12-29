/**
 * AppSync Events Event API WebSocket transport (design LLD-D1; threat-model
 * S3, S4, S6, I3, I5, I7, §6).
 *
 * Wire protocol (current AWS AppSync Events Event API, verified 2026-12-26):
 * - wss-only real-time endpoint; the HTTP `host` is derived by replacing
 *   `appsync-realtime-api` with `appsync-api` in the real-time URL;
 * - connect subprotocols: `aws-appsync-event-ws` and
 *   `header-<base64url(JSON.stringify({ host, Authorization: token }))>`;
 * - `connection_init` (no payload) → `connection_ack{connectionTimeoutMs}`;
 * - `ka` keep-alives; the socket is closed when none arrives within
 *   `connectionTimeoutMs`;
 * - `subscribe{type, id, channel, authorization:{host, Authorization}}` →
 *   `subscribe_success` / `subscribe_error` (LLD-D8: a refused subscription is
 *   removed without closing the socket or leaving `connected`);
 * - `unsubscribe{type, id}`;
 * - `data{type, id, event}` carrying CloudEvents envelopes either in the
 *   documented `[jsonString, ...]` array or, as observed live (DEPLOY-10), as
 *   a single JSON string; every form is normalized and mapped to the additive
 *   `LiveEvent`.
 *
 * Security invariants: no socket opens without an access token, only `wss://`
 * endpoints are accepted, the caller's JWT is the only credential used (never
 * an API key), and no frame, header, token or Authorization value is logged.
 */
import type {
  ConnectionState,
  EventsTransport,
  LiveEvent,
  Unsubscribe,
  WebSocketLike,
  WebSocketTransportOptions,
} from './types';

const EVENT_SUBPROTOCOL = 'aws-appsync-event-ws';
const DEFAULT_CONNECTION_TIMEOUT_MS = 300_000;

function isWssEndpoint(endpoint: string): boolean {
  try {
    const url = new URL(endpoint);
    return url.protocol === 'wss:';
  } catch {
    return false;
  }
}

function deriveHttpHost(endpoint: string): string {
  const url = new URL(endpoint);
  return url.host.replace('appsync-realtime-api', 'appsync-api');
}

function base64UrlEncode(text: string): string {
  const base64 = btoa(text);
  return base64.replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function authorizationSubprotocol(host: string, token: string): string {
  const authorization = JSON.stringify({ host, Authorization: token });
  return `header-${base64UrlEncode(authorization)}`;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null ? (value as Record<string, unknown>) : null;
}

/** Maximum nested JSON-string decode layers accepted for a data frame's `event` field. */
const MAX_EVENT_STRING_DECODE_DEPTH = 4;

/**
 * Collect CloudEvents envelope candidates from a `data` frame's `event` field.
 *
 * The documented AppSync Events data message sends `event` as an array of JSON
 * strings, while a live probe observed a single JSON string holding one
 * envelope (DEPLOY-10). Both forms — and, defensively, already-decoded envelope
 * objects or arrays of objects — are accepted. Non-JSON strings, primitives and
 * the empty array yield no candidates.
 */
function collectEventEnvelopes(value: unknown, depth: number, out: unknown[]): void {
  if (typeof value === 'string') {
    if (depth >= MAX_EVENT_STRING_DECODE_DEPTH) return;
    let parsed: unknown;
    try {
      parsed = JSON.parse(value);
    } catch {
      return;
    }
    collectEventEnvelopes(parsed, depth + 1, out);
    return;
  }
  if (Array.isArray(value)) {
    for (const item of value) collectEventEnvelopes(item, depth, out);
    return;
  }
  if (typeof value === 'object' && value !== null) {
    out.push(value);
  }
}

/**
 * Map a CloudEvents envelope to the additive `LiveEvent`:
 * `{ id, type, subject, data: envelope.data.event, correlationId, orderId }`.
 */
function mapEnvelope(value: unknown): LiveEvent | null {
  const envelope = asRecord(value);
  if (!envelope) return null;
  const type = envelope.type;
  if (typeof type !== 'string' || type.length === 0) return null;

  const event: LiveEvent = { type };
  if (typeof envelope.id === 'string') event.id = envelope.id;
  if (typeof envelope.subject === 'string') event.subject = envelope.subject;

  const body = asRecord(envelope.data);
  const payload = body?.event;
  if (typeof payload === 'object' && payload !== null && !Array.isArray(payload)) {
    event.data = payload as Record<string, unknown>;
  }

  if (typeof envelope.correlationid === 'string') event.correlationId = envelope.correlationid;
  if (typeof envelope.orderid === 'string') event.orderId = envelope.orderid;
  return event;
}

interface SubscriptionEntry {
  id: string;
  channel: string;
  handler: (event: LiveEvent) => void;
  /** Connection sequence on which the subscribe frame was last sent; -1 when never sent. */
  sentConnectionSeq: number;
}

export function createWebSocketTransport(opts: WebSocketTransportOptions): EventsTransport {
  const listeners = new Set<(state: ConnectionState) => void>();
  const subscriptions = new Map<string, SubscriptionEntry>();

  let currentState: ConnectionState = 'disconnected';
  let socket: WebSocketLike | null = null;
  let pendingConnect: Promise<void> | null = null;
  let resolveConnect: (() => void) | null = null;
  let rejectConnect: ((reason?: unknown) => void) | null = null;
  let httpHost: string | null = null;
  let connectionToken: string | null = null;
  let connectionSeq = 0;
  let nextSubscriptionNumber = 0;
  let keepAliveTimeoutMs = DEFAULT_CONNECTION_TIMEOUT_MS;
  let keepAliveTimer: ReturnType<typeof setTimeout> | null = null;
  let ackTimer: ReturnType<typeof setTimeout> | null = null;

  function setState(next: ConnectionState): void {
    if (next === currentState) return;
    currentState = next;
    for (const listener of Array.from(listeners)) {
      try {
        listener(next);
      } catch {
        // A listener error must not break the transport.
      }
    }
  }

  function clearTimer(timer: ReturnType<typeof setTimeout> | null): null {
    if (timer !== null) clearTimeout(timer);
    return null;
  }

  function clearConnectionTimers(): void {
    ackTimer = clearTimer(ackTimer);
    keepAliveTimer = clearTimer(keepAliveTimer);
  }

  function startKeepAliveWatchdog(): void {
    keepAliveTimer = clearTimer(keepAliveTimer);
    keepAliveTimer = setTimeout(() => {
      keepAliveTimer = null;
      if (socket !== null) {
        handleConnectionLost(socket, 'Events keep-alive timeout');
      }
    }, keepAliveTimeoutMs);
  }

  function sendFrame(ws: WebSocketLike | null, frame: Record<string, unknown>): void {
    if (ws === null) return;
    try {
      ws.send(JSON.stringify(frame));
    } catch {
      // Send failures surface through the socket's close/error events.
    }
  }

  function sendSubscribeFrame(
    ws: WebSocketLike,
    entry: SubscriptionEntry,
    host: string,
    token: string,
  ): void {
    sendFrame(ws, {
      type: 'subscribe',
      id: entry.id,
      channel: entry.channel,
      authorization: { host, Authorization: token },
    });
  }

  function findSubscriptionByChannel(channel: string): SubscriptionEntry | null {
    for (const entry of subscriptions.values()) {
      if (entry.channel === channel) return entry;
    }
    return null;
  }

  function rejectPendingConnect(reason: string): void {
    const reject = rejectConnect;
    resolveConnect = null;
    rejectConnect = null;
    pendingConnect = null;
    if (reject !== null) reject(new Error(reason));
  }

  function resolvePendingConnect(): void {
    const resolve = resolveConnect;
    resolveConnect = null;
    rejectConnect = null;
    pendingConnect = null;
    if (resolve !== null) resolve();
  }

  function handleConnectionLost(ws: WebSocketLike, reason: string): void {
    if (ws !== socket) return;
    clearConnectionTimers();
    socket = null;
    rejectPendingConnect(reason);
    setState('disconnected');
    try {
      ws.close();
    } catch {
      // Closing a failed socket is best-effort.
    }
  }

  function attachSocket(ws: WebSocketLike): void {
    ws.addEventListener('open', () => {
      if (ws !== socket) return;
      ackTimer = setTimeout(() => {
        ackTimer = null;
        if (ws === socket) {
          handleConnectionLost(ws, 'Events connection acknowledgement timeout');
        }
      }, DEFAULT_CONNECTION_TIMEOUT_MS);
      // `connection_init` has no payload: the JWT is presented only in the
      // WebSocket subprotocol header and the subscribe authorization object.
      sendFrame(ws, { type: 'connection_init' });
    });

    ws.addEventListener('message', (ev) => {
      if (ws !== socket) return;
      const raw = typeof ev.data === 'string' ? ev.data : null;
      if (raw === null) return;
      let parsed: unknown;
      try {
        parsed = JSON.parse(raw);
      } catch {
        return;
      }
      const frame = asRecord(parsed);
      if (!frame) return;
      const frameType = frame.type;
      if (typeof frameType !== 'string') return;

      switch (frameType) {
        case 'connection_ack': {
          if (currentState !== 'connecting') break;
          ackTimer = clearTimer(ackTimer);
          keepAliveTimeoutMs =
            typeof frame.connectionTimeoutMs === 'number' && frame.connectionTimeoutMs > 0
              ? frame.connectionTimeoutMs
              : DEFAULT_CONNECTION_TIMEOUT_MS;
          connectionSeq += 1;
          if (httpHost !== null && connectionToken !== null) {
            for (const entry of subscriptions.values()) {
              sendSubscribeFrame(ws, entry, httpHost, connectionToken);
              entry.sentConnectionSeq = connectionSeq;
            }
          }
          startKeepAliveWatchdog();
          resolvePendingConnect();
          setState('connected');
          break;
        }
        case 'ka': {
          if (currentState === 'connected') startKeepAliveWatchdog();
          break;
        }
        case 'subscribe_success':
          break;
        case 'subscribe_error': {
          // Subscription-scoped (LLD-D8): remove only the refused subscription
          // id; the socket stays open and the session stays connected.
          const id = typeof frame.id === 'string' ? frame.id : null;
          if (id !== null) subscriptions.delete(id);
          break;
        }
        case 'data': {
          const id = typeof frame.id === 'string' ? frame.id : null;
          const entry = id === null ? undefined : subscriptions.get(id);
          if (entry === undefined) break;
          const envelopes: unknown[] = [];
          collectEventEnvelopes(frame.event, 0, envelopes);
          const handler = entry.handler;
          for (const envelope of envelopes) {
            const liveEvent = mapEnvelope(envelope);
            if (liveEvent === null) continue;
            try {
              handler(liveEvent);
            } catch {
              // A handler error must not break the transport.
            }
          }
          break;
        }
        case 'broadcast_error':
        case 'connection_error':
          handleConnectionLost(ws, 'Events connection lost');
          break;
        default:
          break;
      }
    });

    ws.addEventListener('close', () => {
      if (ws !== socket) return;
      clearConnectionTimers();
      socket = null;
      rejectPendingConnect('Events connection closed');
      setState('disconnected');
    });

    ws.addEventListener('error', () => {
      handleConnectionLost(ws, 'Events connection error');
    });
  }

  async function connect(): Promise<void> {
    if (currentState === 'connected' && socket !== null) return;
    if (currentState === 'connecting' && pendingConnect !== null) return pendingConnect;

    if (!isWssEndpoint(opts.endpoint)) {
      throw new Error('AppSync Events endpoint must use wss://');
    }
    const token = opts.getAccessToken();
    if (token === null || token.length === 0) {
      throw new Error('Cannot open AppSync Events socket without an access token');
    }

    const host = deriveHttpHost(opts.endpoint);
    const Ctor =
      opts.WebSocketCtor ??
      (globalThis.WebSocket as unknown as new (
        url: string,
        protocols?: string | string[],
      ) => WebSocketLike);

    setState('connecting');
    httpHost = host;
    connectionToken = token;

    let ws: WebSocketLike;
    try {
      ws = new Ctor(opts.endpoint, [EVENT_SUBPROTOCOL, authorizationSubprotocol(host, token)]);
    } catch {
      setState('disconnected');
      throw new Error('Could not open the AppSync Events socket');
    }

    socket = ws;
    pendingConnect = new Promise<void>((resolve, reject) => {
      resolveConnect = resolve;
      rejectConnect = reject;
    });
    attachSocket(ws);
    return pendingConnect;
  }

  function subscribe(paths: string[], onEvent: (event: LiveEvent) => void): Unsubscribe {
    const channels = Array.from(new Set(paths));
    const ids: string[] = [];

    for (const channel of channels) {
      let entry = findSubscriptionByChannel(channel);
      if (entry === null) {
        nextSubscriptionNumber += 1;
        entry = {
          id: `sub${nextSubscriptionNumber}`,
          channel,
          handler: onEvent,
          sentConnectionSeq: -1,
        };
        subscriptions.set(entry.id, entry);
      } else {
        // Re-subscribing an active channel (provider reconnect re-registration)
        // replaces the handler without emitting a duplicate frame.
        entry.handler = onEvent;
      }
      ids.push(entry.id);

      if (
        currentState === 'connected' &&
        socket !== null &&
        httpHost !== null &&
        connectionToken !== null &&
        entry.sentConnectionSeq !== connectionSeq
      ) {
        sendSubscribeFrame(socket, entry, httpHost, connectionToken);
        entry.sentConnectionSeq = connectionSeq;
      }
    }

    return () => {
      for (const id of ids) {
        const entry = subscriptions.get(id);
        if (entry === undefined) continue;
        subscriptions.delete(id);
        if (
          currentState === 'connected' &&
          socket !== null &&
          entry.sentConnectionSeq === connectionSeq
        ) {
          sendFrame(socket, { type: 'unsubscribe', id: entry.id });
        }
      }
    };
  }

  function disconnect(): void {
    const ws = socket;
    if (ws !== null && currentState === 'connected') {
      for (const entry of Array.from(subscriptions.values())) {
        if (entry.sentConnectionSeq === connectionSeq) {
          sendFrame(ws, { type: 'unsubscribe', id: entry.id });
        }
      }
    }

    clearConnectionTimers();
    socket = null;
    httpHost = null;
    connectionToken = null;
    subscriptions.clear();
    connectionSeq = 0;
    rejectPendingConnect('Events transport disconnected');
    setState('disconnected');
    if (ws !== null) {
      try {
        ws.close();
      } catch {
        // Closing a socket is best-effort.
      }
    }
  }

  function onStateChange(listener: (state: ConnectionState) => void): Unsubscribe {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  }

  return {
    connect,
    subscribe,
    disconnect,
    state: () => currentState,
    onStateChange,
  };
}
