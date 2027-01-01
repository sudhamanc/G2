/**
 * Cache-invalidation map (design › UI › Live updates) + the fallback poll
 * interval. Query keys used across the portal:
 *
 *   ['queue']                     unassigned queue
 *   ['groupQueue', groupId?]      a user group's queue of waiting projects
 *   ['followUps', userId]         a user's follow-up aggregate
 *   ['project', projectId]        project detail (gate indication refetches)
 *   ['assignmentTargets', scopeId, kind, search]  eligible assignment targets (live search)
 *   ['projectSites', projectId]   a project's site/service roll-up status
 *   ['projectMilestones', projectId]  a project's milestones
 *   ['projectTasks', projectId]   a project's task list
 *   ['checklists', projectId]     a project's checklist panels
 *   ['overdue']                   overdue tasks (caller-scoped)
 *   ['oversight']                 PGM oversight list
 *   ['documents', projectId, t]   documents list (t = type filter or '')
 *   ['document', documentId]      one document header
 *   ['documentVersions', docId]   a document's version history
 *   ['docRequirementStatus', projectId, site]  required-document status
 *   ['notes', projectId, site, order]         notes for one target
 *   ['hierarchyGroups', projectId]            rollout groups of a project
 *   ['hierarchyReleases', projectId]          releases of a project
 *   ['projectSites', projectId]               sites (release state, change path, services, roll-up)
 *   ['umbrellaRollup', projectId]             umbrella order(s) + child orders
 *
 * The hierarchy events (change add-project-hierarchy-model, task 6.2) invalidate
 * the hierarchy projections: the two rollout-group events → groups; the two
 * release events → releases (a release state change also → sites, because the
 * release command moves its sites unreleased → released); `ProjectSiteStateChangeEvent`
 * → sites, releases and groups (their member-site badges show the release
 * state); and the umbrella roll-up — emitted on the existing
 * `galaxy.product-ordering.ProductOrderStateChangeEvent` type (no new type) —
 * invalidates the umbrella roll-up, the sites and the project projection. The
 * group/release/site *state-change* payloads carry no `customerProjectId`, so
 * they invalidate by key-family prefix; the create events carry the full
 * resource (`customerProjectId`) and scope the key to its project. The ≤30 s
 * fallback poll stays the backstop for anything not covered.
 *
 * The four document/note events (change add-project-documents-and-notes,
 * task 6.6) PATCH the cache directly — `DocumentCreateEvent` appends to the
 * documents list (the server serves it `created_at` ascending, oldest first),
 * `DocumentVersionCreateEvent` bumps the version badge,
 * `NoteCreateEvent`/`NoteDeleteEvent` patch the matching notes panel by
 * target — so a second viewer sees the change without a reload; the required-
 * document status (computed from documents) invalidates alongside.
 *
 * The project-ordering and milestone events (change add-vertical-slice-ui,
 * task 3.3) are invalidation triggers only — the projection re-read is
 * authoritative (LLD-D3), so they have no `patchEventCache` case. Their keys
 * are scoped by `ctx.projectId` (the `/projects/{projectId}` subscription);
 * when the event arrives on the user follow-ups channel no project id is
 * known and they map to no keys (threat-model T4, T6, I2).
 */
import type { QueryClient } from '@tanstack/react-query';
import type { components } from '@galaxy/api-clients/generated/project-management';
import { FALLBACK_POLL_MS } from '@galaxy/ui-kit';
import type { LiveEvent } from './transport';

type Document = components['schemas']['Document'];
type Note = components['schemas']['Note'];

/**
 * Fallback poll interval — imported and re-exported from the shared ui-kit
 * live module so this path keeps exporting it (LLD-D3; never faster than
 * 30 s — galaxy-ui skill; task 10.1/10.6). Build note O-1 (threat-model §7):
 * the view makes NO event-only-liveness claim for the whole queue — a viewer
 * who does not cover a project's customer cannot receive that project's
 * channel events, so third-party queue removals for such rows ride this
 * fallback poll (and the follow-ups channel).
 */
export { FALLBACK_POLL_MS };

