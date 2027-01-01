/**
 * TanStack Query hooks over the generated clients — one hook per workspace
 * operation. Every list query carries the ≤30 s fallback poll
 * (`FALLBACK_POLL_MS`, never faster — O-1); every command carries a fresh
 * `Idempotency-Key` (AGENTS.md §8.2). Mutations invalidate exactly the keys
 * the design's cache-invalidation map names.
 */
import { useCallback, useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient, type UseQueryResult } from '@tanstack/react-query';
import type { components } from '@galaxy/api-clients/generated/project-management';
import { useApi, idempotencyKey } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';

type CustomerProject = components['schemas']['CustomerProject'];
type UnassignedQueueEntry = components['schemas']['UnassignedQueueEntry'];
type GroupQueueEntry = components['schemas']['GroupQueueEntry'];
type AssignmentTargetEntry = components['schemas']['AssignmentTargetEntry'];
type ProjectTask = components['schemas']['ProjectTask'];
type ProjectChecklist = components['schemas']['ProjectChecklist'];
type ProjectChecklistItem = components['schemas']['ProjectChecklistItem'];
type MyFollowUps = components['schemas']['MyFollowUps'];
type ProjectSite = components['schemas']['ProjectSite'];
type Milestone = components['schemas']['Milestone'];

const BASE = '/tmf-api/projectManagement/v5';

/** Debounce for the eligible-target server search: the picker reports every
 *  keystroke and only the settled text is queried. */
export const ASSIGNMENT_TARGET_SEARCH_DEBOUNCE_MS = 250;
/** `limit` of the eligible-target server search (design › UI › Project Portal). */
const ASSIGNMENT_TARGET_LIMIT = 50;
/** TMF contract bound on `search` (1–100 characters); longer input is capped. */
const ASSIGNMENT_TARGET_SEARCH_MAX = 100;
const GROUP_QUEUE_LIMIT = 100;

export type AssignmentTargetKind = 'person' | 'group';

export interface AssignmentTargetScope {
  /** Scope: exactly one of `customerProjectId` or `projectTaskId`. */
  customerProjectId?: string;
  projectTaskId?: string;
  /** Target kind; defaults to `person` (the contract default). */
  kind?: AssignmentTargetKind;
  /** Raw search text typed by the user (debounced inside the hook). */
  search?: string;
}

/** Variables of the project assign and transfer commands: exactly one target. */
export type ProjectAssignmentVariables = { projectId: string } & (
  | { targetOwner: string }
  | { targetGroupId: string }
);

function trimmedId(value: string | undefined): string | undefined {
  if (typeof value !== 'string') return undefined;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : undefined;
}

function useDebouncedValue<T>(value: T, delayMs: number): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), delayMs);
    return () => clearTimeout(timer);
  }, [value, delayMs]);
  return debounced;
}

/** Re-throw the `ApiError` unchanged so views render the server's TMF status,
 *  reason and correlation id (never mapped into a generic Error). */
function throwIfError(error: unknown): void {
  if (error instanceof ApiError) throw error;
}

/** Internal list payload; the hook result exposes the rows plus `totalCount`. */
interface ListPayload<T> {
  items: T[];
  totalCount: number | null;
}

export type ProjectionListResult<T> = Pick<
  UseQueryResult<T[]>,
  | 'status'
  | 'fetchStatus'
  | 'isPending'
  | 'isLoading'
  | 'isSuccess'
  | 'isError'
  | 'isFetching'
  | 'isRefetching'
  | 'isStale'
> & {
  /** Projection rows in the API's order; undefined while pending, `[]` once settled empty. */
  data: T[] | undefined;
  /** Raw `X-Total-Count` response header, or null when the response omitted it. */
  totalCount: number | null;
  /** Failure (`ApiError` rethrown unchanged) or null. */
  error: Error | null;
  /** Refetch this projection (Retry). */
  refetch: () => Promise<void>;
};

/** Raw `X-Total-Count` header → number, or null when absent/malformed. */
function readTotalCount(response: Response | undefined): number | null {
  const raw = response?.headers.get('X-Total-Count');
  if (raw === null || raw === undefined || raw.trim() === '') return null;
  const parsed = Number.parseInt(raw, 10);
  return Number.isInteger(parsed) && parsed >= 0 ? parsed : null;
}

