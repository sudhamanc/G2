/**
 * Cache-invalidation map (design › UI › Live updates) + the fallback poll
 * interval. Query keys used across the portal:
 *
 *   ['queue']                     unassigned queue
 *   ['followUps', userId]         a user's follow-up aggregate
 *   ['project', projectId]        project detail (gate indication refetches)
 *   ['projectTasks', projectId]   a project's task list
 *   ['checklists', projectId]     a project's checklist panels
 *   ['overdue']                   overdue tasks (caller-scoped)
 *   ['oversight']                 PGM oversight list
 */
import type { QueryClient } from '@tanstack/react-query';
import type { LiveEvent } from './transport';

/**
 * Fallback poll interval — NEVER faster than 30 s (galaxy-ui skill; task
 * 10.1/10.6). Build note O-1 (threat-model §7): the view makes NO
 * event-only-liveness claim for the whole queue — a viewer who does not cover
 * a project's customer cannot receive that project's channel events, so
 * third-party queue removals for such rows ride this fallback poll (and the
 * follow-ups channel).
 */
export const FALLBACK_POLL_MS = 30_000;

export const EVENT_TYPES = {
  projectAssignmentChange: 'galaxy.project-management.CustomerProjectAssignmentChangeEvent',
  taskAssignmentChange: 'galaxy.project-management.ProjectTaskAssignmentChangeEvent',
  checklistStateChange: 'galaxy.project-management.ProjectChecklistStateChangeEvent',
  projectCreate: 'galaxy.project-management.CustomerProjectCreateEvent',
  projectStateChange: 'galaxy.project-management.CustomerProjectStateChangeEvent',
} as const;

export interface InvalidationContext {
  /** The signed-in caller's sub (their own follow-ups channel/query). */
  userId: string;
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

/**
 * Map one live event to the query keys it invalidates. Pure function — unit
 * tested per event type (task 10.6).
 */
export function queryKeysForEvent(event: LiveEvent, ctx: InvalidationContext): string[][] {
  const data = (event.data ?? {}) as Record<string, unknown>;
  const keys: string[][] = [];
  const push = (key: string[], ...extra: string[]) => keys.push([...key, ...extra]);

  switch (event.type) {
    case EVENT_TYPES.projectAssignmentChange: {
      const projectId = str(data.customerProjectId) ?? event.subject;
      const assignment = (data.assignment ?? {}) as Record<string, unknown>;
      // assignment → queue rows + the project's owner display + BOTH users'
      // follow-ups (previous owner loses it, new owner gains it).
      if (projectId) push(['project', projectId]);
      push(['queue']);
      push(['oversight']);
      const actor = str(assignment.actorUserId);
      if (actor) push(['followUps', actor]);
      const previous = str(assignment.previousOwnerUserId);
      if (previous) push(['followUps', previous]);
      const owner = str(assignment.ownerUserId);
      if (owner) push(['followUps', owner]);
      break;
    }
    case EVENT_TYPES.taskAssignmentChange: {
      const projectId = str(data.customerProjectId);
      // task assignment → the two users' follow-ups + the project's task list.
      if (projectId) {
        push(['projectTasks', projectId]);
        push(['project', projectId]);
      }
      push(['overdue']);
      const previous = str(data.previousOwnerUserId);
      if (previous) push(['followUps', previous]);
      const owner = str(data.ownerUserId);
      if (owner) push(['followUps', owner]);
      break;
    }
    case EVENT_TYPES.checklistStateChange: {
      const projectId = str(data.customerProjectId);
      // checklist → the project's checklist panel + gate indication via a
      // project refetch (readiness has no event of its own — design D6/Risk).
      if (projectId) {
        push(['checklists', projectId]);
        push(['project', projectId]);
        push(['followUps', ctx.userId]);
      }
      break;
    }
    case EVENT_TYPES.projectCreate:
    case EVENT_TYPES.projectStateChange: {
      // Delivered project events keep the queue/oversight/project views live.
      push(['queue']);
      push(['oversight']);
      const projectId = str(data.customerProjectId) ?? event.subject;
      if (projectId) push(['project', projectId]);
      break;
    }
    default:
      // Unknown event types invalidate nothing specific; the ≤30 s fallback
      // poll keeps every view eventually consistent (O-1).
      break;
  }
  return keys;
}

/** Apply one event to the query cache (invalidate the mapped keys). */
export function applyEventToCache(event: LiveEvent, queryClient: QueryClient, ctx: InvalidationContext): void {
  for (const key of queryKeysForEvent(event, ctx)) {
    queryClient.invalidateQueries({ queryKey: key });
  }
}