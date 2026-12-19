/**
 * Task 10.6 — AppSync subscription wiring (TM-1 frontend side).
 *
 * Verifies: NO AppSync events API key exists in the frontend source or env
 * (the shared key is publish-side/Lambda-only); the subscription setup hands
 * the caller's Cognito JWT to the AppSync Events Lambda authorizer (never a
 * shared key); the cache-invalidation map is covered per event type; and the
 * fallback poll is never faster than 30 s (O-1).
 */
import { describe, expect, it, vi } from 'vitest';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import path from 'node:path';
import { renderHook, waitFor, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { createWebSocketTransport, type WebSocketLike, type LiveEvent } from '@/lib/events/transport';
import { queryKeysForEvent, applyEventToCache, EVENT_TYPES, FALLBACK_POLL_MS } from '@/lib/events/invalidation';
import { LiveEventsProvider, useLiveEvents } from '@/lib/events/LiveEventsProvider';
import { fakeTransport } from '@/test/helpers';

const SRC = path.resolve(import.meta.dirname, '..');

function walk(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir)) {
    const full = path.join(dir, entry);
    if (statSync(full).isDirectory()) out.push(...walk(full));
    else if (/\.(ts|tsx)$/.test(entry)) out.push(full);
  }
  return out;
}

describe('AppSync subscription wiring (task 10.6, TM-1)', () => {
  it('no AppSync events API key exists anywhere in the frontend source', () => {
    const files = walk(SRC);
    expect(files.length).toBeGreaterThan(0);
    for (const file of files) {
      const content = readFileSync(file, 'utf8');
      // No key assignment/identifier in any form (comments may mention the
      // policy in prose — the words "API key" are fine; a key assignment is not).
      expect(content, `API key material in ${file}`).not.toMatch(/api[_-]?key\s*[:=]/i);
      expect(content, `API key material in ${file}`).not.toMatch(/VITE_APPSYNC[A-Z_]*KEY/i);
    }
  });

  it('the subscription setup passes the caller JWT to the authorizer (connection_init)', async () => {
    const sent: string[] = [];
    // A WebSocket fake that fires `open` on registration so the transport's
    // handshake completes deterministically.
    class HandshakeWebSocket implements WebSocketLike {
      readyState = 1;
      send(data: string): void {
        sent.push(data);
      }
      close(): void {}
      addEventListener(type: string, listener: (ev: { data?: string }) => void): void {
        if (type === 'open') queueMicrotask(() => listener({}));
      }
      removeEventListener(): void {}
    }

    const transport = createWebSocketTransport({
      endpoint: 'wss://events.example.test',
      getAccessToken: () => 'caller-cognito-jwt',
      WebSocketCtor: HandshakeWebSocket as unknown as new (url: string, protocols?: string | string[]) => WebSocketLike,
    });
    await transport.connect();
    await vi.waitFor(() => {
      expect(sent.some((m) => m.includes('connection_init'))).toBe(true);
    });
    const init = sent.map((m) => JSON.parse(m) as { type: string; payload?: { token?: string } }).find((m) => m.type === 'connection_init');
    // The JWT goes to the Lambda authorizer — and NO api key does.
    expect(init?.payload?.token).toBe('caller-cognito-jwt');
    expect(JSON.stringify(init)).not.toMatch(/api[_-]?key/i);
  });

  it('the invalidation map covers every event type per the design', () => {
    const ctx = { userId: 'pm-1' };

    // assignment → queue rows + owner display + BOTH users' follow-ups.
    const assignment = queryKeysForEvent(
      {
        type: EVENT_TYPES.projectAssignmentChange,
        subject: 'proj-1',
        data: {
          customerProjectId: 'proj-1',
          assignment: { previousOwnerUserId: 'pm-1', ownerUserId: 'pm-2', mode: 'claim', actorUserId: 'pm-2' },
        },
      },
      ctx,
    );
    expect(assignment).toContainEqual(['queue']);
    expect(assignment).toContainEqual(['project', 'proj-1']);
    expect(assignment).toContainEqual(['followUps', 'pm-1']);
    expect(assignment).toContainEqual(['followUps', 'pm-2']);

    // task assignment → the two users' follow-ups + the project's task list.
    const taskEvent = queryKeysForEvent(
      {
        type: EVENT_TYPES.taskAssignmentChange,
        subject: 't-1',
        data: { projectTaskId: 't-1', customerProjectId: 'proj-1', action: 'transferred', previousOwnerUserId: 'pm-1', ownerUserId: 'pm-2' },
      },
      ctx,
    );
    expect(taskEvent).toContainEqual(['projectTasks', 'proj-1']);
    expect(taskEvent).toContainEqual(['followUps', 'pm-1']);
    expect(taskEvent).toContainEqual(['followUps', 'pm-2']);

    // checklist → the project's checklist panel + gate indication via refetch.
    const checklistEvent = queryKeysForEvent(
      {
        type: EVENT_TYPES.checklistStateChange,
        subject: 'cl-1',
        data: { projectChecklistId: 'cl-1', customerProjectId: 'proj-1', kind: 'handoff', projectChecklistItemId: 'ci-1', state: 'complete', completedByUserId: 'pm-1' },
      },
      ctx,
    );
    expect(checklistEvent).toContainEqual(['checklists', 'proj-1']);
    expect(checklistEvent).toContainEqual(['project', 'proj-1']);
  });

  it('applyEventToCache invalidates the mapped queries', async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    queryClient.setQueryData(['queue'], [{ id: 'proj-1' }]);
    applyEventToCache(
      { type: EVENT_TYPES.projectAssignmentChange, subject: 'proj-1', data: { customerProjectId: 'proj-1', assignment: { ownerUserId: 'pm-2', actorUserId: 'pm-2' } } },
      queryClient,
      { userId: 'pm-1' },
    );
    expect(invalidateSpy).toHaveBeenCalled();
    const keys = invalidateSpy.mock.calls.map((c) => (c[0] as { queryKey?: string[] }).queryKey);
    expect(keys).toContainEqual(['queue']);
  });

  it('the fallback poll is never faster than 30 s (O-1)', () => {
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });

  it('the provider subscribes the user follow-ups channel and applies events', async () => {
    const fake = fakeTransport(() => 'jwt');
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <LiveEventsProvider
          userId="pm-1"
          endpoint="wss://events.test"
          getAccessToken={() => 'jwt'}
          transportFactory={() => fake.transport}
        >
          {children}
        </LiveEventsProvider>
      </QueryClientProvider>
    );
    const { result } = renderHook(() => useLiveEvents(), { wrapper });
    await waitFor(() => {
      expect(result.current.connectionState).toBe('connected');
    });
    // The user's own channel is subscribed at connect.
    expect(fake.state.subscriptions.some((s) => s.paths.includes('/users/pm-1/followups'))).toBe(true);
    // The JWT reached the transport's connect (authorizer input).
    expect(fake.state.tokens).toContain('jwt');

    // A project subscription rides the same transport.
    const unsub = result.current.subscribeProject('proj-9');
    expect(fake.state.subscriptions.some((s) => s.paths.includes('/projects/proj-9'))).toBe(true);
    unsub();

    // An event on the channel is delivered to subscribers.
    const event: LiveEvent = { type: EVENT_TYPES.projectAssignmentChange, subject: 'proj-1', data: { customerProjectId: 'proj-1' } };
    act(() => {
      fake.emit(event);
    });
    expect(result.current.lastEventAt).toBeTypeOf('number');
  });
});