/** Map a list query result to rows + header total without losing query state. */
function toListResult<T>(query: UseQueryResult<ListPayload<T>>): ProjectionListResult<T> {
  return {
    data: query.data?.items,
    totalCount: query.data?.totalCount ?? null,
    status: query.status,
    fetchStatus: query.fetchStatus,
    isPending: query.isPending,
    isLoading: query.isLoading,
    isSuccess: query.isSuccess,
    isError: query.isError,
    isFetching: query.isFetching,
    isRefetching: query.isRefetching,
    isStale: query.isStale,
    error: query.error,
    refetch: async () => {
      await query.refetch();
    },
  };
}

// ---------------------------------------------------------------- reads

export function useUnassignedQueue() {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['queue'],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/unassignedQueue`, {
        params: { query: { limit: 100 } },
      });
      if (error) throw new Error('unassignedQueue failed');
      return data ?? [];
    },
    // O-1: fallback poll — never faster than 30 s; NOT event-only liveness.
    refetchInterval: FALLBACK_POLL_MS,
  });
}

/**
 * Group queue — projects owned by a user group (`GET groupQueue`), FIFO.
 * The optional `groupId` narrows the read to one group; the filtered read is a
 * distinct projection and lives under `['groupQueue', groupId]` inside the
 * `['groupQueue']` family (prefix-invalidated by every ownership command and
 * assignment event). Fallback poll: `FALLBACK_POLL_MS`, never faster than 30 s
 * (O-1 — a third-party viewer's row rides the fallback, not an event).
 */
export function useGroupQueue(groupId?: string): UseQueryResult<GroupQueueEntry[], Error> {
  const { pm } = useApi();
  const filteredGroupId = trimmedId(groupId);
  return useQuery({
    queryKey: filteredGroupId ? ['groupQueue', filteredGroupId] : ['groupQueue'],
    queryFn: async (): Promise<GroupQueueEntry[]> => {
      const query: { limit: number; groupId?: string } = { limit: GROUP_QUEUE_LIMIT };
      if (filteredGroupId) query.groupId = filteredGroupId;
      const res = await pm.GET(`${BASE}/groupQueue`, { params: { query } });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listGroupQueue failed');
      }
      return res.data ?? [];
    },
    refetchInterval: FALLBACK_POLL_MS,
  });
}

/**
 * Eligible assignment targets (`GET assignmentTarget`) — server-mode search
 * over the returned eligible entries only (never filtered in the browser).
 * Exactly one of `customerProjectId` or `projectTaskId` is required: any other
 * scope (none, both, or `kind=group` for a task — a TMF 400) disables the read
 * so no invalid request is sent. The typed `search` text is debounced; the
 * trimmed, contract-capped text is sent only when non-empty (a present empty
 * search is a TMF 400). The picker carries no fallback poll: it is a live
 * search read while a dialog is open.
 */
export function useAssignmentTargets(scope: AssignmentTargetScope): UseQueryResult<AssignmentTargetEntry[], Error> {
  const { pm } = useApi();
  const kind: AssignmentTargetKind = scope.kind === 'group' ? 'group' : 'person';
  const customerProjectId = trimmedId(scope.customerProjectId);
  const projectTaskId = trimmedId(scope.projectTaskId);
  const debouncedRaw = useDebouncedValue(scope.search ?? '', ASSIGNMENT_TARGET_SEARCH_DEBOUNCE_MS);
  const search = debouncedRaw.trim().slice(0, ASSIGNMENT_TARGET_SEARCH_MAX);
  const hasExactlyOneScope = Boolean(customerProjectId) !== Boolean(projectTaskId);
  const enabled = hasExactlyOneScope && !(kind === 'group' && projectTaskId !== undefined);
  const scopeId = customerProjectId ?? projectTaskId ?? '';

  return useQuery({
    queryKey: ['assignmentTargets', scopeId, kind, search],
    queryFn: async (): Promise<AssignmentTargetEntry[]> => {
      const query: {
        customerProjectId?: string;
        projectTaskId?: string;
        kind: AssignmentTargetKind;
        search?: string;
        limit: number;
      } = { kind, limit: ASSIGNMENT_TARGET_LIMIT };
      if (customerProjectId) query.customerProjectId = customerProjectId;
      if (projectTaskId) query.projectTaskId = projectTaskId;
      if (search.length > 0) query.search = search;
      const res = await pm.GET(`${BASE}/assignmentTarget`, { params: { query } });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listAssignmentTarget failed');
      }
      return res.data ?? [];
    },
    enabled,
  });
}

export function useMyFollowUps(userId: string) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['followUps', userId],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/myFollowUps`);
      if (error) throw new Error('myFollowUps failed');
      return data as MyFollowUps;
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(userId),
  });
}

