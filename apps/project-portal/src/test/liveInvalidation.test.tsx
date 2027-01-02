/**
 * Task 3.3 — Portal invalidation map extension (design LLD-D3 / Portal
 * invalidation map; threat-model S5, T4, T5, T6, I2, D1).
 *
 * Verifies:
 * - the three new event types from the consumed product-ordering and
 *   project-management asyncapi contracts;
 * - new mappings scoped by the subscription's `projectId` (project channel),
 *   and no keys when `projectId` is absent (user follow-ups channel);
 * - the existing mappings stay unchanged, with project create/state change
 *   additionally invalidating the project's sites and milestones when the
 *   event's project id is known;
 * - the new events invalidate only — no `patchEventCache` writes (the
 *   projection re-read is authoritative);
 * - `FALLBACK_POLL_MS` is re-exported from `@galaxy/ui-kit` and equals
 *   30 000 ms (never faster).
 */
import { describe, expect, it, vi } from 'vitest';
import { QueryClient } from '@tanstack/react-query';
import {
  EVENT_TYPES,
  FALLBACK_POLL_MS,
  applyEventToCache,
  patchEventCache,
  queryKeysForEvent,
  type InvalidationContext,
} from '@/lib/events/invalidation';
import { FALLBACK_POLL_MS as UI_KIT_FALLBACK_POLL_MS } from '@galaxy/ui-kit';
import type { LiveEvent } from '@/lib/events/transport';

const USER_CTX: InvalidationContext = { userId: 'pm-1' };
const PROJECT_CTX: InvalidationContext = { userId: 'pm-1', projectId: 'proj-1' };

/** Order-independent exact comparison of invalidation keys (catches extras,
 *  missing keys and duplicates). */
function expectKeys(actual: string[][], expected: string[][]): void {
  const normalize = (keys: string[][]): string[] =>
    keys.map((key) => JSON.stringify(key)).sort();
  expect(normalize(actual)).toEqual(normalize(expected));
}

describe('EVENT_TYPES (task 3.3)', () => {
  it('keeps every existing event type string unchanged', () => {
    expect(EVENT_TYPES).toMatchObject({
      projectAssignmentChange: 'galaxy.project-management.CustomerProjectAssignmentChangeEvent',
      taskAssignmentChange: 'galaxy.project-management.ProjectTaskAssignmentChangeEvent',
      checklistStateChange: 'galaxy.project-management.ProjectChecklistStateChangeEvent',
      projectCreate: 'galaxy.project-management.CustomerProjectCreateEvent',
      projectStateChange: 'galaxy.project-management.CustomerProjectStateChangeEvent',
      documentCreate: 'galaxy.project-management.DocumentCreateEvent',
      documentVersionCreate: 'galaxy.project-management.DocumentVersionCreateEvent',
      noteCreate: 'galaxy.project-management.NoteCreateEvent',
      noteDelete: 'galaxy.project-management.NoteDeleteEvent',
    });
  });

  it('adds the product-ordering and milestone event types from the asyncapi contracts', () => {
    expect(EVENT_TYPES.productOrderStateChange).toBe(
      'galaxy.product-ordering.ProductOrderStateChangeEvent',
    );
    expect(EVENT_TYPES.cancelProductOrderStateChange).toBe(
      'galaxy.product-ordering.CancelProductOrderStateChangeEvent',
    );
    expect(EVENT_TYPES.milestoneStateChange).toBe(
      'galaxy.project-management.MilestoneStateChangeEvent',
    );
  });
});

