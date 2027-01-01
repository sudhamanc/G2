/**
 * Task 2.10 — Studio security assertion tests mirroring threat-model §6
 * (S4, T1, I5, I6, I7; design › Security and IAM › Input validation).
 *
 * Verifies:
 * - source walk over `packages/ui-kit/src`, `apps/studio/src` and
 *   `apps/project-portal/src`: no AppSync API key assignment, no
 *   `VITE_APPSYNC*KEY*` build env, no `dangerouslySetInnerHTML` in the seven
 *   named views/components, no token or secret writes to `localStorage` /
 *   `sessionStorage` (only the transient PKCE verifier/state) and no `console`
 *   logging of Authorization or tokens in the live transport;
 * - order-id validation through the real `/operations/orders` screen: empty,
 *   whitespace, `/`, `?`, `#`, `.`, `..`, leading/trailing dots, embedded
 *   slash/space, query/fragment and >128-character values are rejected with
 *   the inline `order-open-error` alert, no navigation and zero new requests;
 *   UUID-style and `po-1` ids open the order and reach the fake client as
 *   `params.path.orderId` (`/orderStatus/{orderId}`) and `params.query.orderId`
 *   (`/processFlow?orderId=…&limit=10`), never a hand-built URL;
 * - channel segment validation: `-leading`, `-trailing`, lone `-`, 51-character
 *   and slash-containing segments return `null` and send no subscribe frame;
 *   valid UUID/`po-1` segments produce `/orders/{segment}` and one subscribe
 *   frame carrying the channel and the caller JWT (never an API key);
 * - `FALLBACK_POLL_MS === 30_000` and never faster.
 */
import { readFileSync, readdirSync, statSync } from 'node:fs';
import path from 'node:path';
import { useEffect } from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  FALLBACK_POLL_MS,
  createWebSocketTransport,
  orderChannel,
  projectChannel,
  userChannel,
  type WebSocketLike,
} from '@galaxy/ui-kit';
import { LiveEventsProvider, useLiveEvents } from '@/lib/events/LiveEventsProvider';
import { EVENT_OPERATOR_ROLES } from '@/lib/roles';
import {
  deadLetterFixture,
  orderStatusFixture,
  processFlowFixture,
  type FakeClientOptions,
} from './helpers';
import { renderStudioRoute } from './studioRender';

/* -------------------------------------------------------------------------- */
/* Source walk roots and detectors                                            */
/* -------------------------------------------------------------------------- */

const STUDIO_SRC = path.resolve(import.meta.dirname, '..');
const REPO_ROOT = path.resolve(STUDIO_SRC, '../../..');
const UI_KIT_SRC = path.resolve(REPO_ROOT, 'packages/ui-kit/src');
const PORTAL_SRC = path.resolve(REPO_ROOT, 'apps/project-portal/src');
const SOURCE_ROOTS = [UI_KIT_SRC, STUDIO_SRC, PORTAL_SRC] as const;

/** An AppSync Events API key assignment (never in frontend source). */
const API_KEY_ASSIGNMENT = /api[_-]?key\s*[:=]/i;
/** A build env that would carry an AppSync API key (never defined). */
const APPSYNC_KEY_ENV = /VITE_APPSYNC[A-Z_]*KEY/i;

/** The views/components that must render every projection as a text node. */
const NO_DANGEROUS_HTML_FILES = [
  path.resolve(UI_KIT_SRC, 'PlanGraph.tsx'),
  path.resolve(UI_KIT_SRC, 'AccessRefused.tsx'),
  path.resolve(STUDIO_SRC, 'features/order-operations/FalloutQueue.tsx'),
  path.resolve(STUDIO_SRC, 'features/order-operations/OrdersScreen.tsx'),
  path.resolve(STUDIO_SRC, 'features/order-operations/OrderDetailScreen.tsx'),
  path.resolve(STUDIO_SRC, 'features/order-operations/FalloutQueueScreen.tsx'),
  path.resolve(STUDIO_SRC, 'features/order-operations/DeadLetterScreen.tsx'),
  path.resolve(STUDIO_SRC, 'features/order-operations/deadLetterQueries.ts'),
  path.resolve(STUDIO_SRC, 'features/order-operations/deadLetterFormat.ts'),
  path.resolve(PORTAL_SRC, 'routes/ProjectStatusView.tsx'),
];

