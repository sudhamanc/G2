/**
 * UmbrellaCockpitScreen — Galaxy Studio order-operations umbrella cockpit
 * (design › UI › Galaxy Studio, task 6.3) on the `/operations/umbrella-orders` route.
 *
 * Shows the umbrella order with its child orders and rolled-up state, the
 * orderClassification and the parent/agreement/project references, and the
 * roll-up state-change trail. Reads go through the generated product-ordering
 * client (contract-first, no hand-written API types) and TanStack Query. Live
 * updates ride AppSync Events: the selected umbrella's `/orders/{orderId}`
 * channel is subscribed with the caller's in-memory Cognito JWT (never a
 * shared API key — no secret material lives in the frontend). The visible
 * Studio roles (orderOperations / admin) gate the view; the API's own
 * authorization stays the enforcement point.
 *
 * Every CPQ-supplied string renders as a React text node (escaped by
 * construction). Status is never conveyed by color alone (StatusBadge carries
 * an icon and a label). Loading, empty, error-with-retry + correlation id and
 * permission-denied states are covered.
 */
import { useEffect, useMemo, useState } from 'react';
import { useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { createProductOrderingClient } from '@galaxy/api-clients';
import type { Client } from 'openapi-fetch';
import type { paths as PoPaths } from '@galaxy/api-clients/generated/product-ordering';
import type { components as PoComponents } from '@galaxy/api-clients/generated/product-ordering';
import { DataTable, EmptyState, StatusBadge, type ColumnDef } from '@galaxy/ui-kit';
import { useAuth } from '@/lib/auth/AuthProvider';
import { hasAnyRole, ROLES } from '@/lib/roles';
import { ApiError, parseTmfError } from '@/lib/api/errors';

type ProductOrder = PoComponents['schemas']['ProductOrder'];
type AuditRecord = PoComponents['schemas']['AuditRecord'];

/** The generated product-ordering client (openapi-fetch over the contract). */
export type ProductOrderingClient = Client<PoPaths>;

export type OrderConnectionState = 'connecting' | 'connected' | 'disconnected';

/** One AppSync Events frame delivered on a subscribed channel. */
export interface LiveEvent {
  /** CloudEvents type, e.g. `galaxy.product-ordering.ProductOrderStateChangeEvent`. */
  type: string;
  /** CloudEvents subject (the order id). */
  subject?: string;
  /** The TMF event body, delivered directly as the event payload (the
   * delivered convention — apps/project-portal/src/lib/events): e.g.
   * `{ productOrder: { id, state } }` for a ProductOrderStateChangeEvent. */
  data?: Record<string, unknown>;
}

/** The AppSync Events transport surface the screen consumes (injectable for tests). */
export interface EventsTransport {
  connect(): Promise<void>;
  subscribe(paths: string[], onEvent: (event: LiveEvent) => void): () => void;
  disconnect(): void;
  state(): OrderConnectionState;
}

export interface UmbrellaCockpitScreenProps {
  /** Override the generated product-ordering client (tests). */
  orderingClient?: ProductOrderingClient;
  /** Override the AppSync Events transport (tests). */
  transport?: EventsTransport;
  /** Override the AppSync Events WebSocket endpoint (defaults to build env). */
  eventsEndpoint?: string | null;
}

const PRODUCT_ORDERING_TMF_BASE = '/tmf-api/productOrderingManagement/v5';
/** Fallback poll — never faster than 30 s (galaxy-ui skill). */
const FALLBACK_POLL_MS = 30_000;
const STUDIO_ORDER_ROLES = [ROLES.orderOperations, ROLES.admin];
const ORDER_EVENT_TYPES = {
  orderCreate: 'galaxy.product-ordering.ProductOrderCreateEvent',
  orderStateChange: 'galaxy.product-ordering.ProductOrderStateChangeEvent',
} as const;

// ------------------------------------------------------- AppSync Events wire

interface WebSocketLike {
  send(data: string): void;
  close(): void;
  addEventListener(type: 'open' | 'message' | 'close' | 'error', listener: (ev: { data?: string | ArrayBuffer }) => void): void;
  removeEventListener(type: 'open' | 'message' | 'close' | 'error', listener: (ev: { data?: string | ArrayBuffer }) => void): void;
  readyState: number;
}

const SUBSCRIPTION_QUERY = `subscription GalaxyStudioOrderEvents($paths: [String!]!) {
  events(topics: $paths) {
    events {
      type
      subject
      data
    }
  }
}`;

/**
 * Minimal AppSync Events WebSocket transport (the graphql-ws family AppSync
 * Events speaks): `connection_init` (carrying the caller's in-memory JWT for
 * the Lambda authorizer) → `subscribe` → `data` frames. No shared API key is
 * held or sent from the browser.
 */
function createWebSocketTransport(opts: {
  endpoint: string;
  getAccessToken: () => string | null;
}): EventsTransport {
  const WebSocketCtor = globalThis.WebSocket as unknown as new (
    url: string,
    protocols?: string | string[],
  ) => WebSocketLike;
  let socket: WebSocketLike | null = null;
  let currentState: OrderConnectionState = 'disconnected';
  let nextId = 1;
  const subscribers = new Map<string, (event: LiveEvent) => void>();

  function ensureConnected(): Promise<void> {
    if (socket && currentState === 'connected') return Promise.resolve();
    if (socket && currentState === 'connecting') {
      return new Promise((resolve, reject) => {
        const timer = setInterval(() => {
          if (currentState === 'connected') {
            clearInterval(timer);
            resolve();
          }
          if (currentState === 'disconnected') {
            clearInterval(timer);
            reject(new Error('Events connection failed'));
          }
        }, 50);
      });
    }
    currentState = 'connecting';
    return new Promise((resolve, reject) => {
      const ws = new WebSocketCtor(opts.endpoint);
      socket = ws;
      ws.addEventListener('open', () => {
        currentState = 'connected';
        // The caller's JWT goes to the AppSync Events Lambda authorizer.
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
              for (const event of events) handler(event);
            }
          }
        } catch {
          // Malformed frame — ignore; the 30 s fallback poll covers liveness.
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
    subscribe(paths: string[], onEvent: (event: LiveEvent) => void) {
      const id = String(nextId++);
      subscribers.set(id, onEvent);
      void ensureConnected()
        .then(() => {
          socket?.send(
            JSON.stringify({
              type: 'subscribe',
              id,
              payload: { query: SUBSCRIPTION_QUERY, variables: { paths } },
            }),
          );
        })
        .catch(() => undefined);
      return () => {
        subscribers.delete(id);
      };
    },
    disconnect() {
      socket?.close();
      socket = null;
      currentState = 'disconnected';
    },
  };
}

// -------------------------------------------------------- client + helpers

function resolveOrderingBaseUrl(): string {
  const env = import.meta.env as Record<string, string | undefined>;
  const rawBase = (env.VITE_PRODUCT_ORDERING_API_BASE_URL ?? '').replace(/\/+$/, '');
  const origin = typeof window !== 'undefined' ? window.location.origin : '';
  const absoluteBase = /^https?:\/\//.test(rawBase) ? rawBase : `${origin}${rawBase}`;
  return `${absoluteBase}${PRODUCT_ORDERING_TMF_BASE}`;
}

/**
 * Build the product-ordering client with an auth + correlation fetch wrapper:
 * the caller's in-memory token rides `Authorization`, every request carries an
 * `X-Correlation-Id`, and a non-2xx response becomes a thrown ApiError carrying
 * the TMF error body so the UI renders the server's message verbatim.
 */
export function createStudioOrderingClient(getAccessToken: () => string | null): ProductOrderingClient {
  const authFetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const headers = new Headers(init?.headers);
    const token = getAccessToken();
    if (token) headers.set('Authorization', `Bearer ${token}`);
    if (!headers.has('X-Correlation-Id')) headers.set('X-Correlation-Id', crypto.randomUUID());
    const res = await fetch(input, { ...init, headers });
    if (!res.ok) {
      let body: unknown = null;
      try {
        body = await res.clone().json();
      } catch {
        body = null;
      }
      throw new ApiError(parseTmfError(res.status, body, res.headers.get('X-Correlation-Id')));
    }
    return res;
  };
  return createProductOrderingClient(resolveOrderingBaseUrl(), { fetch: authFetch });
}

function toError(error: unknown, fallback: string): Error {
  if (error instanceof ApiError) return error;
  if (error instanceof Error) return error;
  if (error && typeof error === 'object') {
    const body = error as Record<string, unknown>;
    const status = typeof body.status === 'number' ? body.status : 500;
    const correlationId = typeof body.correlationId === 'string' ? body.correlationId : null;
    return new ApiError(parseTmfError(status, body, correlationId));
  }
  return new Error(fallback);
}

function correlationOf(error: unknown): string | null {
  return error instanceof ApiError ? error.parsed.correlationId : null;
}

function formatRef(ref: { id?: string } | undefined): string {
  return ref?.id && ref.id.length > 0 ? ref.id : '—';
}

function formatDateTime(value?: string | null): string {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

// ---------------------------------------------------------- trail + events

interface TrailEntry {
  id: string;
  orderId: string;
  recordedAt: string;
  from?: string;
  to?: string;
  actorId?: string;
  correlationId?: string;
  live?: boolean;
}

function trailEntryFromAudit(record: AuditRecord, orderId: string): TrailEntry {
  const oldValues = (record.oldValues ?? {}) as Record<string, unknown>;
  const newValues = (record.newValues ?? {}) as Record<string, unknown>;
  return {
    id: record.id,
    orderId,
    recordedAt: record.recordedAt,
    from: typeof oldValues.state === 'string' ? oldValues.state : undefined,
    to: typeof newValues.state === 'string' ? newValues.state : undefined,
    actorId: record.actorId,
    correlationId: record.correlationId,
  };
}

/**
 * The entity key product-ordering uses for an order's audit entries: the id
 * of its `externalId` entry whose `externalIdentifierType` is `ProductOrder`,
 * else the first entry's id, else the internal order uuid (the delivered audit
 * convention — product-ordering writes stateChange entries with `entity_id =
 * external_id or order_id`). The audit API filters `entityId` exactly, so the
 * trail query must use this key, not the internal uuid.
 */
function auditEntityId(order: ProductOrder): string {
  const externalIds = order.externalId;
  if (Array.isArray(externalIds)) {
    const preferred = externalIds.find(
      (entry) => entry.externalIdentifierType === 'ProductOrder' && typeof entry.id === 'string' && entry.id.length > 0,
    );
    if (preferred) return preferred.id;
    const first = externalIds[0];
    if (first && typeof first.id === 'string' && first.id.length > 0) return first.id;
  }
  return order.id;
}

function orderStateFromEvent(event: LiveEvent): { orderId: string; state: string } | null {
  // The delivered live-event convention delivers the TMF event body directly
  // as `event.data` — a ProductOrderStateChangeEvent body is
  // `{ productOrder: { id, state } }` (no CloudEvent wrapper).
  const data = (event.data ?? {}) as Record<string, unknown>;
  const productOrder = (data.productOrder ?? {}) as Record<string, unknown>;
  const orderId =
    typeof productOrder.id === 'string' && productOrder.id.length > 0 ? productOrder.id : event.subject;
  const state = typeof productOrder.state === 'string' && productOrder.state.length > 0 ? productOrder.state : null;
  if (!orderId || !state) return null;
  return { orderId, state };
}

function cachedOrderState(queryClient: QueryClient, orderId: string): ProductOrder['state'] | undefined {
  const list = queryClient.getQueryData<ProductOrder[]>(['umbrellaOrders']);
  return list?.find((order) => order.id === orderId)?.state;
}

function patchOrderState(queryClient: QueryClient, orderId: string, state: ProductOrder['state']): void {
  queryClient.setQueryData<ProductOrder[]>(['umbrellaOrders'], (prev) => {
    if (!prev) return prev;
    return prev.map((order) => (order.id === orderId ? { ...order, state } : order));
  });
}

// ------------------------------------------------------------- UI helpers

function PermissionDenied() {
  return (
    <div data-testid="umbrella-permission-denied" role="alert" className="rounded-lg border border-danger/40 bg-danger-bg px-5 py-4">
      <p className="text-sm font-semibold text-foreground">Access refused</p>
      <p className="text-sm text-muted-foreground">
        The umbrella cockpit requires the orderOperations or admin Studio role. The API remains the enforcement point.
      </p>
    </div>
  );
}

function hasStudioOrderRole(groups: string[]): boolean {
  return hasAnyRole(groups, STUDIO_ORDER_ROLES);
}

function LiveStatus({ connectionState }: { connectionState: OrderConnectionState }) {
  const connected = connectionState === 'connected';
  return (
    <div className="flex flex-col gap-2">
      <span
        data-testid="umbrella-live-indicator"
        data-state={connectionState}
        role="status"
        aria-live="polite"
        className="inline-flex items-center gap-1.5 text-xs text-muted-foreground"
      >
        <span
          aria-hidden="true"
          className={`inline-block h-2 w-2 rounded-full ${connected ? 'bg-success' : 'bg-jeopardy'}`}
        />
        {connected ? 'Live' : connectionState === 'connecting' ? 'Connecting…' : 'Offline — polling every 30 s'}
      </span>
      {connected ? null : (
        <div
          data-testid="umbrella-stale-banner"
          role="status"
          className="rounded-md border border-jeopardy/40 bg-jeopardy-bg px-4 py-2 text-sm text-foreground"
        >
          Live updates are interrupted — data may be up to 30 seconds stale. Reconnecting…
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------- the screen

export function UmbrellaCockpitScreen(props: UmbrellaCockpitScreenProps = {}) {
  const { user } = useAuth();
  if (!hasStudioOrderRole(user?.groups ?? [])) return <PermissionDenied />;
  return <CockpitContent {...props} />;
}

function CockpitContent(props: UmbrellaCockpitScreenProps) {
  const { getAccessToken } = useAuth();
  const { orderingClient: injectedClient, transport: injectedTransport, eventsEndpoint } = props;

  const client = useMemo(
    () => injectedClient ?? createStudioOrderingClient(getAccessToken),
    [injectedClient, getAccessToken],
  );

  const eventsUrl =
    eventsEndpoint ?? (import.meta.env as Record<string, string | undefined>).VITE_APPSYNC_EVENTS_URL ?? null;
  const transport = useMemo(() => {
    if (injectedTransport) return injectedTransport;
    if (!eventsUrl) return null;
    return createWebSocketTransport({ endpoint: eventsUrl, getAccessToken });
  }, [injectedTransport, eventsUrl, getAccessToken]);

  const queryClient = useQueryClient();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [connectionState, setConnectionState] = useState<OrderConnectionState>('disconnected');
  const [liveTrail, setLiveTrail] = useState<TrailEntry[]>([]);

  const ordersQuery = useQuery({
    queryKey: ['umbrellaOrders'],
    queryFn: async (): Promise<ProductOrder[]> => {
      const { data, error } = await client.GET('/productOrder', {
        params: { query: { limit: 200 } },
      });
      if (error) throw toError(error, 'listProductOrder failed');
      return (data ?? []) as ProductOrder[];
    },
    refetchInterval: FALLBACK_POLL_MS,
  });

  const orders = useMemo(() => ordersQuery.data ?? [], [ordersQuery.data]);
  const umbrellas = useMemo(
    () => orders.filter((order) => order.orderClassification === 'umbrella'),
    [orders],
  );
  const effectiveSelectedId =
    selectedId && umbrellas.some((order) => order.id === selectedId) ? selectedId : umbrellas[0]?.id ?? null;
  const selectedUmbrella = useMemo(
    () => umbrellas.find((order) => order.id === effectiveSelectedId) ?? null,
    [umbrellas, effectiveSelectedId],
  );
  const children = useMemo(
    () =>
      selectedUmbrella
        ? orders.filter(
            (order) =>
              order.orderClassification === 'child' && order.parentOrderReference?.id === selectedUmbrella.id,
          )
        : [],
    [orders, selectedUmbrella],
  );

  // The audit trail is keyed by the umbrella's externalId entity key when it
  // carries one (the delivered audit convention), falling back to its uuid.
  const trailEntityId = selectedUmbrella ? auditEntityId(selectedUmbrella) : null;

  const trailQuery = useQuery({
    queryKey: ['umbrellaTrail', trailEntityId],
    enabled: Boolean(trailEntityId),
    queryFn: async (): Promise<AuditRecord[]> => {
      if (!trailEntityId) return [];
      const { data, error } = await client.GET('/auditRecord', {
        params: {
          query: { entityId: trailEntityId, action: 'stateChange', limit: 50 },
        },
      });
      if (error) throw toError(error, 'listAuditRecord failed');
      return (data ?? []) as AuditRecord[];
    },
    refetchInterval: FALLBACK_POLL_MS,
  });

  // Connect the AppSync Events transport once and track its state.
  useEffect(() => {
    if (!transport) {
      setConnectionState('disconnected');
      return;
    }
    let active = true;
    setConnectionState('connecting');
    transport
      .connect()
      .then(() => {
        if (active) setConnectionState(transport.state());
      })
      .catch(() => {
        if (active) setConnectionState('disconnected');
      });
    return () => {
      active = false;
      transport.disconnect();
    };
  }, [transport]);

  // Subscribe the selected umbrella's channel; events patch the cache and
  // refresh the trail. Child completions roll up to a parent event carrying
  // the umbrella's id as subject — delivered on this channel.
  useEffect(() => {
    if (!transport || !effectiveSelectedId) return;
    const unsubscribe = transport.subscribe([`/orders/${effectiveSelectedId}`], (event) => {
      if (event.type === ORDER_EVENT_TYPES.orderCreate) {
        void queryClient.invalidateQueries({ queryKey: ['umbrellaOrders'] });
        return;
      }
      if (event.type !== ORDER_EVENT_TYPES.orderStateChange) return;
      const parsed = orderStateFromEvent(event);
      if (!parsed) return;
      const previous = cachedOrderState(queryClient, parsed.orderId);
      patchOrderState(queryClient, parsed.orderId, parsed.state as ProductOrder['state']);
      if (parsed.orderId === effectiveSelectedId) {
        // The delivered event body carries no eventId/eventTime wrapper (see
        // apps/project-portal/src/lib/events) — the entry id is derived from
        // the order and the new state so a repeated delivery deduplicates, and
        // the receipt time is the live entry's recorded time.
        const entry: TrailEntry = {
          id: `live-${parsed.orderId}-${parsed.state}`,
          orderId: parsed.orderId,
          recordedAt: new Date().toISOString(),
          from: previous,
          to: parsed.state,
          actorId: 'live event',
          live: true,
        };
        setLiveTrail((prev) => (prev.some((existing) => existing.id === entry.id) ? prev : [entry, ...prev]));
        void queryClient.invalidateQueries({ queryKey: ['umbrellaTrail', trailEntityId] });
      }
    });
    return unsubscribe;
  }, [transport, effectiveSelectedId, trailEntityId, queryClient]);

  const auditTrail = useMemo(
    () => (trailQuery.data ?? []).map((record) => trailEntryFromAudit(record, effectiveSelectedId ?? '')),
    [trailQuery.data, effectiveSelectedId],
  );
  const trailEntries = useMemo(() => {
    const live = liveTrail.filter((entry) => entry.orderId === effectiveSelectedId);
    return [...live, ...auditTrail]
      .filter((entry, index, all) => all.findIndex((candidate) => candidate.id === entry.id) === index)
      .sort((a, b) => (b.recordedAt || '').localeCompare(a.recordedAt || ''));
  }, [liveTrail, auditTrail, effectiveSelectedId]);

  const umbrellaColumns: ColumnDef<ProductOrder>[] = [
    {
      header: 'Umbrella order',
      render: (row) => (
        <div className="flex flex-col">
          <code className="text-xs">{row.id}</code>
          <span className="text-xs text-muted-foreground">{row.description ?? '—'}</span>
        </div>
      ),
    },
    {
      header: 'Classification',
      render: (row) => (
        <StatusBadge
          status={row.orderClassification ?? 'unclassified'}
          testId={`umbrella-list-classification-${row.id}`}
        />
      ),
    },
    {
      header: 'Roll-up state',
      render: (row) => <StatusBadge status={row.state} testId={`umbrella-list-state-${row.id}`} />,
    },
    {
      header: 'Children',
      align: 'end',
      render: (row) =>
        String(
          orders.filter(
            (order) =>
              order.orderClassification === 'child' && order.parentOrderReference?.id === row.id,
          ).length,
        ),
    },
    {
      header: 'Actions',
      render: (row) => (
        <button
          type="button"
          data-testid={`umbrella-select-${row.id}`}
          aria-pressed={effectiveSelectedId === row.id}
          onClick={() => setSelectedId(row.id)}
          className="rounded-md border border-border px-2.5 py-1 text-xs font-medium hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
        >
          View cockpit
        </button>
      ),
    },
  ];

  const childColumns: ColumnDef<ProductOrder>[] = [
    {
      header: 'Child order',
      render: (row) => (
        <div className="flex flex-col">
          <code className="text-xs" data-testid={`umbrella-child-id-${row.id}`}>
            {row.id}
          </code>
          <span className="text-xs text-muted-foreground">{row.description ?? '—'}</span>
        </div>
      ),
    },
    {
      header: 'Classification',
      render: (row) => (
        <StatusBadge
          status={row.orderClassification ?? 'unclassified'}
          testId={`umbrella-child-classification-${row.id}`}
        />
      ),
    },
    {
      header: 'State',
      render: (row) => <StatusBadge status={row.state} testId={`umbrella-child-state-${row.id}`} />,
    },
    {
      header: 'Parent order',
      render: (row) => (
        <code className="text-xs" data-testid={`umbrella-child-parent-${row.id}`}>
          {formatRef(row.parentOrderReference)}
        </code>
      ),
    },
    {
      header: 'Agreement',
      render: (row) => (
        <code className="text-xs" data-testid={`umbrella-child-agreement-${row.id}`}>
          {formatRef(row.agreementReference)}
        </code>
      ),
    },
    {
      header: 'Project',
      render: (row) => (
        <code className="text-xs" data-testid={`umbrella-child-project-${row.id}`}>
          {formatRef(row.projectReference)}
        </code>
      ),
    },
    {
      header: 'Requested completion',
      render: (row) => formatDateTime(row.requestedCompletionDate),
    },
  ];

  const trailColumns: ColumnDef<TrailEntry>[] = [
    { header: 'Recorded', render: (row) => formatDateTime(row.recordedAt) },
    {
      header: 'Transition',
      render: (row) => (row.from && row.to ? `${row.from} → ${row.to}` : row.to ?? row.from ?? '—'),
    },
    { header: 'Actor', render: (row) => row.actorId ?? '—' },
    {
      header: 'Correlation',
      render: (row) => (
        <code className="text-xs" data-testid={`umbrella-trail-correlation-${row.id}`}>
          {row.correlationId ?? '—'}
        </code>
      ),
    },
  ];

  return (
    <div data-testid="umbrella-cockpit-screen" className="flex flex-col gap-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold text-foreground">Order operations — umbrella cockpit</h2>
          <p className="text-sm text-muted-foreground">
            Umbrella orders, their child orders and the rolled-up state. Live updates arrive on the order channel.
          </p>
        </div>
        <LiveStatus connectionState={connectionState} />
      </div>

      <section aria-label="Umbrella orders" className="flex flex-col gap-2">
        <DataTable
          caption="Umbrella orders"
          columns={umbrellaColumns}
          rows={umbrellas}
          rowKey={(row) => row.id}
          rowTestId="umbrella-list-row"
          isLoading={ordersQuery.isPending}
          error={ordersQuery.error}
          onRetry={() => void ordersQuery.refetch()}
          correlationId={correlationOf(ordersQuery.error)}
          empty={
            <EmptyState
              title="No umbrella orders yet"
              description="Umbrella orders appear here once an agreement-path order with no parent-order or project reference is accepted."
              testId="umbrella-empty-state"
            />
          }
        />
      </section>

      {selectedUmbrella ? (
        <section
          data-testid={`umbrella-order-${selectedUmbrella.id}`}
          aria-labelledby={`umbrella-heading-${selectedUmbrella.id}`}
          className="flex flex-col gap-4 rounded-lg border border-border bg-card p-4"
        >
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="flex flex-col gap-1">
              <h3 id={`umbrella-heading-${selectedUmbrella.id}`} className="text-sm font-semibold text-foreground">
                Umbrella order <code className="text-xs">{selectedUmbrella.id}</code>
              </h3>
              <p data-testid={`umbrella-description-${selectedUmbrella.id}`} className="text-sm text-muted-foreground">
                {selectedUmbrella.description ?? '—'}
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-3">
              <div className="flex items-center gap-1.5">
                <span className="text-xs text-muted-foreground">Classification</span>
                <StatusBadge
                  status={selectedUmbrella.orderClassification ?? 'unclassified'}
                  testId={`umbrella-classification-${selectedUmbrella.id}`}
                />
              </div>
              <div className="flex items-center gap-1.5">
                <span className="text-xs text-muted-foreground">Rolled-up state</span>
                <StatusBadge status={selectedUmbrella.state} testId="umbrella-rollup-state" />
              </div>
            </div>
          </div>

          <dl className="grid gap-2 text-sm sm:grid-cols-3">
            <div>
              <dt className="text-xs text-muted-foreground">Agreement reference</dt>
              <dd className="font-medium text-foreground">
                <code className="text-xs" data-testid={`umbrella-agreement-${selectedUmbrella.id}`}>
                  {formatRef(selectedUmbrella.agreementReference)}
                </code>
              </dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">Parent order reference</dt>
              <dd className="font-medium text-foreground">
                <code className="text-xs" data-testid={`umbrella-parent-${selectedUmbrella.id}`}>
                  {formatRef(selectedUmbrella.parentOrderReference)}
                </code>
              </dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">Project reference</dt>
              <dd className="font-medium text-foreground">
                <code className="text-xs" data-testid={`umbrella-project-${selectedUmbrella.id}`}>
                  {formatRef(selectedUmbrella.projectReference)}
                </code>
              </dd>
            </div>
          </dl>

          <section
            aria-labelledby={`umbrella-children-heading-${selectedUmbrella.id}`}
            className="flex flex-col gap-2"
          >
            <h4 id={`umbrella-children-heading-${selectedUmbrella.id}`} className="text-sm font-semibold text-foreground">
              Child orders ({children.length})
            </h4>
            <DataTable
              caption={`Child orders for umbrella ${selectedUmbrella.id}`}
              columns={childColumns}
              rows={children}
              rowKey={(row) => row.id}
              rowTestId="umbrella-child"
              empty={
                <EmptyState
                  title="No child orders yet"
                  description="Child orders that reference this umbrella appear here when they are accepted."
                  testId="umbrella-children-empty"
                />
              }
            />
          </section>

          <section
            aria-labelledby={`umbrella-trail-heading-${selectedUmbrella.id}`}
            data-testid="umbrella-event-trail"
            className="flex flex-col gap-2"
          >
            <h4 id={`umbrella-trail-heading-${selectedUmbrella.id}`} className="text-sm font-semibold text-foreground">
              Roll-up event trail
            </h4>
            <DataTable
              caption={`Roll-up state-change trail for umbrella ${selectedUmbrella.id}`}
              columns={trailColumns}
              rows={trailEntries}
              rowKey={(row) => row.id}
              rowTestId="umbrella-trail"
              isLoading={trailQuery.isPending && trailQuery.fetchStatus !== 'idle'}
              error={trailQuery.error}
              onRetry={() => void trailQuery.refetch()}
              correlationId={correlationOf(trailQuery.error)}
              empty={
                <EmptyState
                  title="No roll-up events yet"
                  description="State changes of this umbrella — from its own flow and from child roll-ups — appear here."
                  testId="umbrella-trail-empty"
                />
              }
            />
          </section>
        </section>
      ) : null}
    </div>
  );
}