describe('product-order state change mapping', () => {
  const event: LiveEvent = {
    type: EVENT_TYPES.productOrderStateChange,
    subject: 'po-2',
    orderId: 'po-2',
    data: { event: { productOrder: { id: 'po-2', state: 'inProgress' } } },
  };

  it('with projectId invalidates project sites, milestones and project', () => {
    expectKeys(queryKeysForEvent(event, PROJECT_CTX), [
      ['projectSites', 'proj-1'],
      ['projectMilestones', 'proj-1'],
      ['project', 'proj-1'],
      ['umbrellaRollup', 'proj-1'],
      ['productOrder', 'po-2'],
    ]);
  });

  it('without projectId maps to no keys (user follow-ups channel)', () => {
    expect(queryKeysForEvent(event, USER_CTX)).toEqual([]);
    expect(queryKeysForEvent(event, { userId: 'pm-1', projectId: null })).toEqual([]);
    expect(queryKeysForEvent(event, { userId: 'pm-1', projectId: '' })).toEqual([]);
  });

  it('derives keys only from the subscription projectId, never the event payload', () => {
    const spoofed: LiveEvent = {
      ...event,
      data: { customerProjectId: 'proj-2', event: { productOrder: { id: 'po-2', state: 'inProgress' } } },
    };
    const keys = queryKeysForEvent(spoofed, PROJECT_CTX);
    expectKeys(keys, [
      ['projectSites', 'proj-1'],
      ['projectMilestones', 'proj-1'],
      ['project', 'proj-1'],
      ['umbrellaRollup', 'proj-1'],
      ['productOrder', 'po-2'],
    ]);
    expect(keys.some((key) => key.includes('proj-2'))).toBe(false);
  });
});

describe('product-order cancellation state change mapping', () => {
  const event: LiveEvent = {
    type: EVENT_TYPES.cancelProductOrderStateChange,
    subject: 'po-1',
    orderId: 'po-1',
    data: {
      event: {
        cancelProductOrder: {
          id: 'co-1',
          state: 'done',
          productOrder: { id: 'po-1' },
        },
      },
    },
  };

  it('with projectId invalidates project sites, milestones and project', () => {
    expectKeys(queryKeysForEvent(event, PROJECT_CTX), [
      ['projectSites', 'proj-1'],
      ['projectMilestones', 'proj-1'],
      ['project', 'proj-1'],
      ['umbrellaRollup', 'proj-1'],
      ['productOrder', 'po-1'],
    ]);
  });

  it('without projectId maps to no keys', () => {
    expect(queryKeysForEvent(event, USER_CTX)).toEqual([]);
    expect(queryKeysForEvent(event, { userId: 'pm-1', projectId: null })).toEqual([]);
  });
});

describe('milestone state change mapping', () => {
  const event: LiveEvent = {
    type: EVENT_TYPES.milestoneStateChange,
    subject: 'ms-2',
    orderId: 'po-2',
    data: {
      event: {
        milestone: {
          id: 'ms-2',
          state: 'pending',
          jeopardy: true,
          jeopardyReason: 'Order item oi-9 is in jeopardy',
        },
      },
    },
  };

  it('with projectId invalidates only the project milestones', () => {
    expect(queryKeysForEvent(event, PROJECT_CTX)).toEqual([['projectMilestones', 'proj-1']]);
  });

  it('without projectId maps to no keys even though the subject names a milestone', () => {
    expect(queryKeysForEvent(event, USER_CTX)).toEqual([]);
    expect(queryKeysForEvent(event, { userId: 'pm-1', projectId: null })).toEqual([]);
    expect(queryKeysForEvent(event, { userId: 'pm-1', projectId: '' })).toEqual([]);
  });
});

