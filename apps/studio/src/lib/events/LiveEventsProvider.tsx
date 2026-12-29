/**
 * Studio live-events wrapper (design › UI › Shared live-events module / Studio
 * wrapper; LLD-D2/D3; threat-model S3, S4, I5).
 *
 * Wraps the shared ui-kit `LiveEventsProvider` — the provider that owns the
 * socket, reconnect/backoff, the bounded seen-id set and the subscription
 * registry (LLD-D8: a `subscribe_error` is subscription-scoped and keeps the
 * session connected). The wrapper connects only when a user is signed in,
 * applies the Studio invalidation map on every accepted event, and exposes the
 * Studio subscription surface:
 *
 *   subscribeOrder(orderId) → `/orders/{orderId}` (an invalid segment returns
 *   null from `orderChannel` and is skipped with no subscribe frame)
 *   subscribeFallout()      → `/ops/fallout`
 *
 * Studio has no follow-ups channel (unlike the Portal wrapper).
 */
import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  type ReactNode,
} from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  LiveEventsProvider as SharedLiveEventsProvider,
  OPS_FALLOUT_CHANNEL,
  orderChannel,
  useLiveEvents as useSharedLiveEvents,
  type ConnectionState,
  type EventsTransport,
  type LiveEvent,
  type Unsubscribe,
} from '@galaxy/ui-kit';
import { applyStudioEventToCache } from './invalidation';

export interface LiveEventsContextValue {
  connectionState: ConnectionState;
  lastEventAt: number | null;
  /** Subscribe to one order's channel while its view is open. */
  subscribeOrder: (orderId: string) => Unsubscribe;
  /** Subscribe to the global fallout channel while its view is open. */
  subscribeFallout: () => Unsubscribe;
  /** The active transport (null until configured/enabled). */
  transport: EventsTransport | null;
}

const LiveEventsContext = createContext<LiveEventsContextValue | null>(null);

export interface LiveEventsProviderProps {
  children: ReactNode;
  /** The signed-in caller's sub; null signs the live session down. */
  userId: string | null;
  /** AppSync Events real-time endpoint (`wss://…`); null when not configured. */
  endpoint: string | null;
  /** Returns the caller's in-memory JWT for the Lambda authorizer. */
  getAccessToken: () => string | null;
  /** Injectable transport for tests. */
  transportFactory?: (opts: {
    endpoint: string;
    getAccessToken: () => string | null;
  }) => EventsTransport;
}

export function LiveEventsProvider({
  children,
  userId,
  endpoint,
  getAccessToken,
  transportFactory,
}: LiveEventsProviderProps) {
  const queryClient = useQueryClient();
  const onEvent = useCallback(
    (event: LiveEvent) => applyStudioEventToCache(event, queryClient),
    [queryClient],
  );

  return (
    <SharedLiveEventsProvider
      endpoint={endpoint}
      enabled={Boolean(userId)}
      getAccessToken={getAccessToken}
      transportFactory={transportFactory}
      onEvent={onEvent}
    >
      <StudioLiveEventsContextBridge>{children}</StudioLiveEventsContextBridge>
    </SharedLiveEventsProvider>
  );
}

/** Reads the shared provider context (inside it) and exposes the Studio surface. */
function StudioLiveEventsContextBridge({ children }: { children: ReactNode }) {
  const { connectionState, lastEventAt, subscribe, transport } = useSharedLiveEvents();

  const subscribeOrder = useCallback(
    (orderId: string): Unsubscribe => {
      const path = orderChannel(orderId);
      if (path === null) return () => {};
      return subscribe([path]);
    },
    [subscribe],
  );

  const subscribeFallout = useCallback((): Unsubscribe => subscribe([OPS_FALLOUT_CHANNEL]), [subscribe]);

  const value = useMemo<LiveEventsContextValue>(
    () => ({ connectionState, lastEventAt, subscribeOrder, subscribeFallout, transport }),
    [connectionState, lastEventAt, subscribeOrder, subscribeFallout, transport],
  );

  return <LiveEventsContext.Provider value={value}>{children}</LiveEventsContext.Provider>;
}

export function useLiveEvents(): LiveEventsContextValue {
  const ctx = useContext(LiveEventsContext);
  if (!ctx) throw new Error('useLiveEvents must be used inside <LiveEventsProvider>');
  return ctx;
}
