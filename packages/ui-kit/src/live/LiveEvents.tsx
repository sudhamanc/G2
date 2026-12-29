/**
 * Generic live-events provider, live indicator and stale banner (design › UI ›
 * Shared live-events module, LLD-D2/D3; threat-model S3, S4, D1, I5, §6).
 *
 * The provider owns the connection, reconnect backoff, the subscription
 * registry and per-session dedupe. It is TMF-agnostic: each app supplies
 * `onEvent` to map events to its own query keys, and polls at most every 30 s
 * whether or not the live connection is up.
 */
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { SeenEventIds } from './cache';
import { createWebSocketTransport } from './transport';
import type { ConnectionState, EventsTransport, LiveEvent, Unsubscribe } from './types';

const RECONNECT_BASE_MS = 1000;
const RECONNECT_MAX_MS = 30_000;
const RECONNECT_JITTER = 0.2;

export interface LiveEventsContextValue {
  connectionState: ConnectionState;
  /** False when no live endpoint is configured for this deployment. */
  configured: boolean;
  /** Epoch milliseconds of the last accepted (non-duplicate) event. */
  lastEventAt: number | null;
  /**
   * Subscribe to channel paths. The subscription may be made before the socket
   * connects and survives reconnects until the returned function is called.
   */
  subscribe: (paths: string[], handler?: (event: LiveEvent) => void) => Unsubscribe;
  /** The active transport; null when not configured or not enabled. */
  transport: EventsTransport | null;
}

const LiveEventsContext = createContext<LiveEventsContextValue | null>(null);

export interface LiveEventsProviderProps {
  children: ReactNode;
  /** AppSync Events real-time endpoint (`wss://…`); null when not configured. */
  endpoint: string | null;
  /** Returns the caller's in-memory JWT for the Lambda authorizer. */
  getAccessToken: () => string | null;
  /** True while a user is signed in; false disconnects the session. */
  enabled: boolean;
  /** Injectable transport for tests. */
  transportFactory?: (opts: {
    endpoint: string;
    getAccessToken: () => string | null;
  }) => EventsTransport;
  /** Called once per accepted event, before the subscription's own handler. */
  onEvent?: (event: LiveEvent, meta: { paths: string[] }) => void;
  /** Exact reconnect delays for tests; the last one repeats. */
  reconnectDelaysMs?: number[];
  /** Maximum remembered event ids per session (default 500). */
  seenLimit?: number;
}

interface Subscription {
  paths: string[];
  handler?: (event: LiveEvent) => void;
}

interface Session {
  /** Open the channel on the transport when connected and not already open. */
  openChannel: (path: string) => void;
  closeChannel: (path: string) => void;
}

function reconnectDelay(attempt: number, injected: number[] | undefined): number {
  if (injected !== undefined && injected.length > 0) {
    return injected[Math.min(attempt, injected.length - 1)];
  }
  const base = Math.min(RECONNECT_BASE_MS * 2 ** attempt, RECONNECT_MAX_MS);
  return Math.round(base * (1 + RECONNECT_JITTER * (2 * Math.random() - 1)));
}

