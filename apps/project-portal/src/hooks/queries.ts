/**
 * TanStack Query hooks over the generated clients — one hook per workspace
 * operation. Every list query carries the ≤30 s fallback poll
 * (`FALLBACK_POLL_MS`, never faster — O-1); every command carries a fresh
 * `Idempotency-Key` (AGENTS.md §8.2). Mutations invalidate exactly the keys
 * the design's cache-invalidation map names.
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import type { components } from '@galaxy/api-clients/generated/project-management';
import { useApi, idempotencyKey } from '@/lib/api/clients';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';

type CustomerProject = components['schemas']['CustomerProject'];
type ProjectTask = components['schemas']['ProjectTask'];
type ProjectChecklist = components['schemas']['ProjectChecklist'];
type ProjectChecklistItem = components['schemas']['ProjectChecklistItem'];
type MyFollowUps = components['schemas']['MyFollowUps'];

const BASE = '/tmf-api/projectManagement/v5';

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
      if (error) throw new Error('getCustomerProject failed');
      return data as CustomerProject;
    },
    refetchInterval: FALLBACK_POLL_MS,
    enabled: Boolean(projectId),
  });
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

/** Invalidate the follow-ups + queue + oversight keys an ownership change touches. */
function useInvalidateOwnership() {
  const queryClient = useQueryClient();
  return () => {
    queryClient.invalidateQueries({ queryKey: ['queue'] });
    queryClient.invalidateQueries({ queryKey: ['oversight'] });
    queryClient.invalidateQueries({ queryKey: ['followUps'] });
    queryClient.invalidateQueries({ queryKey: ['project'] });
  };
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
      if (error) throw new Error('claim failed');
      return data as CustomerProject;
    },
    onSuccess: (project) => {
      // The claim response removes the row WITHOUT a reload (task 10.1):
      // patch the queue cache directly, then reconcile via invalidation.
      queryClient.setQueryData<CustomerProject[]>(['queue'], (prev) =>
        (prev ?? []).filter((p) => p.id !== project.id),
      );
      invalidateOwnership();
    },
  });
}

export function useAssignProject() {
  const { pm } = useApi();
  const invalidateOwnership = useInvalidateOwnership();
  return useMutation({
    mutationFn: async ({ projectId, targetOwner }: { projectId: string; targetOwner: string }) => {
      const { data, error } = await pm.POST(`${BASE}/customerProject/{id}/assign`, {
        params: { path: { id: projectId }, header: { 'Idempotency-Key': idempotencyKey() } },
        body: { targetOwner },
      });
      if (error) throw new Error('assign failed');
      return data as CustomerProject;
    },
    onSuccess: invalidateOwnership,
  });
}

export function useTransferProject() {
  const { pm } = useApi();
  const invalidateOwnership = useInvalidateOwnership();
  return useMutation({
    mutationFn: async ({ projectId, targetOwner }: { projectId: string; targetOwner: string }) => {
      const { data, error } = await pm.POST(`${BASE}/customerProject/{id}/transfer`, {
        params: { path: { id: projectId }, header: { 'Idempotency-Key': idempotencyKey() } },
        body: { targetOwner },
      });
      if (error) throw new Error('transfer failed');
      return data as CustomerProject;
    },
    onSuccess: invalidateOwnership,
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
      if (error) throw new Error('task action failed');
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

export type { CustomerProject, ProjectTask, ProjectChecklist, ProjectChecklistItem, MyFollowUps };