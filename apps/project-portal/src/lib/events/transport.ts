/**
 * Re-export shim for the shared live-events transport (design D3 / LLD-D1;
 * task 3.1). The AppSync Events Event API wire codec lives once in
 * `@galaxy/ui-kit`; this module keeps the Portal's existing import path
 * resolving with no local codec and no API key material (threat-model S4, I5).
 *
 * Security invariant carried by the shared module: the shared AppSync Events
 * API key is publish-side (bridge Lambda) only; the browser presents only the
 * caller's in-memory Cognito JWT to the AppSync Events Lambda authorizer.
 */
export {
  createWebSocketTransport,
  type ConnectionState,
  type EventsTransport,
  type LiveEvent,
  type Unsubscribe,
  type WebSocketLike,
  type WebSocketTransportOptions,
} from '@galaxy/ui-kit';
