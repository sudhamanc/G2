/**
 * Shared live-events contract (design › UI › Shared live-events module).
 * TMF-agnostic: apps map the event `type` to their own query keys.
 */

export type ConnectionState = 'connecting' | 'connected' | 'disconnected';

export interface LiveEvent {
  /** CloudEvents envelope id — the redelivery dedupe key. */
  id?: string;
  /** CloudEvents type, e.g. `galaxy.orchestration.PlanItemStateChangeEvent`. */
  type: string;
  /** CloudEvents subject (plan id, plan-item id, project id, …). */
  subject?: string;
  /** Event payload (`envelope.data.event`). */
  data?: Record<string, unknown>;
  /** CloudEvents extension `correlationid`. */
  correlationId?: string;
  /** CloudEvents extension `orderid`. */
  orderId?: string;
}

export type Unsubscribe = () => void;

export interface EventsTransport {
  connect(): Promise<void>;
  /** Subscribe to channel paths; returns an unsubscribe function. */
  subscribe(paths: string[], onEvent: (event: LiveEvent) => void): Unsubscribe;
  disconnect(): void;
  state(): ConnectionState;
  onStateChange?(listener: (state: ConnectionState) => void): Unsubscribe;
}

/** Minimal WebSocket surface the transport uses (jsdom-safe). */
export interface WebSocketLike {
  send(data: string): void;
  close(): void;
  addEventListener(
    type: 'open' | 'message' | 'close' | 'error',
    listener: (ev: { data?: string | ArrayBuffer }) => void,
  ): void;
  removeEventListener(
    type: 'open' | 'message' | 'close' | 'error',
    listener: (ev: { data?: string | ArrayBuffer }) => void,
  ): void;
  readyState: number;
}

export interface WebSocketTransportOptions {
  /** AppSync Events real-time endpoint (`wss://…/event/realtime`). */
  endpoint: string;
  /** The caller's in-memory Cognito JWT — handed to the Lambda authorizer. */
  getAccessToken: () => string | null;
  /** Injectable for tests. */
  WebSocketCtor?: new (url: string, protocols?: string | string[]) => WebSocketLike;
}