/** The three dead-letter modules added by tasks 1.2/1.3 (design › UI › Queries). */
const DEAD_LETTER_FILES = [
  path.resolve(STUDIO_SRC, 'features/order-operations/DeadLetterScreen.tsx'),
  path.resolve(STUDIO_SRC, 'features/order-operations/deadLetterQueries.ts'),
  path.resolve(STUDIO_SRC, 'features/order-operations/deadLetterFormat.ts'),
] as const;

function readStudioSource(relative: string): string {
  return readFileSync(path.resolve(STUDIO_SRC, relative), 'utf8');
}

function walk(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir)) {
    const full = path.join(dir, entry);
    if (statSync(full).isDirectory()) out.push(...walk(full));
    else if (/\.(ts|tsx)$/.test(entry)) out.push(full);
  }
  return out;
}

function allSourceFiles(): string[] {
  return SOURCE_ROOTS.flatMap((root) => walk(root));
}

function projectPath(file: string): string {
  return path.relative(REPO_ROOT, file);
}

/* -------------------------------------------------------------------------- */
/* Source walk assertions (threat-model §6, S4, I5, I6, I7)                   */
/* -------------------------------------------------------------------------- */

describe('studio__security__source_walk_appsync_api_key', () => {
  it('walks the three source roots and locates the guarded files', () => {
    const files = allSourceFiles();
    expect(files.length).toBeGreaterThan(0);
    for (const root of SOURCE_ROOTS) {
      expect(walk(root).length, `no TS sources under ${projectPath(root)}`).toBeGreaterThan(0);
    }
    for (const file of NO_DANGEROUS_HTML_FILES) {
      expect(
        readFileSync(file, 'utf8').length,
        `guarded file missing: ${projectPath(file)}`,
      ).toBeGreaterThan(0);
    }
  });

  it('detectors catch constructed samples (guards against a vacuous walk)', () => {
    expect(API_KEY_ASSIGNMENT.test(['api', 'Key', ' = ', '"x"'].join(''))).toBe(true);
    expect(APPSYNC_KEY_ENV.test(['VITE_APPSYNC_EVENTS', 'KEY'].join('_'))).toBe(true);
  });

  it('has no AppSync API key assignment and no VITE_APPSYNC*KEY* env in any source file', () => {
    const violations: string[] = [];
    for (const file of allSourceFiles()) {
      const content = readFileSync(file, 'utf8');
      if (API_KEY_ASSIGNMENT.test(content)) {
        violations.push(`${projectPath(file)}: AppSync API key assignment`);
      }
      if (APPSYNC_KEY_ENV.test(content)) {
        violations.push(`${projectPath(file)}: AppSync key build env`);
      }
    }
    expect(violations).toEqual([]);
  });

  it('reads only the non-secret VITE_APPSYNC_EVENTS_URL live endpoint from the build env', () => {
    for (const file of [
      path.resolve(STUDIO_SRC, 'lib/auth/config.ts'),
      path.resolve(PORTAL_SRC, 'lib/auth/config.ts'),
    ]) {
      const content = readFileSync(file, 'utf8');
      expect(content, `live endpoint env missing in ${projectPath(file)}`).toMatch(
        /VITE_APPSYNC_EVENTS_URL/,
      );
      expect(content, `key env in ${projectPath(file)}`).not.toMatch(APPSYNC_KEY_ENV);
    }
  });

  it('keeps no dangerouslySetInnerHTML in the guarded views/components', () => {
    expect(/dangerouslySetInnerHTML\s*[:=]/.test('<div dangerouslySetInnerHTML={{ __html: x }} />')).toBe(
      true,
    );
    const violations: string[] = [];
    for (const file of NO_DANGEROUS_HTML_FILES) {
      const content = readFileSync(file, 'utf8');
      if (/dangerouslySetInnerHTML\s*[:=]/.test(content)) {
        violations.push(projectPath(file));
      }
    }
    expect(violations).toEqual([]);
  });

  it('writes no token or secret to localStorage or sessionStorage', () => {
    // Positive controls, built from fragments so this test file does not self-match.
    expect(/\blocalStorage\s*\./.test(['local', 'Storage.setItem(', '"t", x)'].join(''))).toBe(true);
    const sessionWrite = ['session', 'Storage.setItem(', 'TOKEN_KEY, t)'].join('');
    expect(
      /sessionStorage\.setItem\([^)]*(?:token|jwt|authorization|bearer|secret)/i.test(sessionWrite),
    ).toBe(true);

    const sessionAccess = /sessionStorage\.(setItem|getItem|removeItem)\(\s*([A-Za-z0-9_$'"]+)/g;
    const violations: string[] = [];
    for (const file of allSourceFiles()) {
      const source = readFileSync(file, 'utf8');
      // Tests may empty the storages and assert they stay empty; neither writes.
      const content = projectPath(file).includes('/src/test/')
        ? source.replace(/window\.(?:local|session)Storage\.(?:clear\(\)|length\b)/g, '')
        : source;
      if (/\blocalStorage\s*\./.test(content) || /\blocalStorage\s*\[/.test(content)) {
        violations.push(`${projectPath(file)}: localStorage access`);
      }
      if (/\bsessionStorage\s*\[/.test(content) || /sessionStorage\.clear\(/.test(content)) {
        violations.push(`${projectPath(file)}: unexpected sessionStorage access`);
      }
      for (const match of content.matchAll(sessionAccess)) {
        const method = match[1];
        const keyExpr = match[2];
        const isPkceKey =
          keyExpr === 'VERIFIER_KEY' || keyExpr === 'STATE_KEY' || /pkce/i.test(keyExpr);
        if (!isPkceKey) {
          violations.push(
            `${projectPath(file)}: unexpected sessionStorage.${method} key ${keyExpr}`,
          );
        }
      }
      if (/sessionStorage\.setItem\([^)]*(?:token|jwt|authorization|bearer|secret)/i.test(content)) {
        violations.push(`${projectPath(file)}: token written to sessionStorage`);
      }
    }
    expect(violations).toEqual([]);
  });

  it('never logs frames, headers, tokens or Authorization in the live transport or event modules', () => {
    expect(/\bconsole\s*\./.test(['console', '.log(token)'].join(''))).toBe(true);
    const transportFile = path.resolve(UI_KIT_SRC, 'live/transport.ts');
    const liveFiles = [
      ...walk(path.resolve(UI_KIT_SRC, 'live')),
      ...walk(path.resolve(STUDIO_SRC, 'lib/events')),
      ...walk(path.resolve(PORTAL_SRC, 'lib/events')),
    ];
    expect(liveFiles).toContain(transportFile);
    const violations: string[] = [];
    for (const file of liveFiles) {
      const content = readFileSync(file, 'utf8');
      if (/\bconsole\s*\./.test(content)) {
        violations.push(`${projectPath(file)}: console logging`);
      }
    }
    expect(violations).toEqual([]);
    // The transport carries the caller's JWT only in the subprotocol/authorization
    // object — never an API key.
    const transportSource = readFileSync(transportFile, 'utf8');
    expect(transportSource).not.toMatch(/api[-_]?key/i);
  });
});

/* -------------------------------------------------------------------------- */
/* Order-id input validation and client param boundary (T1)                   */
/* -------------------------------------------------------------------------- */

const PO1_PLAN = processFlowFixture({ id: 'plan-po-1', productOrderId: 'po-1' });

/** Orchestration fake serving the seeded projections for the real Studio routes. */
function seededOperationsClient(): FakeClientOptions {
  return {
    GET: async (path, query, pathParams) => {
      if (path === '/processFlow') {
        return { data: [PO1_PLAN] };
      }
      if (path === '/processFlow/{id}') {
        return { data: PO1_PLAN };
      }
      if (path === '/orderStatus/{orderId}') {
        const orderId = typeof pathParams?.orderId === 'string' ? pathParams.orderId : 'po-1';
        void query;
        return { data: orderStatusFixture({ productOrderId: orderId, planId: 'plan-po-1' }) };
      }
      if (path === '/falloutTask') {
        return { data: [] };
      }
      if (path === '/job') {
        return { data: [] };
      }
      return { data: [] };
    },
  };
}

const REJECTED_ORDER_IDS: readonly { label: string; value: string }[] = [
  { label: 'empty', value: '' },
  { label: 'whitespace only', value: '   ' },
  { label: 'slash', value: '/' },
  { label: 'question mark', value: '?' },
  { label: 'hash', value: '#' },
  { label: 'dot', value: '.' },
  { label: 'double dot', value: '..' },
  { label: 'leading dot', value: '.po-1' },
  { label: 'trailing dot', value: 'po-1.' },
  { label: 'embedded slash', value: 'po/1' },
  { label: 'query string', value: 'po-1?x=1' },
  { label: 'fragment', value: 'po-1#frag' },
  { label: 'embedded space', value: 'po 1' },
  { label: 'longer than 128 characters', value: 'a'.repeat(129) },
];

const ACCEPTED_ORDER_IDS: readonly { label: string; value: string }[] = [
  { label: 'po-1', value: 'po-1' },
  { label: 'UUID-style', value: '123e4567-e89b-12d3-a456-426614174000' },
];

describe('studio__orders_screen__order_id_validation', () => {
  it.each(REJECTED_ORDER_IDS)(
    'rejects $label with the inline alert, no navigation and zero new requests',
    async ({ value }) => {
      const rendered = await renderStudioRoute('/operations/orders', {
        clients: seededOperationsClient(),
        endpoint: null,
      });
      await screen.findByTestId('order-plan-row-plan-po-1');
      const baselineCalls = rendered.calls.length;

      const user = userEvent.setup();
      const input = screen.getByTestId('order-open-input');
      if (value.length > 0) await user.type(input, value);
      await user.click(screen.getByTestId('order-open-submit'));

      const error = await screen.findByTestId('order-open-error');
      expect(error).toHaveAttribute('role', 'alert');
      expect(error).toHaveTextContent(/\S/);
      expect(input).toHaveAttribute('aria-invalid', 'true');
      expect(rendered.router.state.location.pathname).toBe('/operations/orders');
      expect(screen.queryByTestId('order-detail-screen')).not.toBeInTheDocument();
      expect(rendered.calls.length).toBe(baselineCalls);
      expect(rendered.calls.some((call) => call.path === '/orderStatus/{orderId}')).toBe(false);
      expect(
        rendered.calls.some(
          (call) => call.path === '/processFlow' && call.query?.orderId !== undefined,
        ),
      ).toBe(false);
      rendered.unmount();
    },
  );

  it.each(ACCEPTED_ORDER_IDS)(
    'accepts $label (trimmed) and passes the value to the generated client params, not a hand-built URL',
    async ({ value }) => {
      const rendered = await renderStudioRoute('/operations/orders', {
        clients: seededOperationsClient(),
        endpoint: null,
      });
      await screen.findByTestId('order-plan-row-plan-po-1');

      const user = userEvent.setup();
      const input = screen.getByTestId('order-open-input');
      await user.type(input, `  ${value}  `);
      expect(screen.queryByTestId('order-open-error')).not.toBeInTheDocument();
      await user.click(screen.getByTestId('order-open-submit'));

      expect(await screen.findByTestId('order-detail-screen')).toBeInTheDocument();
      expect(screen.getByTestId('order-detail-order-id')).toHaveTextContent(value);
      expect(rendered.router.state.location.pathname).toBe(`/operations/orders/${value}`);
      expect(screen.queryByTestId('order-open-error')).not.toBeInTheDocument();

      await waitFor(() => {
        expect(
          rendered.calls.some(
            (call) => call.path === '/orderStatus/{orderId}' && call.pathParams?.orderId === value,
          ),
        ).toBe(true);
        expect(
          rendered.calls.some(
            (call) => call.path === '/processFlow' && call.query?.orderId === value,
          ),
        ).toBe(true);
      });

      // params.path.orderId — the template path is never interpolated.
      const statusCall = rendered.calls.find((call) => call.path === '/orderStatus/{orderId}');
      expect(statusCall?.path).toBe('/orderStatus/{orderId}');
      expect(statusCall?.pathParams).toEqual({ orderId: value });

      // params.query.orderId — listProcessFlow?orderId=…&limit=10.
      const lookupCall = rendered.calls.find(
        (call) => call.path === '/processFlow' && call.query?.orderId === value,
      );
      expect(lookupCall?.query).toEqual({ orderId: value, limit: 10 });
      rendered.unmount();
    },
  );
});

/* -------------------------------------------------------------------------- */
/* Channel segment validation and no-subscribe-frame boundary (T1, I7)        */
/* -------------------------------------------------------------------------- */

const WSS_ENDPOINT = 'wss://abc123.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime';
const HTTP_HOST = 'abc123.appsync-api.us-east-2.amazonaws.com';
const CALLER_JWT = 'caller-cognito-jwt';

type SocketListener = (ev: { data?: string | ArrayBuffer }) => void;

/** Fake WebSocket driving the AppSync Events Event API frames. */
class FakeWebSocket implements WebSocketLike {
  static instances: FakeWebSocket[] = [];

  readonly url: string;
  readonly protocols: string[];
  readyState = 0;
  sent: string[] = [];
  closed = false;
  private readonly listeners: Record<'open' | 'message' | 'close' | 'error', SocketListener[]> = {
    open: [],
    message: [],
    close: [],
    error: [],
  };

  constructor(url: string, protocols?: string | string[]) {
    this.url = url;
    this.protocols =
      protocols === undefined ? [] : Array.isArray(protocols) ? [...protocols] : [protocols];
    FakeWebSocket.instances.push(this);
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    this.closed = true;
    this.readyState = 3;
    this.emit('close');
  }

  addEventListener(type: 'open' | 'message' | 'close' | 'error', listener: SocketListener): void {
    this.listeners[type].push(listener);
  }

  removeEventListener(
    type: 'open' | 'message' | 'close' | 'error',
    listener: SocketListener,
  ): void {
    this.listeners[type] = this.listeners[type].filter((entry) => entry !== listener);
  }

  emit(
    type: 'open' | 'message' | 'close' | 'error',
    ev: { data?: string | ArrayBuffer } = {},
  ): void {
    for (const listener of [...this.listeners[type]]) listener(ev);
  }

  emitOpen(): void {
    this.readyState = 1;
    this.emit('open');
  }

  emitFrame(frame: unknown): void {
    this.emit('message', { data: JSON.stringify(frame) });
  }

  frames(): Array<Record<string, unknown>> {
    return this.sent.map((raw) => JSON.parse(raw) as Record<string, unknown>);
  }

  subscribedChannels(): string[] {
    return this.frames()
      .filter((frame) => frame.type === 'subscribe')
      .map((frame) => frame.channel as string);
  }
}

function SubscribeOrderProbe({ orderId }: { orderId: string }) {
  const { subscribeOrder } = useLiveEvents();
  useEffect(() => subscribeOrder(orderId), [orderId, subscribeOrder]);
  return null;
}

function renderOrderSubscription(orderId: string) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <LiveEventsProvider
        userId="ops-1"
        endpoint={WSS_ENDPOINT}
        getAccessToken={() => CALLER_JWT}
        transportFactory={(opts) =>
          createWebSocketTransport({ ...opts, WebSocketCtor: FakeWebSocket })
        }
      >
        <SubscribeOrderProbe orderId={orderId} />
      </LiveEventsProvider>
    </QueryClientProvider>,
  );
}

async function openAndAck(): Promise<FakeWebSocket> {
  const ws = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
  if (ws === undefined) throw new Error('the live transport opened no WebSocket');
  act(() => {
    ws.emitOpen();
    ws.emitFrame({ type: 'connection_ack', connectionTimeoutMs: 300_000 });
  });
  await act(async () => {
    await Promise.resolve();
  });
  return ws;
}

const INVALID_SEGMENTS: readonly { label: string; value: string }[] = [
  { label: 'leading dash', value: '-leading' },
  { label: 'trailing dash', value: 'trailing-' },
  { label: 'lone dash', value: '-' },
  { label: '51 characters', value: 'a'.repeat(51) },
  { label: 'slash-containing', value: 'po-1/extra' },
  { label: 'dot-containing', value: 'po.1' },
  { label: 'empty', value: '' },
  { label: 'wildcard', value: '*' },
  { label: 'percent-encoded slash', value: 'po-1%2Fextra' },
];

const VALID_SEGMENTS: readonly { label: string; value: string }[] = [
  { label: 'po-1', value: 'po-1' },
  { label: 'UUID-style', value: '123e4567-e89b-12d3-a456-426614174000' },
];

describe('studio__security__channel_segment_validation', () => {
  beforeEach(() => {
    FakeWebSocket.instances = [];
  });

  afterEach(() => {
    FakeWebSocket.instances = [];
  });

  it.each(INVALID_SEGMENTS)(
    'orderChannel/projectChannel/userChannel return null for $label',
    ({ value }) => {
      expect(orderChannel(value)).toBeNull();
      expect(projectChannel(value)).toBeNull();
      expect(userChannel(value)).toBeNull();
    },
  );

  it.each(VALID_SEGMENTS)('builds the channel paths for $label', ({ value }) => {
    expect(orderChannel(value)).toBe(`/orders/${value}`);
    expect(projectChannel(value)).toBe(`/projects/${value}`);
    expect(userChannel(value)).toBe(`/users/${value}/followups`);
    expect(userChannel(value, 'tasks')).toBe(`/users/${value}/tasks`);
  });

  it.each(INVALID_SEGMENTS)(
    'sends no subscribe frame for the invalid order id $label',
    async ({ value }) => {
      const { unmount } = renderOrderSubscription(value);
      const ws = await openAndAck();

      expect(ws.frames().filter((frame) => frame.type === 'subscribe')).toEqual([]);
      expect(ws.subscribedChannels()).toEqual([]);
      // Only the handshake frame was sent; the view falls back to the 30 s poll.
      expect(ws.frames().map((frame) => frame.type)).toEqual(['connection_init']);
      unmount();
    },
  );

  it.each(VALID_SEGMENTS)(
    'sends one subscribe frame for the valid order id $label with the caller JWT',
    async ({ value }) => {
      const { unmount } = renderOrderSubscription(value);
      const ws = await openAndAck();

      expect(ws.subscribedChannels()).toEqual([`/orders/${value}`]);
      const subscribeFrame = ws.frames().find((frame) => frame.type === 'subscribe');
      expect(subscribeFrame?.channel).toBe(`/orders/${value}`);
      expect(subscribeFrame?.authorization).toEqual({
        host: HTTP_HOST,
        Authorization: CALLER_JWT,
      });
      expect(JSON.stringify(ws.frames())).not.toMatch(/api[-_]?key/i);
      unmount();
    },
  );
});

/* -------------------------------------------------------------------------- */
/* Fallback poll bound (D1)                                                   */
/* -------------------------------------------------------------------------- */

describe('studio__security__fallback_poll_bound', () => {
  it('FALLBACK_POLL_MS is 30_000 and never faster', () => {
    expect(FALLBACK_POLL_MS).toBe(30_000);
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });

  it('the Studio and Portal projection hooks use FALLBACK_POLL_MS, never a hard-coded interval', () => {
    for (const file of [
      path.resolve(STUDIO_SRC, 'features/order-operations/queries.ts'),
      path.resolve(STUDIO_SRC, 'features/order-operations/deadLetterQueries.ts'),
      path.resolve(PORTAL_SRC, 'hooks/queries.ts'),
    ]) {
      const content = readFileSync(file, 'utf8');
      expect(content, `no FALLBACK_POLL_MS use in ${projectPath(file)}`).toMatch(
        /refetchInterval:\s*FALLBACK_POLL_MS/,
      );
      expect(content, `hard-coded refetchInterval in ${projectPath(file)}`).not.toMatch(
        /refetchInterval:\s*\d/,
      );
    }
  });
});

/* -------------------------------------------------------------------------- */
/* Dead-letter view source assertions (task 1.4; threat-model S4, S8, I3, I4, */
/* V-7, V-9)                                                                  */
/* -------------------------------------------------------------------------- */

describe('studio__security__dead_letter_source_assertions', () => {
  it('guards the dead-letter view, queries and format modules against dangerous HTML', () => {
    expect(/dangerouslySetInnerHTML\s*[:=]/.test('<div dangerouslySetInnerHTML={{ __html: x }} />')).toBe(
      true,
    );
    for (const name of ['DeadLetterScreen.tsx', 'deadLetterQueries.ts', 'deadLetterFormat.ts']) {
      expect(
        NO_DANGEROUS_HTML_FILES.map(projectPath),
        `dead-letter module missing from the guarded list: ${name}`,
      ).toContain(path.join('apps/studio/src/features/order-operations', name));
    }
    for (const file of DEAD_LETTER_FILES) {
      const content = readFileSync(file, 'utf8');
      expect(content, `empty dead-letter module: ${projectPath(file)}`).not.toBe('');
      expect(content, `dangerouslySetInnerHTML in ${projectPath(file)}`).not.toMatch(
        /dangerouslySetInnerHTML\s*[:=]/,
      );
    }
  });

  it('stores no token or secret in browser storage in the dead-letter modules', () => {
    expect(/\b(?:local|session)Storage\b/.test(['local', 'Storage.setItem(x)'].join(''))).toBe(true);
    for (const file of DEAD_LETTER_FILES) {
      const content = readFileSync(file, 'utf8');
      expect(content, `browser storage access in ${projectPath(file)}`).not.toMatch(
        /\b(?:local|session)Storage\b/,
      );
    }
  });

  it('calls the event-hub API only through the generated client, never a hand-written fetch', () => {
    expect(/\bfetch\s*\(/.test(['const res = await ', 'fetch', '(url)'].join(''))).toBe(true);
    expect(/\bfetch\s*\(/.test('const query = useQuery({ queryFn }); refetchInterval')).toBe(false);
    for (const file of DEAD_LETTER_FILES) {
      const content = readFileSync(file, 'utf8');
      expect(content, `hand-written fetch in ${projectPath(file)}`).not.toMatch(/\bfetch\s*\(/);
      expect(content, `interpolated dead-letter URL in ${projectPath(file)}`).not.toMatch(
        /\/deadLetter\/\$\{/,
      );
    }
    // A template-built URL sample proves the detector works.
    expect(`/deadLetter/\${id}`).toMatch(/\/deadLetter\/\$\{/);
  });

  it('passes the message id only as the generated client params.path.id', () => {
    const queries = readStudioSource('features/order-operations/deadLetterQueries.ts');
    expect(queries, 'detail read must use params.path.id').toMatch(
      /params:\s*\{\s*path:\s*\{\s*id:\s*messageId\s*\}/,
    );
    expect(queries, 'redrive command must use params.path.id').toMatch(
      /params:\s*\{\s*path:\s*\{\s*id:\s*variables\.messageId\s*\}/,
    );
    expect(queries).toMatch(/client\.GET\('\/deadLetter\/\{id\}',\s*\{\s*params:/);
    expect(queries).toMatch(/client\.POST\('\/deadLetter\/\{id\}\/redrive',/);
    // The id is never interpolated into a route string.
    expect(queries, 'message id interpolated into a URL').not.toMatch(/`\/deadLetter\/\$\{/);
  });

  it('logs no Authorization header or token in the dead-letter modules', () => {
    expect(/\bconsole\s*\./.test(['console', '.log(token)'].join(''))).toBe(true);
    for (const file of DEAD_LETTER_FILES) {
      const content = readFileSync(file, 'utf8');
      expect(content, `console logging in ${projectPath(file)}`).not.toMatch(/\bconsole\s*\./);
    }
  });

  it('reads no secret-shaped VITE_*KEY* environment variable in the dead-letter modules', () => {
    const detector = /VITE_[A-Z0-9_]*KEY/i;
    expect(detector.test(['VITE_EVENT_HUB_API', '_KEY'].join(''))).toBe(true);
    for (const file of DEAD_LETTER_FILES) {
      const content = readFileSync(file, 'utf8');
      expect(content, `key env in ${projectPath(file)}`).not.toMatch(detector);
    }
  });

  it('keeps the Vite proxy target environment variable out of every Studio browser source file', () => {
    const marker = ['GALAXY_EVENT_HUB', 'PROXY_TARGET'].join('_');
    const violations = walk(STUDIO_SRC)
      .filter((file) => readFileSync(file, 'utf8').includes(marker))
      .map(projectPath);
    expect(violations).toEqual([]);
  });

  it('gates the dead-letter route only by EVENT_OPERATOR_ROLES', () => {
    expect(EVENT_OPERATOR_ROLES).toEqual(['eventOperator', 'admin']);
    const rolesSource = readStudioSource('lib/roles.ts');
    expect(rolesSource).toMatch(
      /EVENT_OPERATOR_ROLES:\s*Role\[\]\s*=\s*\[\s*ROLES\.eventOperator,\s*ROLES\.admin\s*\]/,
    );

    const routerSource = readStudioSource('router.tsx');
    const routeBlock = /const deadLetterRoute = createRoute\(\{[\s\S]*?\n\}\);/.exec(routerSource)?.[0] ?? '';
    expect(routeBlock, 'deadLetterRoute is not registered in router.tsx').not.toBe('');
    expect(routeBlock).toMatch(/getParentRoute:\s*\(\)\s*=>\s*rootRoute/);
    expect(routeBlock).toMatch(/path:\s*'\/operations\/dead-letter'/);
    expect(routeBlock).toMatch(/validateSearch/);
    expect(routeBlock).toMatch(/messageId\.trim\(\)/);
    expect(routeBlock).toMatch(/component:\s*DeadLetterScreen/);
    // The router does not gate the dead-letter route itself; the screen wraps
    // its content in the fail-closed gate below.
    expect(routeBlock).not.toMatch(/RoleGate/);
    expect(routerSource).toMatch(/deadLetterRoute/);
    expect(routerSource).toMatch(/deadLetterRoute,/);

    const screenSource = readStudioSource('features/order-operations/DeadLetterScreen.tsx');
    expect(screenSource).toMatch(/<RoleGate\s+roles=\{EVENT_OPERATOR_ROLES\}>/);
    expect(screenSource, 'orderOperations must not gate the dead-letter view').not.toMatch(
      /ORDER_OPERATIONS_VIEW_ROLES|ROLES\.orderOperations/,
    );
  });
});

describe('studio__security__dead_letter_role_gate', () => {
  it.each([
    ['orderOperations', { sub: 'ops-1', groups: ['orderOperations'], email: 'ops@galaxy.test' }],
    ['legacy order-operations', { sub: 'ops-2', groups: ['order-operations'], email: 'legacy@galaxy.test' }],
    ['catalogManager', { sub: 'u-2', groups: ['catalogManager'], email: 'catalog@galaxy.test' }],
    ['integrationEngineer', { sub: 'u-3', groups: ['integrationEngineer'], email: 'ie@galaxy.test' }],
  ])('refuses %s at /operations/dead-letter with zero event-hub reads', async (_label, user) => {
    const dl1 = deadLetterFixture({ id: 'dl-1' });
    const rendered = await renderStudioRoute('/operations/dead-letter', {
      user,
      endpoint: null,
      clients: {
        GET: async (requestPath) =>
          requestPath === '/deadLetter' ? { data: [dl1] } : { data: [] },
      },
    });

    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    const message = screen.getByTestId('access-refused-message');
    expect(message).toHaveTextContent(/eventOperator/);
    expect(message).toHaveTextContent(/admin/);
    expect(rendered.router.state.location.pathname).toBe('/operations/dead-letter');
    expect(rendered.calls).toHaveLength(0);
    expect(screen.queryByTestId('dead-letter-screen')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-row-dl-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dead-letter-detail')).not.toBeInTheDocument();
    rendered.unmount();
  });
});
