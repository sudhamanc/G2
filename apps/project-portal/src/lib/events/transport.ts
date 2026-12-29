/**
 * Portal adapter for the shared live-events transport (design D3 / LLD-D1;
 * task 3.1; red-flag m-3562). The AppSync Events Event API wire codec lives
 * once in `@galaxy/ui-kit`; this module keeps the Portal's existing import
 * path resolving with no local codec and no API key material (threat-model S4,
 * I5).
 *
 * Credential presentation (red-flag m-3562): the Portal presents the caller's
 * in-memory Cognito JWT to the AppSync Events Lambda authorizer as an HTTP
 * Bearer credential in both the connect `header-<base64url JSON>` subprotocol
 * and every `subscribe` message's `authorization` object
 * (`Authorization: Bearer <jwt>`), per the documented AppSync Events WebSocket
 * protocol. A token that already carries the Bearer scheme is not prefixed a
 * second time, and a missing token still passes through so the shared
 * transport refuses to open a socket.
 *
 * Security invariant carried by the shared module: the shared AppSync Events
 * API key is publish-side (bridge Lambda) only; the browser presents only the
 * caller's in-memory Cognito JWT to the AppSync Events Lambda authorizer.
 */
import {
  createWebSocketTransport as createSharedWebSocketTransport,
  type ConnectionState,
  type EventsTransport,
  type LiveEvent,
  type Unsubscribe,
  type WebSocketLike,
  type WebSocketTransportOptions,
} from '@galaxy/ui-kit';

export type {
  ConnectionState,
  EventsTransport,
  LiveEvent,
  Unsubscribe,
  WebSocketLike,
  WebSocketTransportOptions,
};

const BEARER_SCHEME = /^bearer\s+/i;

/**
 * Normalize a caller access token to the HTTP Bearer credential form
 * (`Bearer <jwt>`) handed to the AppSync Events Lambda authorizer. Null and
 * empty tokens pass through unchanged; an already-prefixed token is
 * unchanged.
 */
export function toBearerToken(token: string | null): string | null {
  if (token === null || token.length === 0) return token;
  return BEARER_SCHEME.test(token) ? token : `Bearer ${token}`;
}

export function createWebSocketTransport(opts: WebSocketTransportOptions): EventsTransport {
  const { getAccessToken, ...rest } = opts;
  return createSharedWebSocketTransport({
    ...rest,
    getAccessToken: () => toBearerToken(getAccessToken()),
  });
}