export function LiveEventsProvider(props: LiveEventsProviderProps) {
  const { children, endpoint, enabled } = props;
  const [connectionState, setConnectionState] = useState<ConnectionState>('disconnected');
  const [lastEventAt, setLastEventAt] = useState<number | null>(null);
  const [transport, setTransport] = useState<EventsTransport | null>(null);

  // Callers pass inline callbacks, so the session reads the latest props here
  // instead of reconnecting whenever a function identity changes.
  const latestProps = useRef(props);
  useEffect(() => {
    latestProps.current = props;
  });

  const subscriptions = useRef(new Set<Subscription>());
  const session = useRef<Session | null>(null);

  useEffect(() => {
    if (!endpoint || !enabled) return;

    const options = {
      endpoint,
      getAccessToken: () => latestProps.current.getAccessToken(),
    };
    const activeTransport = (latestProps.current.transportFactory ?? createWebSocketTransport)(
      options,
    );
    const seen = new SeenEventIds(latestProps.current.seenLimit);
    // The transport keeps one handler per channel, so subscriptions that share
    // a channel share one transport subscription.
    const openChannels = new Map<string, Unsubscribe>();
    let connected = false;
    let attempt = 0;
    // Identifies the current connect() call; results of older calls are ignored.
    let connectId = 0;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

    function deliver(path: string, event: LiveEvent): void {
      if (event.id) {
        if (seen.has(event.id)) return;
        seen.add(event.id);
      }
      const targets = [...subscriptions.current].filter((entry) => entry.paths.includes(path));
      const paths = [...new Set(targets.flatMap((entry) => entry.paths))];
      setLastEventAt(Date.now());
      latestProps.current.onEvent?.(event, { paths });
      for (const target of targets) target.handler?.(event);
    }

    function openChannel(path: string): void {
      if (!connected || openChannels.has(path)) return;
      openChannels.set(
        path,
        activeTransport.subscribe([path], (event) => deliver(path, event)),
      );
    }

    function closeChannel(path: string): void {
      openChannels.get(path)?.();
      openChannels.delete(path);
    }

    function handleConnected(): void {
      if (connected) return;
      connected = true;
      attempt = 0;
      setConnectionState('connected');
      for (const entry of subscriptions.current) entry.paths.forEach(openChannel);
    }

    function handleDisconnected(): void {
      connected = false;
      connectId += 1;
      setConnectionState('disconnected');
      // The socket is gone, so this only releases transport-side registrations.
      [...openChannels.keys()].forEach(closeChannel);
      if (reconnectTimer !== null) return;
      const delay = reconnectDelay(attempt, latestProps.current.reconnectDelaysMs);
      attempt += 1;
      reconnectTimer = setTimeout(() => {
        reconnectTimer = null;
        void connect();
      }, delay);
    }

    async function connect(): Promise<void> {
      connectId += 1;
      const id = connectId;
      setConnectionState('connecting');
      try {
        await activeTransport.connect();
        if (id === connectId) handleConnected();
      } catch {
        // The error is not logged: the banner reports the state (threat-model I5).
        if (id === connectId) handleDisconnected();
      }
    }

    const stopListening = activeTransport.onStateChange?.((state) => {
      if (state === 'connected') handleConnected();
      else if (state === 'disconnected') handleDisconnected();
    });
    session.current = { openChannel, closeChannel };
    setTransport(activeTransport);
    void connect();

    return () => {
      session.current = null;
      connectId += 1;
      if (reconnectTimer !== null) clearTimeout(reconnectTimer);
      stopListening?.();
      activeTransport.disconnect();
      setTransport(null);
      setConnectionState('disconnected');
    };
  }, [endpoint, enabled]);

  const subscribe = useCallback(
    (paths: string[], handler?: (event: LiveEvent) => void): Unsubscribe => {
      const entry: Subscription = { paths: [...paths], handler };
      subscriptions.current.add(entry);
      for (const path of entry.paths) session.current?.openChannel(path);
      return () => {
        if (!subscriptions.current.delete(entry)) return;
        for (const path of entry.paths) {
          const shared = [...subscriptions.current].some((other) => other.paths.includes(path));
          if (!shared) session.current?.closeChannel(path);
        }
      };
    },
    [],
  );

  const configured = Boolean(endpoint);
  const value = useMemo<LiveEventsContextValue>(
    () => ({ connectionState, configured, lastEventAt, subscribe, transport }),
    [connectionState, configured, lastEventAt, subscribe, transport],
  );

  return <LiveEventsContext.Provider value={value}>{children}</LiveEventsContext.Provider>;
}

export function useLiveEvents(): LiveEventsContextValue {
  const context = useContext(LiveEventsContext);
  if (context === null) {
    throw new Error('useLiveEvents must be used inside <LiveEventsProvider>');
  }
  return context;
}

const INDICATOR_TEXT: Record<ConnectionState, string> = {
  connected: 'Live',
  connecting: 'Connecting…',
  disconnected: 'Offline — polling every 30 s',
};

export function LiveIndicator() {
  const { connectionState } = useLiveEvents();
  return (
    <span
      data-testid="live-indicator"
      data-state={connectionState}
      aria-live="polite"
      className="inline-flex items-center gap-1.5 text-xs text-muted-foreground"
    >
      <span
        aria-hidden="true"
        className={`inline-block h-2 w-2 rounded-full ${connectionState === 'connected' ? 'bg-success' : 'bg-jeopardy'}`}
      />
      {INDICATOR_TEXT[connectionState]}
    </span>
  );
}

/** Shown whenever the session is not live, including from the first render. */
export function StaleBanner() {
  const { connectionState, configured } = useLiveEvents();
  if (connectionState === 'connected') return null;
  return (
    <div
      data-testid="live-stale-banner"
      data-reason={configured ? 'disconnected' : 'not-configured'}
      role="status"
      className="rounded-md border border-jeopardy/40 bg-jeopardy-bg px-4 py-2 text-sm text-foreground"
    >
      {configured
        ? 'Live updates are interrupted — data may be up to 30 seconds stale. Reconnecting…'
        : 'Live updates are not configured — data refreshes at most every 30 seconds.'}
    </div>
  );
}