export const EVENT_TYPES = {
  projectAssignmentChange: 'galaxy.project-management.CustomerProjectAssignmentChangeEvent',
  taskAssignmentChange: 'galaxy.project-management.ProjectTaskAssignmentChangeEvent',
  checklistStateChange: 'galaxy.project-management.ProjectChecklistStateChangeEvent',
  projectCreate: 'galaxy.project-management.CustomerProjectCreateEvent',
  projectStateChange: 'galaxy.project-management.CustomerProjectStateChangeEvent',
  documentCreate: 'galaxy.project-management.DocumentCreateEvent',
  documentVersionCreate: 'galaxy.project-management.DocumentVersionCreateEvent',
  noteCreate: 'galaxy.project-management.NoteCreateEvent',
  noteDelete: 'galaxy.project-management.NoteDeleteEvent',
  // Release-driven hierarchy (add-project-hierarchy-model, task 6.2).
  rolloutGroupCreate: 'galaxy.project-management.RolloutGroupCreateEvent',
  rolloutGroupStateChange: 'galaxy.project-management.RolloutGroupStateChangeEvent',
  releaseCreate: 'galaxy.project-management.ReleaseCreateEvent',
  releaseStateChange: 'galaxy.project-management.ReleaseStateChangeEvent',
  projectSiteStateChange: 'galaxy.project-management.ProjectSiteStateChangeEvent',
  // The umbrella roll-up rides the existing product-ordering state-change type
  // (no new event type — contracts/asyncapi/product-ordering.yaml 1.1.0).
  productOrderStateChange: 'galaxy.product-ordering.ProductOrderStateChangeEvent',
  cancelProductOrderStateChange: 'galaxy.product-ordering.CancelProductOrderStateChangeEvent',
  milestoneStateChange: 'galaxy.project-management.MilestoneStateChangeEvent',
} as const;

export interface InvalidationContext {
  /** The signed-in caller's sub (their own follow-ups channel/query). */
  userId: string;
  /** The `/projects/{projectId}` subscription's project id; absent (or null)
   *  on the user follow-ups channel. */
  projectId?: string | null;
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
      // follow-ups (previous owner loses it, new owner gains it). A group
      // owner/previous owner invalidates the group queue too, and a group id
      // never becomes a follow-ups key: there is no `/users/{groupId}/followups`
      // channel or query.
      if (projectId) push(['project', projectId]);
      push(['groupQueue']);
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
      // Delivered project events keep the queue/oversight/project views live;
      // when the event names its project, that project's site/milestone
      // projections ride along too.
      push(['queue']);
      push(['oversight']);
      const projectId = str(data.customerProjectId) ?? event.subject;
      if (projectId) {
        push(['project', projectId]);
        push(['projectSites', projectId]);
        push(['projectMilestones', projectId]);
      }
      break;
    }
    case EVENT_TYPES.productOrderStateChange:
    case EVENT_TYPES.cancelProductOrderStateChange: {
      // Order state/cancellation changes roll up to the subscription's
      // project's sites, milestones and gate indication. Only the trusted
      // subscription context supplies the project id (threat-model T4); the
      // user follow-ups channel has none and maps to no keys.
      const projectId = str(ctx.projectId);
      if (projectId) {
        push(['projectSites', projectId]);
        push(['projectMilestones', projectId]);
        push(['project', projectId]);
        // An umbrella order's state rolls up from its child orders, so any
        // order change can move the umbrella roll-up and an order-keyed read.
        push(['umbrellaRollup', projectId]);
        const orderId = event.orderId ?? event.subject;
        if (orderId) push(['productOrder', orderId]);
      }
      break;
    }
    case EVENT_TYPES.milestoneStateChange: {
      // A milestone state/jeopardy transition only moves that project's
      // milestone list; the subscription context scopes the key.
      const projectId = str(ctx.projectId);
      if (projectId) push(['projectMilestones', projectId]);
      break;
    }
    case EVENT_TYPES.documentCreate: {
      // The documents list is PATCHED directly (patchEventCache); the
      // computed required-document status depends on the document set, so it
      // invalidates alongside (fail-closed gate).
      const projectId = str((data.document as Record<string, unknown> | undefined)?.customerProjectId);
      if (projectId) push(['docRequirementStatus', projectId]);
      break;
    }
    case EVENT_TYPES.documentVersionCreate: {
      // The list row's version badge is PATCHED; the document's own queries
      // (header + version history) invalidate, and the required-document
      // status re-evaluates (fail-closed gate).
      const document = data.document as Record<string, unknown> | undefined;
      const projectId = str(document?.customerProjectId);
      if (projectId) push(['docRequirementStatus', projectId]);
      const documentId = str(document?.id) ?? event.subject;
      if (documentId) {
        push(['document', documentId]);
        push(['documentVersions', documentId]);
      }
      break;
    }
    case EVENT_TYPES.noteCreate:
    case EVENT_TYPES.noteDelete: {
      // Notes panels are PATCHED by target (patchEventCache); nothing else
      // depends on notes.
      break;
    }
    case EVENT_TYPES.rolloutGroupCreate: {
      // Carries the full rolloutGroup resource — scope the invalidation to its
      // project; fall back to the family when the payload omits the id.
      const group = data.rolloutGroup as Record<string, unknown> | undefined;
      const projectId = str(group?.customerProjectId);
      if (projectId) push(['hierarchyGroups', projectId]);
      else push(['hierarchyGroups']);
      break;
    }
    case EVENT_TYPES.rolloutGroupStateChange: {
      // Carries only the group id + changed fields (no customerProjectId) →
      // invalidate the rollout-group key family.
      push(['hierarchyGroups']);
      break;
    }
    case EVENT_TYPES.releaseCreate: {
      // Carries the full release resource (customerProjectId) → scoped key.
      const release = data.release as Record<string, unknown> | undefined;
      const projectId = str(release?.customerProjectId);
      if (projectId) push(['hierarchyReleases', projectId]);
      else push(['hierarchyReleases']);
      break;
    }
    case EVENT_TYPES.releaseStateChange: {
      // Release released (or a pending release's membership change): the
      // release row changes and a released site's state moves unreleased →
      // released. No customerProjectId in the payload → family keys.
      push(['hierarchyReleases']);
      push(['projectSites']);
      break;
    }
    case EVENT_TYPES.projectSiteStateChange: {
      // One site's release state changed: the site table, the releases that
      // hold it, and the rollout groups whose member-site badges show it.
      push(['projectSites']);
      push(['hierarchyReleases']);
      push(['hierarchyGroups']);
      break;
    }
    default:
      // Unknown event types invalidate nothing specific; the ≤30 s fallback
      // poll keeps every view eventually consistent (O-1).
      break;
  }
  return keys;
}