describe('existing mapping regression', () => {
  it('project assignment keeps queue, oversight, project and the actor/owner follow-ups', () => {
    const keys = queryKeysForEvent(
      {
        type: EVENT_TYPES.projectAssignmentChange,
        subject: 'proj-1',
        data: {
          customerProjectId: 'proj-1',
          assignment: {
            previousOwnerUserId: 'pm-1',
            ownerUserId: 'pm-2',
            mode: 'claim',
            actorUserId: 'pm-3',
          },
        },
      },
      USER_CTX,
    );
    expectKeys(keys, [
      ['project', 'proj-1'],
      ['groupQueue'],
      ['queue'],
      ['oversight'],
      ['followUps', 'pm-3'],
      ['followUps', 'pm-1'],
      ['followUps', 'pm-2'],
    ]);
  });

  it('task assignment keeps follow-ups, overdue, project tasks and project', () => {
    const keys = queryKeysForEvent(
      {
        type: EVENT_TYPES.taskAssignmentChange,
        subject: 't-1',
        data: {
          projectTaskId: 't-1',
          customerProjectId: 'proj-1',
          action: 'transferred',
          previousOwnerUserId: 'pm-1',
          ownerUserId: 'pm-2',
        },
      },
      USER_CTX,
    );
    expectKeys(keys, [
      ['projectTasks', 'proj-1'],
      ['project', 'proj-1'],
      ['overdue'],
      ['followUps', 'pm-1'],
      ['followUps', 'pm-2'],
    ]);
  });

  it('checklist state change keeps checklist panel, project and caller follow-ups', () => {
    const keys = queryKeysForEvent(
      {
        type: EVENT_TYPES.checklistStateChange,
        subject: 'cl-1',
        data: {
          projectChecklistId: 'cl-1',
          customerProjectId: 'proj-1',
          kind: 'handoff',
          projectChecklistItemId: 'ci-1',
          state: 'complete',
          completedByUserId: 'pm-1',
        },
      },
      USER_CTX,
    );
    expectKeys(keys, [
      ['checklists', 'proj-1'],
      ['project', 'proj-1'],
      ['followUps', 'pm-1'],
    ]);
  });

  it('project create and state change additionally invalidate the known project sites and milestones', () => {
    for (const type of [EVENT_TYPES.projectCreate, EVENT_TYPES.projectStateChange]) {
      expectKeys(queryKeysForEvent({ type, subject: 'proj-1', data: {} }, USER_CTX), [
        ['queue'],
        ['oversight'],
        ['project', 'proj-1'],
        ['projectSites', 'proj-1'],
        ['projectMilestones', 'proj-1'],
      ]);
      expectKeys(
        queryKeysForEvent(
          { type, subject: 'ignored', data: { customerProjectId: 'proj-2' } },
          USER_CTX,
        ),
        [
          ['queue'],
          ['oversight'],
          ['project', 'proj-2'],
          ['projectSites', 'proj-2'],
          ['projectMilestones', 'proj-2'],
        ],
      );
    }
  });

  it('project create and state change invalidate no sites or milestones when no project id is known', () => {
    for (const type of [EVENT_TYPES.projectCreate, EVENT_TYPES.projectStateChange]) {
      expectKeys(queryKeysForEvent({ type, data: {} }, USER_CTX), [['queue'], ['oversight']]);
    }
  });

  it('document and note mappings stay unchanged', () => {
    expectKeys(
      queryKeysForEvent(
        {
          type: EVENT_TYPES.documentCreate,
          subject: 'doc-a',
          data: { document: { id: 'doc-a', customerProjectId: 'proj-1' } },
        },
        USER_CTX,
      ),
      [['docRequirementStatus', 'proj-1']],
    );
    expectKeys(
      queryKeysForEvent(
        {
          type: EVENT_TYPES.documentVersionCreate,
          subject: 'doc-a',
          data: { document: { id: 'doc-a', version: 2, customerProjectId: 'proj-1' } },
        },
        USER_CTX,
      ),
      [
        ['docRequirementStatus', 'proj-1'],
        ['document', 'doc-a'],
        ['documentVersions', 'doc-a'],
      ],
    );
    expect(queryKeysForEvent({ type: EVENT_TYPES.noteCreate, subject: 'note-1', data: {} }, USER_CTX)).toEqual([]);
    expect(queryKeysForEvent({ type: EVENT_TYPES.noteDelete, subject: 'note-1', data: {} }, USER_CTX)).toEqual([]);
  });

  it('unknown event types still map to no keys', () => {
    expect(
      queryKeysForEvent(
        { type: 'galaxy.orchestration.PlanItemStateChangeEvent', subject: 'pi-2', data: {} },
        PROJECT_CTX,
      ),
    ).toEqual([]);
  });
});

