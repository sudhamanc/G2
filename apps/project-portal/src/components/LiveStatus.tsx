/**
 * LiveIndicator + StaleBanner — live-update affordances (galaxy-ui skill:
 * "Show a 'live' indicator and a stale banner on disconnect"). The fallback
 * poll (≤30 s, never faster) keeps views converging while disconnected.
 */
import { useLiveEvents } from '@/lib/events/LiveEventsProvider';

export function LiveIndicator() {
  const { connectionState } = useLiveEvents();
  const connected = connectionState === 'connected';
  return (
    <span
      data-testid="live-indicator"
      data-state={connectionState}
      className="inline-flex items-center gap-1.5 text-xs text-muted-foreground"
      aria-live="polite"
    >
      <span
        aria-hidden="true"
        className={`inline-block h-2 w-2 rounded-full ${connected ? 'bg-success' : 'bg-jeopardy'}`}
      />
      {connected ? 'Live' : connectionState === 'connecting' ? 'Connecting…' : 'Offline — polling every 30 s'}
    </span>
  );
}

export function StaleBanner() {
  const { connectionState } = useLiveEvents();
  if (connectionState === 'connected') return null;
  return (
    <div
      data-testid="live-stale-banner"
      role="status"
      className="rounded-md border border-jeopardy/40 bg-jeopardy-bg px-4 py-2 text-sm text-foreground"
    >
      Live updates are interrupted — data may be up to 30 seconds stale. Reconnecting…
    </div>
  );
}