/**
 * Patch the cache for the events that carry their resource in the payload
 * (task 6.6): `DocumentCreateEvent` appends to every documents list of the
 * project (deduped by id) to match the server's oldest-first order;
 * `DocumentVersionCreateEvent` bumps the version
 * badge of the matching row; `NoteCreateEvent` prepends to the notes panel
 * of the note's target; `NoteDeleteEvent` removes the note from every notes
 * panel. Pure functions over the QueryClient cache — unit tested without a
 * reload.
 */
export function patchEventCache(event: LiveEvent, queryClient: QueryClient): void {
  const data = (event.data ?? {}) as Record<string, unknown>;
  switch (event.type) {
    case EVENT_TYPES.documentCreate: {
      const document = data.document as Document | undefined;
      if (!document?.id || !document.customerProjectId) return;
      // Respect the list's server-side type filter: a document of another
      // type must not be appended into a filtered list (the ≤30 s fallback
      // poll reconciles).
      for (const query of queryClient.getQueryCache().findAll({ queryKey: ['documents', document.customerProjectId] })) {
        const typeFilter = query.queryKey[2];
        if (typeof typeFilter === 'string' && typeFilter.length > 0 && typeFilter !== document.documentType) continue;
        queryClient.setQueryData(query.queryKey, (prev: unknown) => {
          const list = prev as Document[] | undefined;
          if (!list) return prev;
          if (list.some((d) => d.id === document.id)) return prev;
          // Append, not prepend: the server serves the list `created_at`
          // ascending (oldest first), so the newest document belongs at the
          // end (RC-PD-6).
          return [...list, document];
        });
      }
      break;
    }
    case EVENT_TYPES.documentVersionCreate: {
      const document = data.document as { id?: string; version?: number; customerProjectId?: string } | undefined;
      if (!document?.id || typeof document.version !== 'number' || !document.customerProjectId) return;
      patchQueries(queryClient, ['documents', document.customerProjectId], (prev) => {
        const list = prev as Document[] | undefined;
        if (!list) return prev;
        return list.map((d) => (d.id === document.id ? { ...d, version: document.version! } : d));
      });
      break;
    }
    case EVENT_TYPES.noteCreate: {
      const note = data.note as Note | undefined;
      if (!note?.id || !note.customerProjectId) return;
      const key = ['notes', note.customerProjectId, note.siteId ?? '', note.orderId ?? ''];
      patchQueries(queryClient, key, (prev) => {
        const list = prev as Note[] | undefined;
        if (!list) return prev;
        if (list.some((n) => n.id === note.id)) return prev;
        return [note, ...list];
      });
      break;
    }
    case EVENT_TYPES.noteDelete: {
      const note = data.note as { id?: string } | undefined;
      if (!note?.id) return;
      const all = queryClient.getQueryCache().findAll({ queryKey: ['notes'] });
      for (const query of all) {
        queryClient.setQueryData(query.queryKey, (prev: unknown) => {
          const list = prev as Note[] | undefined;
          if (!list) return prev;
          return list.filter((n) => n.id !== note.id);
        });
      }
      break;
    }
    default:
      break;
  }
}

/** Apply one event to the query cache: patch what the payload carries, then
 * invalidate the mapped keys (the ≤30 s fallback poll stays the backstop). */
export function applyEventToCache(event: LiveEvent, queryClient: QueryClient, ctx: InvalidationContext): void {
  patchEventCache(event, queryClient);
  for (const key of queryKeysForEvent(event, ctx)) {
    queryClient.invalidateQueries({ queryKey: key });
  }
}

/** Apply a mutator to every cached query whose key starts with `prefix`. */
function patchQueries(
  queryClient: QueryClient,
  prefix: string[],
  mutator: (prev: unknown) => unknown,
): void {
  for (const query of queryClient.getQueryCache().findAll({ queryKey: prefix })) {
    queryClient.setQueryData(query.queryKey, (prev: unknown) => mutator(prev));
  }
}