describe('assignment event with user-group ownership (task 5.1)', () => {
  /** Assignment payload with every owner field present (nulls explicit, per the asyncapi contract). */
  function groupAssignmentEvent(assignment: Record<string, unknown>): LiveEvent {
    return {
      type: EVENT_TYPES.projectAssignmentChange,
      subject: 'proj-1',
      data: { customerProjectId: 'proj-1', assignment },
    };
  }

  it('a group assignment event invalidates project, queue, groupQueue and oversight, never a group follow-ups key', () => {
    const event = groupAssignmentEvent({
      previousOwnerUserId: null,
      previousOwnerGroupId: null,
      ownerUserId: null,
      ownerGroupId: 'g-1',
      mode: 'assign',
      actorUserId: 'galaxy-admin',
    });
    const keys = queryKeysForEvent(event, USER_CTX);

    expectKeys(keys, [
      ['project', 'proj-1'],
      ['groupQueue'],
      ['queue'],
      ['oversight'],
      ['followUps', 'galaxy-admin'],
    ]);
    // A group id never becomes a follow-ups key: there is no /users/{groupId}/followups channel.
    expect(keys.some((key) => key[0] === 'followUps' && key[1] === 'g-1')).toBe(false);
    expect(keys.flat()).not.toContain('g-1');
  });

  it('a group-to-group transfer invalidates groupQueue, queue and project and neither group follow-ups', () => {
    const event = groupAssignmentEvent({
      previousOwnerUserId: null,
      previousOwnerGroupId: 'g-1',
      ownerUserId: null,
      ownerGroupId: 'g-2',
      mode: 'transfer',
      actorUserId: 'galaxy-admin',
    });
    const keys = queryKeysForEvent(event, PROJECT_CTX);

    expectKeys(keys, [
      ['project', 'proj-1'],
      ['groupQueue'],
      ['queue'],
      ['oversight'],
      ['followUps', 'galaxy-admin'],
    ]);
    expect(keys.flat()).not.toContain('g-1');
    expect(keys.flat()).not.toContain('g-2');
  });

  it('a claim from a group queue skips null owner ids and keeps the claimant follow-ups', () => {
    const event = groupAssignmentEvent({
      previousOwnerUserId: null,
      previousOwnerGroupId: 'g-1',
      ownerUserId: 'pm-2',
      ownerGroupId: null,
      mode: 'claim',
      actorUserId: 'pm-3',
    });
    const keys = queryKeysForEvent(event, USER_CTX);

    expectKeys(keys, [
      ['project', 'proj-1'],
      ['groupQueue'],
      ['queue'],
      ['oversight'],
      ['followUps', 'pm-3'],
      ['followUps', 'pm-2'],
    ]);
    expect(keys.flat()).not.toContain('g-1');
    // Null owner fields are skipped: every key segment is a non-empty string.
    expect(keys.every((key) => key.every((segment) => typeof segment === 'string' && segment.length > 0))).toBe(true);
  });

  it('applyEventToCache invalidates groupQueue, queue and project for a group assignment and patches nothing', () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(['groupQueue'], [{ id: 'proj-1', ownerGroupId: 'g-1' }]);
    queryClient.setQueryData(['queue'], []);
    queryClient.setQueryData(['project', 'proj-1'], { id: 'proj-1', ownerGroupId: 'g-1' });
    const setQueryData = vi.spyOn(queryClient, 'setQueryData');
    const invalidateQueries = vi.spyOn(queryClient, 'invalidateQueries');

    applyEventToCache(
      groupAssignmentEvent({
        previousOwnerUserId: null,
        previousOwnerGroupId: null,
        ownerUserId: null,
        ownerGroupId: 'g-1',
        mode: 'assign',
        actorUserId: 'galaxy-admin',
      }),
      queryClient,
      USER_CTX,
    );

    expect(setQueryData).not.toHaveBeenCalled();
    const keys = invalidateQueries.mock.calls.map(
      (call) => (call[0] as { queryKey?: string[] }).queryKey,
    ) as string[][];
    expectKeys(keys, [
      ['project', 'proj-1'],
      ['groupQueue'],
      ['queue'],
      ['oversight'],
      ['followUps', 'galaxy-admin'],
    ]);
    expect(keys).toContainEqual(['groupQueue']);
    expect(keys).toContainEqual(['queue']);
    expect(keys).toContainEqual(['project', 'proj-1']);
    expect(keys.some((key) => key[0] === 'followUps' && key[1] === 'g-1')).toBe(false);
    expect(queryClient.getQueryState(['groupQueue'])?.isInvalidated).toBe(true);
  });
});

