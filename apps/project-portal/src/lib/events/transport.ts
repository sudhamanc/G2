/**
 * AppSync Events live-update transport (task 10.6; threat-model TM-1).
 *
 * Security invariant: the shared AppSync Events API key is PUBLISH-SIDE
 * (the Lambda bridge) only and is NEVER embedded in the frontend or accepted
 * from a browser. Every browser subscription goes through the AppSync Events
 * **Lambda authorizer**, which requires a valid Cognito JWT on the connection:
 * `/users/{userId}/*` enforces token `sub` == path `{userId}`;
 * `/projects/{projectId}` enforces the subscriber's assigned-customer coverage
 * (PGM union; admins pass). This module therefore passes the caller's JWT to
 * the authorizer on connect and never reads any API key.
 *
 * The wire protocol is the graphql-ws family AppSync Events speaks:
 * `connection_init` (carrying the JWT for the authorizer) → `subscribe` →
 * `data` frames. The transport is injectable so unit tests run against a fake.
 */

export type ConnectionState = 'connecting' | 'connected' | 'disconnected';

export interface LiveEvent {
  /** CloudEvents type, e.g. `galaxy.project-management.CustomerProjectAssignmentChangeEvent`. */
  type: string;
  /** CloudEvents subject (project id / task id / checklist id). */
  subject?: string;
  /** Event payload (`data.event` per the AsyncAPI contract). */
  data?: Record<string, unknown>;
}

export type Unsubscribe = () => void;

export interface EventsTransport {
  connect(): Promise<void>;
  /** Subscribe to channel paths; returns an unsubscribe function. */
  subscribe(paths: string[], onEvent: (event: LiveEvent) => void): Unsubscribe;
  disconnect(): void;
  state(): ConnectionState;
}

export interface WebSocketTransportOptions {
  /** AppSync Events WebSocket endpoint (wss://…). */
  endpoint: string;
  /** The caller's in-memory Cognito JWT — handed to the Lambda authorizer. */
  getAccessToken: () => string | null;
  /** Injectable for tests. */
  WebSocketCtor?: new (url: string, protocols?: string | string[]) => WebSocketLike;
}

/** Minimal WebSocket surface this module uses (jsdom-safe). */
export interface WebSocketLike {
  send(data: string): void;
  close(): void;
  addEventListener(type: 'open' | 'message' | 'close' | 'error', listener: (ev: { data?: string | ArrayBuffer }) => void): void;
  removeEventListener(type: 'open' | 'message' | 'close' | 'error', listener: (ev: { data?: string | ArrayBuffer }) => void): void;
  readyState: number;
}

const SUBSCRIPTION_QUERY = `subscription GalaxyPortalEvents($paths: [String!]!) {
  events(topics: $paths) {
    events {
      type
      subject
      data
    }
  }
}`;

/**
 * Default transport: one WebSocket per session, JWT in the `connection_init`
 * payload (the Lambda authorizer verifies it; an invalid/expired/tampered
 * token refuses the connection — no anonymous subscribe).
 */
export function createWebSocketTransport(opts: WebSocketTransportOptions): EventsTransport {
  const Ctor = opts.WebSocketCtor ?? (globalThis.WebSocket as unknown as new (url: string, protocols?: string | string[]) => WebSocketLike);
  let socket: WebSocketLike | null = null;
  let currentState: ConnectionState = 'disconnected';
  let nextId = 1;
  const subscribers = new Map<string, (event: LiveEvent) => void>();
  const pathSubscriptions = new Map<string, Set<string>>();

  function ensureConnected(): Promise<void> {
    if (socket && currentState === 'connected') return Promise.resolve();
    if (socket && currentState === 'connecting') {
      return new Promise((resolve, reject) => {
        const timer = setInterval(() => {
          if (currentState === 'connected') { clearInterval(timer); resolve(); }
          if (currentState === 'disconnected') { clearInterval(timer); reject(new Error('Events connection failed')); }
        }, 50);
      });
    }
    currentState = 'connecting';
    return new Promise((resolve, reject) => {
      const ws = new Ctor(opts.endpoint);
      socket = ws;
      ws.addEventListener('open', () => {
        currentState = 'connected';
        // The caller's JWT goes to the AppSync Events Lambda authorizer here —
        // never a shared API key (TM-1).
        ws.send(JSON.stringify({ type: 'connection_init', payload: { token: opts.getAccessToken() ?? '' } }));
        resolve();
      });
      ws.addEventListener('message', (ev) => {
        try {
          const frame = JSON.parse(String(ev.data)) as {
            type?: string;
            id?: string;
            payload?: { data?: { events?: { events?: LiveEvent[] } } };
          };
          if (frame.type === 'data' && frame.id) {
            const handler = subscribers.get(frame.id);
            const events = frame.payload?.data?.events?.events;
            if (handler && Array.isArray(events)) {
              for (const e of events) handler(e);
            }
          }
        } catch {
          // Malformed frame — ignore; the fallback poll covers liveness.
        }
      });
      ws.addEventListener('close', () => {
        currentState = 'disconnected';
        socket = null;
      });
      ws.addEventListener('error', () => {
        if (currentState === 'connecting') {
          currentState = 'disconnected';
          reject(new Error('Events connection refused'));
        }
      });
    });
  }

  return {
    state: () => currentState,
    async connect() {
      await ensureConnected();
    },
    subscribe(paths: string[], onEvent: (event: LiveEvent) => void): Unsubscribe {
      const id = String(nextId++);
      subscribers.set(id, onEvent);
      for (const p of paths) {
        if (!pathSubscriptions.has(p)) pathSubscriptions.set(p, new Set());
        pathSubscriptions.get(p)!.add(id);
      }
      void ensureConnected().then(() => {
        socket?.send(JSON.stringify({ type: 'subscribe', id, payload: { query: SUBSCRIPTION_QUERY, variables: { paths } } }));
      });
      return () => {
        subscribers.delete(id);
        for (const p of paths) {
          const set = pathSubscriptions.get(p);
          if (set) {
            set.delete(id);
            if (set.size === 0) pathSubscriptions.delete(p);
          }
        }
      };
    },
    disconnect() {
      socket?.close();
      socket = null;
      currentState = 'disconnected';
    },
  };
}