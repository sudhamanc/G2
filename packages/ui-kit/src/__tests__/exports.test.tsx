/**
 * Package-root export parity (task 1.5; design › UI › Shared live-events
 * module). Every new live-events symbol, PlanGraph symbol and AccessRefused
 * symbol is imported from the package root (`src/index.ts`) so a missing or
 * renamed re-export fails this test.
 */
import { QueryClient } from '@tanstack/react-query';
import { render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import {
  AccessRefused,
  AgentChatPanel,
  ConfirmAction,
  DataTable,
  EmptyState,
  ErrorState,
  FALLBACK_POLL_MS,
  LiveEventsProvider,
  LiveIndicator,
  Modal,
  OPS_FALLOUT_CHANNEL,
  PlanGraph,
  SeenEventIds,
  Skeleton,
  StaleBanner,
  StatusBadge,
  applyLiveEvent,
  createWebSocketTransport,
  dependencyOrder,
  invalidateMappedKeys,
  orderChannel,
  projectChannel,
  toneForStatus,
  useLiveEvents,
  userChannel,
  type AccessRefusedProps,
  type ConnectionState,
  type EventsTransport,
  type LiveEvent,
  type PlanGraphItem,
  type PlanGraphProps,
  type Unsubscribe,
  type WebSocketLike,
  type WebSocketTransportOptions,
} from '../index';

const sampleEvent: LiveEvent = {
  id: 'evt-1',
  type: 'galaxy.orchestration.PlanItemStateChangeEvent',
  subject: 'pi-2',
  data: { event: {} },
  correlationId: 'corr-1',
  orderId: 'po-1',
};

const sampleState: ConnectionState = 'disconnected';

const samplePlanItem: PlanGraphItem = { id: 'pi-1', state: 'pending' };

const graphProps: PlanGraphProps = { items: [samplePlanItem] };

const accessProps: AccessRefusedProps = {
  message: 'Order operations requires the orderOperations or admin role.',
  reason: 'Forbidden',
  correlationId: 'corr-3',
};

const socket: WebSocketLike = {
  send: () => {},
  close: () => {},
  addEventListener: () => {},
  removeEventListener: () => {},
  readyState: 0,
};

const transportOptions: WebSocketTransportOptions = {
  endpoint: 'wss://example.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime',
  getAccessToken: () => null,
};

class FakeSocket implements WebSocketLike {
  readyState = 0;
  send(_data: string): void {}
  close(): void {}
  addEventListener(
    _type: 'open' | 'message' | 'close' | 'error',
    _listener: (ev: { data?: string | ArrayBuffer }) => void,
  ): void {}
  removeEventListener(
    _type: 'open' | 'message' | 'close' | 'error',
    _listener: (ev: { data?: string | ArrayBuffer }) => void,
  ): void {}
}

const transport: EventsTransport = createWebSocketTransport({
  endpoint: transportOptions.endpoint,
  getAccessToken: transportOptions.getAccessToken,
  WebSocketCtor: FakeSocket,
});
const unsubscribe: Unsubscribe = transport.subscribe([OPS_FALLOUT_CHANNEL], () => {});

describe('@galaxy/ui-kit package root exports', () => {
  it('exports the live-events module symbols', () => {
    expect(createWebSocketTransport).toBeTypeOf('function');
    expect(FALLBACK_POLL_MS).toBe(30_000);
    expect(SeenEventIds).toBeTypeOf('function');
    expect(applyLiveEvent).toBeTypeOf('function');
    expect(invalidateMappedKeys).toBeTypeOf('function');
    expect(LiveEventsProvider).toBeTypeOf('function');
    expect(useLiveEvents).toBeTypeOf('function');
    expect(LiveIndicator).toBeTypeOf('function');
    expect(StaleBanner).toBeTypeOf('function');
    expect(sampleState).toBe('disconnected');
  });

  it('exports the channel helpers and the fallout channel constant', () => {
    expect(OPS_FALLOUT_CHANNEL).toBe('/ops/fallout');
    expect(orderChannel('po-1')).toBe('/orders/po-1');
    expect(projectChannel('proj-1')).toBe('/projects/proj-1');
    expect(userChannel('user-1')).toBe('/users/user-1/followups');
  });

  it('applies a live event through the root-exported cache helpers', () => {
    const queryClient = new QueryClient();
    const seen = new SeenEventIds(10);
    const result = applyLiveEvent(sampleEvent, queryClient, {
      seen,
      mapKeys: (event) => [['orderStatus', event.orderId]],
    });
    expect(result).toBe('applied');
    invalidateMappedKeys(queryClient, [['orderStatus', 'po-1']]);
    expect(sampleEvent.orderId).toBe('po-1');
  });

  it('exposes the transport types and builds a disconnected transport', () => {
    expect(transport.state()).toBe('disconnected');
    expect(socket.readyState).toBe(0);
    expect(transportOptions.endpoint.startsWith('wss://')).toBe(true);
    unsubscribe();
  });

  it('exports PlanGraph with its props type and dependencyOrder', () => {
    expect(PlanGraph).toBeTypeOf('function');
    expect(dependencyOrder).toBeTypeOf('function');
    expect(dependencyOrder([samplePlanItem]).map((item) => item.id)).toEqual(['pi-1']);
    const { getByTestId } = render(<PlanGraph {...graphProps} />);
    expect(getByTestId('plan-graph')).toBeInTheDocument();
  });

  it('exports AccessRefused with its props type', () => {
    expect(AccessRefused).toBeTypeOf('function');
    const { getByTestId } = render(<AccessRefused {...accessProps} />);
    expect(getByTestId('access-refused')).toBeInTheDocument();
    expect(getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-3');
  });

  it('keeps the existing package-root exports unchanged', () => {
    expect(StatusBadge).toBeTypeOf('function');
    expect(toneForStatus).toBeTypeOf('function');
    expect(DataTable).toBeTypeOf('function');
    expect(ConfirmAction).toBeTypeOf('function');
    expect(EmptyState).toBeTypeOf('function');
    expect(ErrorState).toBeTypeOf('function');
    expect(AgentChatPanel).toBeTypeOf('function');
    expect(Skeleton).toBeTypeOf('function');
    expect(Modal).toBeTypeOf('function');
  });
});
