/**
 * LiveEventsProvider — thin Portal wrapper over the shared ui-kit provider
 * (design D3 / LLD-D2; task 3.1):
 *
 * - renders `LiveEventsProvider` from `@galaxy/ui-kit` with the session
 *   enabled only while a user is signed in, the config-optional AppSync
 *   Events endpoint and the caller's in-memory Cognito JWT presented as an
 *   HTTP Bearer credential (`Bearer <jwt>`, red-flag m-3562; never an API
 *   key — threat-model S4, I5);
 * - applies the Portal cache-invalidation map once per accepted event:
 *   `applyEventToCache(event, queryClient, { userId, projectId })`, deriving
 *   `projectId` only from a `/projects/{valid segment}` channel path;
 * - keeps the delivered external API (`LiveEventsProvider` props,
 *   `useLiveEvents()` returning `{ connectionState, lastEventAt,
 *   subscribeProject, transport }`), registering `/users/{userId}/followups`
 *   for the session and `/projects/{projectId}` through `subscribeProject`
 *   (invalid segments produce no subscription and no subscribe frame).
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
  type ReactNode,
} from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  LiveEventsProvider as SharedLiveEventsProvider,
  projectChannel,
  useLiveEvents as useSharedLiveEvents,
  userChannel,
  type ConnectionState,
  type EventsTransport,
  type LiveEvent,
  type Unsubscribe,
} from '@galaxy/ui-kit';
import { applyEventToCache, type InvalidationContext } from './invalidation';
import { toBearerToken } from './transport';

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

type PortalInvalidationContext = InvalidationContext & { projectId: string | null };

/**
 * Derive the project id from a channel path list, accepting only an exact
 * `/projects/{valid segment}` path (the segment rule is the shared channel
 * builder's; non-project, malformed or wildcard paths yield null).
 */
export function projectIdFromPaths(paths: string[]): string | null {
  for (const path of paths) {
    if (!path.startsWith('/projects/')) continue;
    const candidate = path.slice('/projects/'.length);
    if (projectChannel(candidate) === path) return candidate;
  }
  return null;
}

export function LiveEventsProvider({
  children,
  userId,
  endpoint,
  getAccessToken,
  transportFactory,
}: LiveEventsProviderProps) {
  const queryClient = useQueryClient();
  const handleEvent = useCallback(
    (event: LiveEvent, meta: { paths: string[] }) => {
      const context: PortalInvalidationContext = {
        userId: userId ?? '',
        projectId: projectIdFromPaths(meta.paths),
      };
      applyEventToCache(event, queryClient, context);
    },
    [queryClient, userId],
  );

  return (
    <SharedLiveEventsProvider
      enabled={Boolean(userId)}
      endpoint={endpoint}
      getAccessToken={() => toBearerToken(getAccessToken())}
      transportFactory={transportFactory}
      onEvent={handleEvent}
    >
      <PortalLiveEventsScope userId={userId}>{children}</PortalLiveEventsScope>
    </SharedLiveEventsProvider>
  );
}

function PortalLiveEventsScope({ children, userId }: { children: ReactNode; userId: string | null }) {
  const shared = useSharedLiveEvents();
  const { subscribe } = shared;

  // The user's own follow-ups channel for the whole session; events flow to
  // the wrapper's onEvent (the cache map) without a duplicate handler.
  useEffect(() => {
    if (userId === null) return;
    const channel = userChannel(userId);
    if (channel === null) return;
    return subscribe([channel]);
  }, [subscribe, userId]);

  const subscribeProject = useCallback(
    (projectId: string): Unsubscribe => {
      const channel = projectChannel(projectId);
      if (channel === null) return () => {};
      return subscribe([channel]);
    },
    [subscribe],
  );

  const value = useMemo<LiveEventsContextValue>(
    () => ({
      connectionState: shared.connectionState,
      lastEventAt: shared.lastEventAt,
      subscribeProject,
      transport: shared.transport,
    }),
    [shared.connectionState, shared.lastEventAt, shared.transport, subscribeProject],
  );

  return <LiveEventsContext.Provider value={value}>{children}</LiveEventsContext.Provider>;
}

export function useLiveEvents(): LiveEventsContextValue {
  const ctx = useContext(LiveEventsContext);
  if (!ctx) throw new Error('useLiveEvents must be used inside <LiveEventsProvider>');
  return ctx;
}