describe('new event types invalidate only — no cache patch', () => {
  const events: { name: string; event: LiveEvent; expectedKeys: string[][] }[] = [
    {
      name: 'ProductOrderStateChangeEvent',
      event: {
        type: EVENT_TYPES.productOrderStateChange,
        subject: 'po-2',
        orderId: 'po-2',
        data: { event: { productOrder: { id: 'po-2', state: 'inProgress' } } },
      },
      expectedKeys: [
        ['projectSites', 'proj-1'],
        ['projectMilestones', 'proj-1'],
        ['project', 'proj-1'],
        ['umbrellaRollup', 'proj-1'],
        ['productOrder', 'po-2'],
      ],
    },
    {
      name: 'CancelProductOrderStateChangeEvent',
      event: {
        type: EVENT_TYPES.cancelProductOrderStateChange,
        subject: 'po-1',
        orderId: 'po-1',
        data: {
          event: {
            cancelProductOrder: { id: 'co-1', state: 'done', productOrder: { id: 'po-1' } },
          },
        },
      },
      expectedKeys: [
        ['projectSites', 'proj-1'],
        ['projectMilestones', 'proj-1'],
        ['project', 'proj-1'],
        ['umbrellaRollup', 'proj-1'],
        ['productOrder', 'po-1'],
      ],
    },
    {
      name: 'MilestoneStateChangeEvent',
      event: {
        type: EVENT_TYPES.milestoneStateChange,
        subject: 'ms-2',
        orderId: 'po-2',
        data: {
          event: {
            milestone: {
              id: 'ms-2',
              state: 'pending',
              jeopardy: true,
              jeopardyReason: 'Order item oi-9 is in jeopardy',
            },
          },
        },
      },
      expectedKeys: [['projectMilestones', 'proj-1']],
    },
  ];

  function seedProjectCache(queryClient: QueryClient): void {
    queryClient.setQueryData(['project', 'proj-1'], {
      id: 'proj-1',
      name: 'Project proj-1',
      state: 'active',
    });
    queryClient.setQueryData(['projectSites', 'proj-1'], [
      { id: 'site-a', customerProjectId: 'proj-1', rolledUpStatus: 'inProgress' },
    ]);
    queryClient.setQueryData(['projectMilestones', 'proj-1'], [
      { id: 'ms-2', customerProjectId: 'proj-1', state: 'pending', jeopardy: false },
    ]);
  }

  for (const { name, event, expectedKeys } of events) {
    it(`${name}: patchEventCache leaves the cached projections untouched`, () => {
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      seedProjectCache(queryClient);
      const before = {
        project: queryClient.getQueryData(['project', 'proj-1']),
        sites: queryClient.getQueryData(['projectSites', 'proj-1']),
        milestones: queryClient.getQueryData(['projectMilestones', 'proj-1']),
      };
      const setQueryData = vi.spyOn(queryClient, 'setQueryData');

      patchEventCache(event, queryClient);

      expect(setQueryData).not.toHaveBeenCalled();
      expect(queryClient.getQueryData(['project', 'proj-1'])).toBe(before.project);
      expect(queryClient.getQueryData(['projectSites', 'proj-1'])).toBe(before.sites);
      expect(queryClient.getQueryData(['projectMilestones', 'proj-1'])).toBe(before.milestones);
    });

    it(`${name}: applyEventToCache invalidates only the mapped keys and writes nothing`, () => {
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      seedProjectCache(queryClient);
      const setQueryData = vi.spyOn(queryClient, 'setQueryData');
      const invalidateQueries = vi.spyOn(queryClient, 'invalidateQueries');

      applyEventToCache(event, queryClient, PROJECT_CTX);

      expect(setQueryData).not.toHaveBeenCalled();
      const keys = invalidateQueries.mock.calls.map(
        (call) => (call[0] as { queryKey?: string[] }).queryKey,
      );
      expectKeys(keys as string[][], expectedKeys);
    });
  }
});

describe('FALLBACK_POLL_MS re-export (task 3.3)', () => {
  it('equals the ui-kit constant of 30 000 ms and is never faster', () => {
    expect(FALLBACK_POLL_MS).toBe(30_000);
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
    expect(FALLBACK_POLL_MS).toBe(UI_KIT_FALLBACK_POLL_MS);
  });

  it('re-exports the ui-kit binding rather than defining its own value', async () => {
    vi.resetModules();
    vi.doMock('@galaxy/ui-kit', async (importOriginal) => {
      const actual = await importOriginal<typeof import('@galaxy/ui-kit')>();
      return { ...actual, FALLBACK_POLL_MS: 31_337 };
    });
    try {
      const fresh = await import('@/lib/events/invalidation');
      expect(fresh.FALLBACK_POLL_MS).toBe(31_337);
    } finally {
      vi.doUnmock('@galaxy/ui-kit');
      vi.resetModules();
    }
  });
});