export function useOverdueTasks() {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['overdue'],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/overdueTask`, {
        params: { query: { limit: 100 } },
      });
      if (error) throw new Error('overdueTask failed');
      return data ?? [];
    },
    refetchInterval: FALLBACK_POLL_MS,
  });
}

/**
 * Oversight list — projects of the supervised PMs. Backed by
 * `listCustomerProject`: the API row-scopes a program manager to its
 * decision-time customer union (the oversight scope), so projects outside the
 * caller's scope never appear (the API never returns them — design › UI).
 */
export function useOversightProjects() {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['oversight'],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/customerProject`, {
        params: { query: { limit: 100 } },
      });
      if (error) throw new Error('listCustomerProject failed');
      return data ?? [];
    },
    refetchInterval: FALLBACK_POLL_MS,
  });
}

export function useProject(projectId: string) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['project', projectId],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/customerProject/{id}`, {
        params: { path: { id: projectId } },
      });
      if (error) {
        throwIfError(error);
        throw new Error('getCustomerProject failed');
      }
      return data as CustomerProject;
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(projectId),
  });
}

/**
 * Sites of a project with their services and rolled-up status
 * (`GET projectSite?customerProjectId=…`, limit 100). Enabled only when the
 * project read has succeeded (`enabled`, e.g. `project.isSuccess`) so an
 * unassigned caller triggers no downstream read (LLD-D6; threat-model I1).
 */
export function useProjectSites(projectId: string, enabled: boolean): ProjectionListResult<ProjectSite> {
  const { pm } = useApi();
  const query = useQuery({
    queryKey: ['projectSites', projectId],
    queryFn: async (): Promise<ListPayload<ProjectSite>> => {
      const res = await pm.GET(`${BASE}/projectSite`, {
        params: { query: { customerProjectId: projectId, limit: 100 } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listProjectSite failed');
      }
      return { items: res.data ?? [], totalCount: readTotalCount(res.response) };
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(projectId) && enabled,
  });
  return toListResult(query);
}

/**
 * Milestones of a project (`GET milestone?customerProjectId=…`, limit 100).
 * Same gating and fallback poll as `useProjectSites`.
 */
export function useProjectMilestones(projectId: string, enabled: boolean): ProjectionListResult<Milestone> {
  const { pm } = useApi();
  const query = useQuery({
    queryKey: ['projectMilestones', projectId],
    queryFn: async (): Promise<ListPayload<Milestone>> => {
      const res = await pm.GET(`${BASE}/milestone`, {
        params: { query: { customerProjectId: projectId, limit: 100 } },
      });
      if (res.error) {
        throwIfError(res.error);
        throw new Error('listMilestone failed');
      }
      return { items: res.data ?? [], totalCount: readTotalCount(res.response) };
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(projectId) && enabled,
  });
  return toListResult(query);
}

export function useProjectTasks(projectId: string) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['projectTasks', projectId],
    queryFn: async () => {
      const { data, error } = await pm.GET(`${BASE}/projectTask`, {
        params: { query: { customerProjectId: projectId, limit: 100 } },
      });
      if (error) throw new Error('listProjectTask failed');
      return data ?? [];
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(projectId),
  });
}

export interface ProjectChecklists {
  handoff: ProjectChecklist | null;
  closure: ProjectChecklist | null;
  handoffItems: ProjectChecklistItem[];
  closureItems: ProjectChecklistItem[];
}

export function useProjectChecklists(projectId: string) {
  const { pm } = useApi();
  return useQuery({
    queryKey: ['checklists', projectId],
    queryFn: async () => {
      const listRes = await pm.GET(`${BASE}/projectChecklist`, {
        params: { query: { customerProjectId: projectId, limit: 10 } },
      });
      if (listRes.error) throw new Error('listProjectChecklist failed');
      const checklists = listRes.data ?? [];
      const handoff = checklists.find((c) => c.kind === 'handoff') ?? null;
      const closure = checklists.find((c) => c.kind === 'closure') ?? null;
      const [handoffItems, closureItems] = await Promise.all([
        handoff ? fetchItems(pm, handoff.id) : Promise.resolve([] as ProjectChecklistItem[]),
        closure ? fetchItems(pm, closure.id) : Promise.resolve([] as ProjectChecklistItem[]),
      ]);
      return { handoff, closure, handoffItems, closureItems } satisfies ProjectChecklists;
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(projectId),
  });
}

async function fetchItems(
  pm: ReturnType<typeof useApi>['pm'],
  checklistId: string,
): Promise<ProjectChecklistItem[]> {
  const { data, error } = await pm.GET(`${BASE}/projectChecklistItem`, {
    params: { query: { projectChecklistId: checklistId, limit: 100 } },
  });
  if (error) throw new Error('listProjectChecklistItem failed');
  return data ?? [];
}

// ------------------------------------------------------------- mutations

/**
 * Invalidate the ownership-related keys an ownership command touches
 * (design › UI › Project Portal): the group queue, shared queue, follow-ups,
 * oversight, overdue and the command's project. The project key is scoped to
 * the affected project so other open projects are not refetched.
 */
function useInvalidateOwnership() {
  const queryClient = useQueryClient();
  return useCallback(
    (projectId?: string) => {
      queryClient.invalidateQueries({ queryKey: ['groupQueue'] });
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['followUps'] });
      queryClient.invalidateQueries({ queryKey: ['oversight'] });
      queryClient.invalidateQueries({ queryKey: ['overdue'] });
      if (projectId) queryClient.invalidateQueries({ queryKey: ['project', projectId] });
      else queryClient.invalidateQueries({ queryKey: ['project'] });
    },
    [queryClient],
  );
}

/** The closed `ProjectAssignmentCommand` body: exactly one of `targetOwner` or `targetGroupId`. */
function assignmentTargetPayload(variables: {
  targetOwner?: string;
  targetGroupId?: string;
}): { targetOwner: string } | { targetGroupId: string } {
  const owner =
    typeof variables.targetOwner === 'string' && variables.targetOwner.length > 0 ? variables.targetOwner : null;
  const group =
    typeof variables.targetGroupId === 'string' && variables.targetGroupId.length > 0 ? variables.targetGroupId : null;
  if (owner !== null && group === null) return { targetOwner: owner };
  if (group !== null && owner === null) return { targetGroupId: group };
  throw new Error('Exactly one of targetOwner or targetGroupId is required');
}

export function useClaimProject() {
  const { pm } = useApi();
  const queryClient = useQueryClient();
  const invalidateOwnership = useInvalidateOwnership();
  return useMutation({
    mutationFn: async (projectId: string) => {
      const { data, error } = await pm.POST(`${BASE}/customerProject/{id}/claim`, {
        params: { path: { id: projectId }, header: { 'Idempotency-Key': idempotencyKey() } },
      });
      if (error) {
        throwIfError(error);
        throw new Error('claim failed');
      }
      return data as CustomerProject;
    },
    onSuccess: (project) => {
      // The claim response removes the row WITHOUT a reload (task 10.1):
      // patch the queue cache directly, then reconcile via invalidation.
      queryClient.setQueryData<CustomerProject[]>(['queue'], (prev) =>
        (prev ?? []).filter((p) => p.id !== project.id),
      );
      invalidateOwnership(project.id);
    },
  });
}

export function useAssignProject() {
  const { pm } = useApi();
  const invalidateOwnership = useInvalidateOwnership();
  return useMutation({
    mutationFn: async (variables: ProjectAssignmentVariables) => {
      const { data, error } = await pm.POST(`${BASE}/customerProject/{id}/assign`, {
        params: { path: { id: variables.projectId }, header: { 'Idempotency-Key': idempotencyKey() } },
        body: assignmentTargetPayload(variables),
      });
      if (error) {
        throwIfError(error);
        throw new Error('assign failed');
      }
      return data as CustomerProject;
    },
    onSuccess: (_data, variables) => {
      invalidateOwnership(variables.projectId);
    },
  });
}

export function useTransferProject() {
  const { pm } = useApi();
  const invalidateOwnership = useInvalidateOwnership();
  return useMutation({
    mutationFn: async (variables: ProjectAssignmentVariables) => {
      const { data, error } = await pm.POST(`${BASE}/customerProject/{id}/transfer`, {
        params: { path: { id: variables.projectId }, header: { 'Idempotency-Key': idempotencyKey() } },
        body: assignmentTargetPayload(variables),
      });
      if (error) {
        throwIfError(error);
        throw new Error('transfer failed');
      }
      return data as CustomerProject;
    },
    onSuccess: (_data, variables) => {
      invalidateOwnership(variables.projectId);
    },
  });
}

export function useMarkProjectReady() {
  const { pm } = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (projectId: string) => {
      const { data, error } = await pm.POST(`${BASE}/customerProject/{id}/readyForExecution`, {
        params: { path: { id: projectId }, header: { 'Idempotency-Key': idempotencyKey() } },
      });
      if (error) throw new Error('readyForExecution failed');
      return data as CustomerProject;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['project'] });
      queryClient.invalidateQueries({ queryKey: ['followUps'] });
    },
  });
}

/** Close via the delivered PATCH (state → closed); the closure gate 409s. */
export function useCloseProject() {
  const { pm } = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (projectId: string) => {
      const { data, error } = await pm.PATCH(`${BASE}/customerProject/{id}`, {
        params: {
          path: { id: projectId },
          header: { 'Idempotency-Key': idempotencyKey() },
        },
        body: { state: 'closed' },
      });
      if (error) throw new Error('close failed');
      return data as CustomerProject;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['project'] });
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      queryClient.invalidateQueries({ queryKey: ['oversight'] });
    },
  });
}

export function useCompleteChecklistItem() {
  const { pm } = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ itemId, evidenceReference }: { itemId: string; evidenceReference?: string }) => {
      const { data, error } = await pm.POST(`${BASE}/projectChecklistItem/{id}/complete`, {
        params: { path: { id: itemId }, header: { 'Idempotency-Key': idempotencyKey() } },
        body: evidenceReference ? { evidenceReference } : {},
      });
      if (error) throw new Error('complete failed');
      return data as ProjectChecklistItem;
    },
    onSuccess: (_data, variables) => {
      // checklist event → checklist panel + gate indication via project refetch.
      // The projectId is resolved by the caller's invalidation of ['checklists']
      // and ['project'] prefixes below.
      void variables;
      queryClient.invalidateQueries({ queryKey: ['checklists'] });
      queryClient.invalidateQueries({ queryKey: ['project'] });
      queryClient.invalidateQueries({ queryKey: ['followUps'] });
    },
  });
}

export function useRecallTask() {
  const { pm } = useApi();
  return useTaskMutation((taskId: string) =>
    pm.POST(`${BASE}/projectTask/{id}/recall`, {
      params: { path: { id: taskId }, header: { 'Idempotency-Key': idempotencyKey() } },
    }),
  );
}

export function useBypassTask() {
  const { pm } = useApi();
  return useTaskMutation((_taskId: string, reason: string) =>
    pm.POST(`${BASE}/projectTask/{id}/bypass`, {
      params: { path: { id: _taskId }, header: { 'Idempotency-Key': idempotencyKey() } },
      body: { reason },
    }),
  );
}

export function useTransferTask() {
  const { pm } = useApi();
  return useTaskMutation((_taskId: string, targetOwner: string) =>
    pm.POST(`${BASE}/projectTask/{id}/transfer`, {
      params: { path: { id: _taskId }, header: { 'Idempotency-Key': idempotencyKey() } },
      body: { targetOwner },
    }),
  );
}

/**
 * Shared task-action mutation: variables are `{taskId, projectId, extra?}`;
 * `run` maps them to the operation call. Invalidation covers the project's
 * task list, the project itself, overdue and both users' follow-ups.
 */
function useTaskMutation(
  run: (taskId: string, extra: string) => Promise<{ data?: unknown; error?: unknown }>,
) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ taskId, extra }: { taskId: string; projectId: string; extra?: string }) => {
      const { data, error } = await run(taskId, extra ?? '');
      if (error) {
        throwIfError(error);
        throw new Error('task action failed');
      }
      return data as ProjectTask;
    },
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({ queryKey: ['projectTasks', variables.projectId] });
      queryClient.invalidateQueries({ queryKey: ['project', variables.projectId] });
      queryClient.invalidateQueries({ queryKey: ['overdue'] });
      queryClient.invalidateQueries({ queryKey: ['followUps'] });
    },
  });
}

export type {
  CustomerProject,
  UnassignedQueueEntry,
  GroupQueueEntry,
  AssignmentTargetEntry,
  ProjectTask,
  ProjectChecklist,
  ProjectChecklistItem,
  MyFollowUps,
  ProjectSite,
  Milestone,
};