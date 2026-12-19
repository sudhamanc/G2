/**
 * LiveEventsProvider — owns the AppSync Events session for the signed-in
 * user (task 10.6):
 *
 * - connects through the AppSync Events **Lambda authorizer** with the
 *   caller's Cognito JWT (never a shared API key — TM-1);
 * - subscribes the user's own `/users/{userId}/followups` channel for the
 *   whole session;
 * - exposes `subscribeProject(projectId)` for views that open a project
 *   (`/projects/{projectId}` — the delivered channel, now carrying the three
 *   new event types);
 * - applies the design's cache-invalidation map on every event;
 * - exposes connection state for the live indicator + stale banner.
 *
 * Liveness is NOT event-only (build note O-1): every workspace query also
 * carries the ≤30 s fallback poll (`FALLBACK_POLL_MS`), so third-party queue
 * removals for rows the viewer cannot receive events for still converge.
 */
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  createWebSocketTransport,
  type ConnectionState,
  type EventsTransport,
  type Unsubscribe,
} from './transport';
import { applyEventToCache } from './invalidation';

export interface LiveEventsContextValue {
  connectionState: ConnectionState;
  lastEventAt: number | null;
  /** Subscribe to a project channel while a view is open. */
  subscribeProject: (projectId: string) => Unsubscribe;
  /** The active transport (null until configured/connected). */
  transport: EventsTransport | null;
}

const LiveEventsContext = createContext<LiveEventsContextValue | null>(null);

export interface LiveEventsProviderProps {
  children: ReactNode;
  /** The signed-in caller's sub; null signs the session down. */
  userId: string | null;
  /** AppSync Events WebSocket endpoint (wss://…). */
  endpoint: string | null;
  /** Returns the caller's in-memory JWT for the authorizer. */
  getAccessToken: () => string | null;
  /** Injectable transport for tests. */
  transportFactory?: (opts: { endpoint: string; getAccessToken: () => string | null }) => EventsTransport;
}

export function LiveEventsProvider({ children, userId, endpoint, getAccessToken, transportFactory }: LiveEventsProviderProps) {
  const queryClient = useQueryClient();
  const [connectionState, setConnectionState] = useState<ConnectionState>('disconnected');
  const [lastEventAt, setLastEventAt] = useState<number | null>(null);

  const transport = useMemo(() => {
    if (!endpoint) return null;
    const factory = transportFactory ?? ((opts) => createWebSocketTransport(opts));
    return factory({ endpoint, getAccessToken });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [endpoint]);

  useEffect(() => {
    if (!transport || !userId) {
      setConnectionState('disconnected');
      return;
    }
    let active = true;
    let followupsUnsub: Unsubscribe | null = null;
    void (async () => {
      try {
        await transport.connect();
        if (!active) return;
        setConnectionState('connected');
        followupsUnsub = transport.subscribe([`/users/${userId}/followups`], (event) => {
          setLastEventAt(Date.now());
          applyEventToCache(event, queryClient, { userId });
        });
      } catch {
        if (active) setConnectionState('disconnected');
      }
    })();
    return () => {
      active = false;
      followupsUnsub?.();
      transport.disconnect();
      setConnectionState('disconnected');
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [transport, userId]);

  const subscribeProject = useCallback(
    (projectId: string): Unsubscribe => {
      if (!transport) return () => {};
      return transport.subscribe([`/projects/${projectId}`], (event) => {
        setLastEventAt(Date.now());
        applyEventToCache(event, queryClient, { userId: userId ?? '' });
      });
    },
    [transport, queryClient, userId],
  );

  const value = useMemo<LiveEventsContextValue>(
    () => ({ connectionState, lastEventAt, subscribeProject, transport }),
    [connectionState, lastEventAt, subscribeProject, transport],
  );

  return <LiveEventsContext.Provider value={value}>{children}</LiveEventsContext.Provider>;
}

export function useLiveEvents(): LiveEventsContextValue {
  const ctx = useContext(LiveEventsContext);
  if (!ctx) throw new Error('useLiveEvents must be used inside <LiveEventsProvider>');
  return ctx;
}