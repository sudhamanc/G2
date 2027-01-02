/**
 * Playwright e2e — Project Portal assignment through user groups
 * (assign-projects-through-user-groups, task 9.4).
 *
 * The demo story of `specs/project-portal/spec.md` driven through the
 * delivered `data-testid` hooks and an in-browser, deterministic mock of the
 * project-management API and the Cognito PKCE flow (the users-and-groups
 * spec's pattern): the suite skips cleanly unless `GALAXY_PORTAL_BASE_URL`
 * points at a running Project Portal (`npm run dev -w apps/project-portal` or
 * a built preview); no credentials are needed for the mocked runs because the
 * OAuth redirect and token endpoint are intercepted and every project-
 * management call is answered by an in-memory model of the groups, people,
 * projects, tasks, queues and eligible targets.
 *
 * Requirements covered (each test names the scenario it proves):
 *
 *  - Group queues and group assignment in the portal (a member sees their
 *    group's queue; a group admin only their queues; a platform admin every
 *    queue; other callers see no queue; a non-covering member's claim is
 *    refused naming the customer; a member claims a queued project live);
 *  - A platform admin assigns a project to a user group from a searchable list
 *    (no typed identifier; a no-match list offers nothing; reassign between
 *    groups);
 *  - Assign, transfer and task transfer choose from searchable lists of
 *    eligible people (names + group names; only eligible entries; no-match
 *    empty; no dialog accepts a typed user identifier);
 *  - Owners are shown by name in the portal (detail, oversight, follow-ups,
 *    overdue, task lists; group name for a group-owned project; identifier for
 *    `pm-noemail`);
 *  - Assignment refusals say what is wrong in the portal (message, reason and
 *    correlation id; 403 renders as access refused; owner unchanged);
 *  - A group-owned project appears in a program manager's oversight view by
 *    group name (ADV-5);
 *  - A backend change appears without a reload through the configured live
 *    channel (the live indicator is connected and no not-configured banner is
 *    shown).
 *
 * Run (once a portal is reachable):
 *
 *     GALAXY_PORTAL_BASE_URL=http://localhost:5173 \
 *       npx playwright test tests/e2e/project-assignment.spec.ts
 */

import { test, expect, type Page, type Route, type Request, type WebSocketRoute } from "@playwright/test";

const BASE_URL = (process.env.GALAXY_PORTAL_BASE_URL ?? "").replace(/\/+$/, "");

test.skip(
  !BASE_URL,
  "Project Portal assignment e2e needs GALAXY_PORTAL_BASE_URL (a running Project Portal or a mocked URL)",
);

test.use({ viewport: { width: 1400, height: 2200 } });

const API = "/tmf-api/projectManagement/v5";

/** The demo groups (matched by display name; identifiers never typed). */
const G1 = "5f5b1f42-0000-4000-8000-000000000101";
const G2 = "5f5b1f42-0000-4000-8000-000000000102";
const G1_NAME = "Connectivity PMs";
const G2_NAME = "Field Services";

interface GroupRef {
  id: string;
  name: string;
}

interface Person {
  id: string;
  displayName: string;
  groupIds: string[];
  active: boolean;
  projectManager: boolean;
  covers: string[];
}

interface Project {
  id: string;
  name: string;
  customerExternalId: string;
  state: "active" | "closed";
  source: string;
  executionReadiness: "pending" | "ready";
  ownerUserId: string | null;
  ownerGroupId: string | null;
  ownerGroupName?: string | null;
  ownerDisplayName?: string | null;
  description?: string | null;
  createdDate?: string;
  lastUpdated?: string;
}

interface Task {
  id: string;
  customerProjectId: string;
  title: string;
  owner: string | null;
  ownerDisplayName?: string | null;
  status: string;
  dueDate?: string | null;
  description?: string | null;
}

interface OverdueEntry {
  id: string;
  title: string;
  customerProjectId: string;
  customerExternalId?: string;
  owner: string | null;
  ownerDisplayName?: string | null;
  dueDate: string;
  daysPastDue: number;
  status: string;
}

interface Store {
  groups: GroupRef[];
  people: Person[];
  projects: Project[];
  tasks: Task[];
  overdue: OverdueEntry[];
}

interface PortalCaller {
  /** The Cognito sub (the API's user identifier). */
  sub: string;
  email: string;
  displayName: string;
  /** cognito:groups — the UI role vocabulary. */
  roles: string[];
  /** Group ids the caller is a member of. */
  memberOf: string[];
  /** Group ids the caller administers. */
  administeredOf: string[];
}

interface Refusal {
  method: string;
  path: RegExp;
  status: number;
  reason: string;
  message: string;
  correlationId: string;
}

interface RecordedRequest {
  method: string;
  path: string;
  query: Record<string, string>;
  headers: Record<string, string>;
  body?: unknown;
}

interface MockState {
  store: Store;
  caller: PortalCaller;
  landingPath: string;
  liveUrl?: string;
  refusal: Refusal | null;
  requests: RecordedRequest[];
}

function person(
  id: string,
  displayName: string,
  groupIds: string[],
  covers: string[],
  options: { active?: boolean; projectManager?: boolean } = {},
): Person {
  return {
    id,
    displayName,
    groupIds,
    active: options.active ?? true,
    projectManager: options.projectManager ?? true,
    covers,
  };
}

function makeStore(): Store {
  return {
    groups: [
      { id: G1, name: G1_NAME },
      { id: G2, name: G2_NAME },
    ],
    people: [
      person("pm-1", "pm-1@example.internal", [], ["c-1"]),
      person("pm-2", "pm-2@example.internal", [G1], ["c-1"]),
      person("pm-3", "pm-3@example.internal", [G1], ["c-2"]),
      person("pm-4", "pm-4@example.internal", [G2], ["c-1"]),
      person("ops-1", "ops-1@example.internal", [], [], { projectManager: false }),
      person("u-9", "u-9@example.internal", [], ["c-1"], { active: false }),
      person("pm-noemail", "pm-noemail", [], ["c-1"]),
    ],
    projects: [],
    tasks: [],
    overdue: [],
  };
}

function project(id: string, overrides: Partial<Project> = {}): Project {
  return {
    id,
    name: "Acme enterprise rollout",
    customerExternalId: "c-1",
    state: "active",
    source: "orderFeed",
    executionReadiness: "pending",
    ownerUserId: null,
    ownerGroupId: null,
    ownerGroupName: null,
    ownerDisplayName: null,
    description: null,
    createdDate: "2026-12-15T08:00:00Z",
    lastUpdated: "2026-12-15T08:00:00Z",
    ...overrides,
  };
}

function makeCaller(
  overrides: Pick<PortalCaller, "sub" | "roles"> & Partial<PortalCaller>,
): PortalCaller {
  return {
    email: `${overrides.sub}@example.internal`,
    displayName: `${overrides.sub}@example.internal`,
    memberOf: [],
    administeredOf: [],
    ...overrides,
  };
}

function makeState(
  store: Store,
  caller: PortalCaller,
  extras: { liveUrl?: string; refusal?: Refusal | null } = {},
): MockState {
  return {
    store,
    caller,
    landingPath: "/",
    liveUrl: extras.liveUrl,
    refusal: extras.refusal ?? null,
    requests: [],
  };
}

function base64UrlJson(value: unknown): string {
  return Buffer.from(JSON.stringify(value)).toString("base64url");
}

function unsignedIdToken(caller: PortalCaller): string {
  const header = base64UrlJson({ alg: "none", typ: "JWT" });
  const payload = base64UrlJson({
    sub: caller.sub,
    email: caller.email,
    "cognito:groups": caller.roles,
    token_use: "id",
  });
  return `${header}.${payload}.sig`;
}

function parseBody(request: Request): Record<string, unknown> | undefined {
  const raw = request.postData();
  if (!raw) return undefined;
  try {
    return JSON.parse(raw) as Record<string, unknown>;
  } catch {
    return undefined;
  }
}

function countHeaders(count: number): Record<string, string> {
  return { "x-total-count": String(count), "x-result-count": String(count) };
}

async function fulfillJson(
  route: Route,
  status: number,
  body: unknown,
  headers: Record<string, string> = {},
): Promise<void> {
  await route.fulfill({
    status,
    contentType: "application/json",
    headers: { "x-correlation-id": "corr-mock", ...headers },
    body: JSON.stringify(body),
  });
}

async function fulfillError(
  route: Route,
  error: { status: number; reason: string; message: string; correlationId: string },
): Promise<void> {
  await route.fulfill({
    status: error.status,
    contentType: "application/json",
    headers: { "x-correlation-id": error.correlationId },
    body: JSON.stringify({
      code: String(error.status),
      reason: error.reason,
      message: error.message,
      status: String(error.status),
    }),
  });
}

function customerProjectResource(p: Project): Record<string, unknown> {
  return {
    id: p.id,
    href: `${API}/customerProject/${p.id}`,
    "@type": "CustomerProject",
    name: p.name,
    ...(p.description ? { description: p.description } : {}),
    customerExternalId: p.customerExternalId,
    state: p.state,
    source: p.source,
    createdDate: p.createdDate ?? "2026-12-15T08:00:00Z",
    lastUpdated: p.lastUpdated ?? "2026-12-15T08:00:00Z",
    ...(p.ownerGroupId ? { ownerGroupId: p.ownerGroupId } : {}),
    ...(p.ownerGroupName ? { ownerGroupName: p.ownerGroupName } : {}),
    ...(p.ownerDisplayName ? { ownerDisplayName: p.ownerDisplayName } : {}),
    ownerUserId: p.ownerUserId,
    executionReadiness: p.executionReadiness,
  };
}

function unassignedEntry(p: Project): Record<string, unknown> {
  return {
    id: p.id,
    href: `${API}/customerProject/${p.id}`,
    "@type": "UnassignedQueueEntry",
    name: p.name,
    ...(p.description ? { description: p.description } : {}),
    customerExternalId: p.customerExternalId,
    state: p.state,
    executionReadiness: p.executionReadiness,
    createdDate: p.createdDate ?? "2026-12-15T08:00:00Z",
    lastUpdated: p.lastUpdated ?? "2026-12-15T08:00:00Z",
  };
}

function groupQueueEntry(p: Project, groupName: string): Record<string, unknown> {
  return {
    id: p.id,
    href: `${API}/customerProject/${p.id}`,
    "@type": "GroupQueueEntry",
    name: p.name,
    ...(p.description ? { description: p.description } : {}),
    customerExternalId: p.customerExternalId,
    state: p.state,
    executionReadiness: p.executionReadiness,
    ownerGroupId: p.ownerGroupId ?? "",
    ownerGroupName: groupName,
    ownerDisplayName: groupName,
    createdDate: p.createdDate ?? "2026-12-15T08:00:00Z",
    lastUpdated: p.lastUpdated ?? "2026-12-15T08:00:00Z",
  };
}

function taskResource(t: Task): Record<string, unknown> {
  return {
    id: t.id,
    href: `${API}/projectTask/${t.id}`,
    "@type": "ProjectTask",
    customerProjectId: t.customerProjectId,
    title: t.title,
    ...(t.description ? { description: t.description } : {}),
    owner: t.owner,
    ...(t.ownerDisplayName ? { ownerDisplayName: t.ownerDisplayName } : {}),
    status: t.status,
    ...(t.dueDate ? { dueDate: t.dueDate } : {}),
    transitions: [],
    createdDate: "2026-12-15T08:00:00Z",
    lastUpdated: "2026-12-15T08:00:00Z",
  };
}

function groupNameOf(store: Store, groupId: string): string | undefined {
  return store.groups.find((g) => g.id === groupId)?.name;
}

function labelOfPerson(store: Store, personId: string, fallback: string): string {
  return store.people.find((p) => p.id === personId)?.displayName ?? fallback;
}

function isTaskOverdue(task: Task, now: Date = new Date()): boolean {
  if (!task.dueDate) return false;
  return new Date(task.dueDate).getTime() < now.getTime();
}

/**
 * Intercept the Cognito PKCE redirect and token exchange with a mocked session
 * (the users-and-groups spec's pattern): no credentials are needed.
 */
async function mockAuth(page: Page, state: MockState): Promise<void> {
  await page.route("**/runtime-config.js*", async (route) => {
    const config: Record<string, string> = {
      VITE_COGNITO_DOMAIN: "https://mock-cognito.example",
      VITE_COGNITO_CLIENT_ID: "mock-portal-client",
      VITE_API_BASE_URL: BASE_URL,
    };
    if (state.liveUrl) config.VITE_APPSYNC_EVENTS_URL = state.liveUrl;
    await route.fulfill({
      status: 200,
      headers: { "content-type": "application/javascript" },
      body: `window.__GALAXY_CONFIG__ = ${JSON.stringify(config)};`,
    });
  });

  await page.route("**/oauth2/authorize*", async (route) => {
    const url = new URL(route.request().url());
    const oauthState = url.searchParams.get("state") ?? "";
    const target = `${BASE_URL}${state.landingPath}?code=mock-code&state=${encodeURIComponent(oauthState)}`;
    await route.fulfill({ status: 302, headers: { location: target } });
  });

  await page.route("**/oauth2/token", async (route) => {
    await route.fulfill({
      status: 200,
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        access_token: "mock-access-token",
        id_token: unsignedIdToken(state.caller),
        token_type: "Bearer",
        expires_in: 3600,
      }),
    });
  });
}

/**
 * Mock the project-management API from an in-memory model: groups, people,
 * projects (with the one-owner invariant), tasks, queues, eligible targets and
 * assignment commands. Every request is recorded for assertions.
 */
async function mockProjectApi(page: Page, state: MockState): Promise<void> {
  await page.route(`**${API}/**`, async (route) => {
    const request = route.request();
    const method = request.method();
    const url = new URL(request.url());
    const index = url.pathname.indexOf(API);
    const path = index >= 0 ? url.pathname.slice(index + API.length) : url.pathname;
    const query = Object.fromEntries(url.searchParams.entries());
    const body = parseBody(request);
    const { store, caller } = state;
    const isAdmin = caller.roles.includes("admin");
    const isPgm = caller.roles.includes("programManager");

    state.requests.push({
      method,
      path,
      query,
      headers: request.headers(),
      body,
    });

    if (state.refusal && state.refusal.method === method && state.refusal.path.test(path)) {
      await fulfillError(route, state.refusal);
      return;
    }

    // --- Queue reads -------------------------------------------------------
    if (method === "GET" && path === "/unassignedQueue") {
      const entries = store.projects
        .filter((p) => p.ownerUserId === null && p.ownerGroupId === null)
        .map(unassignedEntry);
      await fulfillJson(route, 200, entries, countHeaders(entries.length));
      return;
    }
    if (method === "GET" && path === "/groupQueue") {
      const groupId = query.groupId ?? null;
      const administered = caller.administeredOf;
      const member = caller.memberOf;
      if (groupId !== null) {
        const allowed = isAdmin || administered.includes(groupId) || member.includes(groupId);
        if (!allowed) {
          await fulfillError(route, {
            status: 403,
            reason: "Forbidden",
            message: "Caller is not a member or administrator of that user group",
            correlationId: "corr-group-queue-403",
          });
          return;
        }
      } else if (!isAdmin && administered.length === 0 && member.length === 0) {
        await fulfillError(route, {
          status: 403,
          reason: "Forbidden",
          message: "Caller is not a member or administrator of any user group",
          correlationId: "corr-group-queue-403",
        });
        return;
      }
      let entries = store.projects.filter((p) => p.ownerGroupId !== null);
      if (!isAdmin) {
        const visible = new Set([...administered, ...member]);
        entries = entries.filter((p) => p.ownerGroupId !== null && visible.has(p.ownerGroupId));
      }
      if (groupId !== null) entries = entries.filter((p) => p.ownerGroupId === groupId);
      const resources = entries.map((p) =>
        groupQueueEntry(p, groupNameOf(store, p.ownerGroupId ?? "") ?? p.ownerGroupId ?? ""),
      );
      await fulfillJson(route, 200, resources, countHeaders(resources.length));
      return;
    }

    // --- Eligible assignment targets --------------------------------------
    if (method === "GET" && path === "/assignmentTarget") {
      const kind = query.kind ?? "person";
      const search = (query.search ?? "").trim().toLowerCase();
      const projectId = query.customerProjectId ?? null;
      const taskId = query.projectTaskId ?? null;
      if ((projectId === null) === (taskId === null)) {
        await fulfillError(route, {
          status: 400,
          reason: "InvalidInput",
          message: "Exactly one of customerProjectId or projectTaskId is required",
          correlationId: "corr-targets-400",
        });
        return;
      }
      if (kind === "group") {
        if (taskId !== null) {
          await fulfillError(route, {
            status: 400,
            reason: "InvalidInput",
            message: "kind=group is only offered for a customer project",
            correlationId: "corr-targets-400",
          });
          return;
        }
        if (!isAdmin) {
          await fulfillError(route, {
            status: 403,
            reason: "Forbidden",
            message: "Access denied by policy",
            correlationId: "corr-targets-403",
          });
          return;
        }
        const entries = store.groups
          .map((g) => ({ id: g.id, kind: "group" as const, displayName: g.name }))
          .filter((entry) => search.length === 0 || entry.displayName.toLowerCase().includes(search));
        await fulfillJson(route, 200, entries, countHeaders(entries.length));
        return;
      }

      let scopeProject: Project | undefined;
      let currentOwner: string | null = null;
      if (taskId !== null) {
        const task = store.tasks.find((t) => t.id === taskId);
        if (!task) {
          await fulfillError(route, {
            status: 404,
            reason: "NotFound",
            message: `project task '${taskId}' does not exist`,
            correlationId: "corr-targets-404",
          });
          return;
        }
        scopeProject = store.projects.find((p) => p.id === task.customerProjectId);
        if (!scopeProject) {
          await fulfillError(route, {
            status: 404,
            reason: "NotFound",
            message: `customer project '${task.customerProjectId}' does not exist`,
            correlationId: "corr-targets-404",
          });
          return;
        }
        currentOwner = task.owner;
        const allowed = isAdmin || isPgm || scopeProject.ownerUserId === caller.sub;
        if (!allowed) {
          await fulfillError(route, {
            status: 403,
            reason: "Forbidden",
            message: `Caller may not assign or transfer task '${taskId}'`,
            correlationId: "corr-targets-403",
          });
          return;
        }
      } else {
        scopeProject = store.projects.find((p) => p.id === projectId);
        if (!scopeProject) {
          await fulfillError(route, {
            status: 404,
            reason: "NotFound",
            message: `customer project '${projectId}' does not exist`,
            correlationId: "corr-targets-404",
          });
          return;
        }
        const projectIdValue = scopeProject.id;
        if (scopeProject.ownerGroupId !== null) {
          const allowed = isAdmin || caller.administeredOf.includes(scopeProject.ownerGroupId);
          if (!allowed) {
            await fulfillError(route, {
              status: 403,
              reason: "Forbidden",
              message: `Caller may not assign or transfer project '${projectIdValue}'`,
              correlationId: "corr-targets-403",
            });
            return;
          }
        } else if (scopeProject.ownerUserId !== null) {
          const allowed = isAdmin || isPgm || scopeProject.ownerUserId === caller.sub;
          if (!allowed) {
            await fulfillError(route, {
              status: 403,
              reason: "Forbidden",
              message: `Caller may not assign or transfer project '${projectIdValue}'`,
              correlationId: "corr-targets-403",
            });
            return;
          }
        } else {
          const allowed =
            isAdmin || isPgm || caller.roles.includes("customerProjectManager");
          if (!allowed) {
            await fulfillError(route, {
              status: 403,
              reason: "Forbidden",
              message: `Caller may not assign or transfer project '${projectIdValue}'`,
              correlationId: "corr-targets-403",
            });
            return;
          }
        }
      }

      let candidates = store.people.filter((p) =>
        taskId !== null
          ? p.active && p.id !== currentOwner
          : p.active && p.projectManager && p.covers.includes(scopeProject.customerExternalId),
      );
      if (taskId === null && scopeProject.ownerGroupId !== null && !isAdmin) {
        const owningGroup = scopeProject.ownerGroupId;
        candidates = candidates.filter((p) => p.groupIds.includes(owningGroup));
      }
      const entries = candidates
        .map((p) => {
          const groups = p.groupIds
            .map((id) => ({ id, name: groupNameOf(store, id) }))
            .filter((g): g is GroupRef => typeof g.name === "string");
          return {
            id: p.id,
            kind: "person" as const,
            displayName: p.displayName,
            ...(groups.length > 0 ? { userGroups: groups } : {}),
          };
        })
        .filter(
          (entry) =>
            search.length === 0 ||
            entry.displayName.toLowerCase().includes(search) ||
            (entry.userGroups ?? []).some((g) => g.name.toLowerCase().includes(search)),
        );
      await fulfillJson(route, 200, entries, countHeaders(entries.length));
      return;
    }

    // --- Project reads -----------------------------------------------------
    if (method === "GET" && path === "/customerProject") {
      const resources = store.projects.map(customerProjectResource);
      await fulfillJson(route, 200, resources, countHeaders(resources.length));
      return;
    }
    if (method === "GET" && path.startsWith("/customerProject/")) {
      const rest = path.slice("/customerProject/".length);
      if (rest.includes("/")) {
        await fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: `operation not found: ${path}`,
          correlationId: "corr-mock-404",
        });
        return;
      }
      const p = store.projects.find((item) => item.id === rest);
      if (!p) {
        await fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: `customer project '${rest}' does not exist`,
          correlationId: "corr-project-404",
        });
        return;
      }
      await fulfillJson(route, 200, customerProjectResource(p));
      return;
    }
    if (method === "GET" && path === "/projectTask") {
      const projectIdFilter = query.customerProjectId ?? null;
      const tasks = store.tasks.filter(
        (t) => projectIdFilter === null || t.customerProjectId === projectIdFilter,
      );
      const resources = tasks.map(taskResource);
      await fulfillJson(route, 200, resources, countHeaders(resources.length));
      return;
    }
    if (method === "GET" && path === "/projectChecklist") {
      await fulfillJson(route, 200, [], countHeaders(0));
      return;
    }
    if (method === "GET" && path === "/projectChecklistItem") {
      await fulfillJson(route, 200, [], countHeaders(0));
      return;
    }
    if (method === "GET" && path === "/projectSite") {
      await fulfillJson(route, 200, [], countHeaders(0));
      return;
    }
    if (method === "GET" && path === "/milestone") {
      await fulfillJson(route, 200, [], countHeaders(0));
      return;
    }

    // --- Follow-ups and overdue -------------------------------------------
    if (method === "GET" && path === "/myFollowUps") {
      const projects = store.projects
        .filter((p) => p.ownerUserId === caller.sub)
        .map((p) => ({
          id: p.id,
          name: p.name,
          customerExternalId: p.customerExternalId,
          state: p.state,
          executionReadiness: p.executionReadiness,
          ownerDisplayName: p.ownerDisplayName ?? null,
        }));
      const tasks = store.tasks
        .filter((t) => t.owner === caller.sub)
        .map((t) => ({
          id: t.id,
          title: t.title,
          customerProjectId: t.customerProjectId,
          status: t.status,
          dueDate: t.dueDate ?? null,
          overdue: isTaskOverdue(t),
          ownerDisplayName: t.ownerDisplayName ?? null,
        }));
      await fulfillJson(route, 200, { projects, tasks });
      return;
    }
    if (method === "GET" && path === "/overdueTask") {
      const entries = store.overdue.map((o) => ({
        id: o.id,
        title: o.title,
        customerProjectId: o.customerProjectId,
        customerExternalId: o.customerExternalId ?? null,
        owner: o.owner,
        ownerDisplayName: o.ownerDisplayName ?? null,
        dueDate: o.dueDate,
        daysPastDue: o.daysPastDue,
        status: o.status,
      }));
      await fulfillJson(route, 200, entries, countHeaders(entries.length));
      return;
    }

    // --- Assignment commands ----------------------------------------------
    if (method === "POST" && path.startsWith("/customerProject/")) {
      const rest = path.slice("/customerProject/".length);
      const parts = rest.split("/");
      const projectId = parts[0] ?? "";
      const action = parts[1] ?? "";
      const p = store.projects.find((item) => item.id === projectId);
      if (!p) {
        await fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: `customer project '${projectId}' does not exist`,
          correlationId: "corr-project-404",
        });
        return;
      }
      if (action === "claim") {
        p.ownerUserId = caller.sub;
        p.ownerGroupId = null;
        p.ownerGroupName = null;
        p.ownerDisplayName = caller.displayName;
        await fulfillJson(route, 200, customerProjectResource(p));
        return;
      }
      if (action === "assign" || action === "transfer") {
        const targetOwner = typeof body?.targetOwner === "string" ? body.targetOwner : null;
        const targetGroupId = typeof body?.targetGroupId === "string" ? body.targetGroupId : null;
        if ((targetOwner === null) === (targetGroupId === null)) {
          await fulfillError(route, {
            status: 400,
            reason: "InvalidInput",
            message: "Exactly one of targetOwner or targetGroupId is required",
            correlationId: "corr-assign-400",
          });
          return;
        }
        if (targetGroupId !== null) {
          const groupName = groupNameOf(store, targetGroupId) ?? targetGroupId;
          p.ownerGroupId = targetGroupId;
          p.ownerGroupName = groupName;
          p.ownerDisplayName = groupName;
          p.ownerUserId = null;
        } else if (targetOwner !== null) {
          p.ownerUserId = targetOwner;
          p.ownerGroupId = null;
          p.ownerGroupName = null;
          p.ownerDisplayName =
            targetOwner === caller.sub
              ? caller.displayName
              : labelOfPerson(store, targetOwner, targetOwner);
        }
        await fulfillJson(route, 200, customerProjectResource(p));
        return;
      }
      await fulfillError(route, {
        status: 404,
        reason: "NotFound",
        message: `operation not found: ${path}`,
        correlationId: "corr-mock-404",
      });
      return;
    }
    if (method === "POST" && path.startsWith("/projectTask/")) {
      const rest = path.slice("/projectTask/".length);
      const parts = rest.split("/");
      const taskId = parts[0] ?? "";
      const action = parts[1] ?? "";
      const task = store.tasks.find((t) => t.id === taskId);
      if (!task) {
        await fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: `project task '${taskId}' does not exist`,
          correlationId: "corr-task-404",
        });
        return;
      }
      if (action === "transfer") {
        const targetOwner = typeof body?.targetOwner === "string" ? body.targetOwner : "";
        task.owner = targetOwner;
        task.ownerDisplayName =
          targetOwner === caller.sub
            ? caller.displayName
            : labelOfPerson(store, targetOwner, targetOwner);
        await fulfillJson(route, 200, taskResource(task));
        return;
      }
      await fulfillError(route, {
        status: 404,
        reason: "NotFound",
        message: `operation not found: ${path}`,
        correlationId: "corr-mock-404",
      });
      return;
    }

    await fulfillError(route, {
      status: 404,
      reason: "NotFound",
      message: `operation not found: ${method} ${path}`,
      correlationId: "corr-mock-404",
    });
  });
}

/** Mock the AppSync Events WebSocket (the transport's frame protocol). */
async function mockLiveSocket(page: Page): Promise<{
  emit: (channel: string, envelope: unknown) => Promise<void>;
}> {
  const subscriptions = new Map<string, { ws: WebSocketRoute; id: string }>();
  await page.routeWebSocket(/\/event\/realtime/, (ws) => {
    ws.onMessage((message) => {
      const raw = typeof message === "string" ? message : message.toString();
      let frame: { type?: string; id?: string; channel?: string };
      try {
        frame = JSON.parse(raw) as typeof frame;
      } catch {
        return;
      }
      if (frame.type === "connection_init") {
        ws.send(JSON.stringify({ type: "connection_ack", connectionTimeoutMs: 300_000 }));
        return;
      }
      if (frame.type === "subscribe" && typeof frame.id === "string") {
        if (typeof frame.channel === "string") {
          subscriptions.set(frame.channel, { ws, id: frame.id });
        }
        ws.send(JSON.stringify({ type: "subscribe_success", id: frame.id }));
        return;
      }
      if (frame.type === "unsubscribe" && typeof frame.id === "string") {
        ws.send(JSON.stringify({ type: "unsubscribe_success", id: frame.id }));
      }
    });
  });
  return {
    async emit(channel, envelope) {
      for (let attempt = 0; attempt < 100; attempt += 1) {
        const sub = subscriptions.get(channel);
        if (sub) {
          sub.ws.send(
            JSON.stringify({
              type: "data",
              id: sub.id,
              event: [JSON.stringify(envelope)],
            }),
          );
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 100));
      }
      throw new Error(`no live subscription for channel ${channel}`);
    },
  };
}

/** Register the mocked session and API on a page (once per page). */
async function preparePortal(page: Page, state: MockState): Promise<void> {
  await mockAuth(page, state);
  await mockProjectApi(page, state);
}

/** Navigate an already-prepared page to `path`, signing in through the mocked flow. */
async function navigatePortal(page: Page, state: MockState, path: string): Promise<void> {
  state.landingPath = path;
  await page.goto(`${BASE_URL}${path}`);
  await page.waitForSelector(
    '[data-testid="sign-in"], [data-testid="portal-shell"], [data-testid="readonly-mode"]',
    { timeout: 30_000 },
  );
  const signIn = page.getByTestId("sign-in");
  if (await signIn.isVisible().catch(() => false)) {
    await signIn.click();
  }
  await expect(page.getByTestId("portal-shell").or(page.getByTestId("readonly-mode"))).toBeVisible({
    timeout: 30_000,
  });
}

/** Open the portal at `path` with the mocked session and API. */
async function openPortal(page: Page, state: MockState, path: string): Promise<void> {
  await preparePortal(page, state);
  await navigatePortal(page, state, path);
}

/* -------------------------------------------------------------------------- */
/* Requirement: A platform admin assigns a project to a user group            */
/* -------------------------------------------------------------------------- */

test("Admin picks a user group from a list for a new project", async ({ page }) => {
  const store = makeStore();
  store.projects.push(project("proj-u", { name: "Acme new project" }));
  const state = makeState(store, makeCaller({ sub: "admin-1", roles: ["admin"] }));
  await openPortal(page, state, "/queue");

  await expect(page.getByTestId("queue-row-proj-u")).toBeVisible({ timeout: 15_000 });
  await page.getByTestId("queue-assign-proj-u").click();
  const dialog = page.getByTestId("queue-assign-dialog");
  await expect(dialog).toBeVisible();
  await dialog.getByTestId("queue-assign-tab-group").click();

  // No field in the action accepts a typed group identifier.
  expect(await dialog.locator('input:not([type="search"])').count()).toBe(0);

  await dialog.getByTestId("queue-assign-picker-search").fill("Conn");
  await expect(dialog.getByTestId(`queue-assign-picker-option-${G1}`)).toBeVisible({
    timeout: 15_000,
  });
  await expect(dialog.getByTestId(`queue-assign-picker-option-${G2}`)).toHaveCount(0);

  await dialog.getByTestId(`queue-assign-picker-option-${G1}`).click();
  await expect(dialog.getByTestId(`queue-assign-picker-selected-${G1}`)).toBeVisible();
  await expect(dialog.getByTestId("queue-assign-confirm")).toBeEnabled();
  await dialog.getByTestId("queue-assign-confirm").click();

  // The dialog closes and the project leaves the unassigned queue without a reload.
  await expect(dialog).toBeHidden({ timeout: 15_000 });
  await expect(page.getByTestId("queue-row-proj-u")).toBeHidden({ timeout: 15_000 });

  const assignRequests = state.requests.filter(
    (req) => req.method === "POST" && req.path === "/customerProject/proj-u/assign",
  );
  expect(assignRequests).toHaveLength(1);
  expect(assignRequests[0]?.body).toEqual({ targetGroupId: G1 });
  expect(assignRequests[0]?.headers["idempotency-key"]).toBeTruthy();

  // The project now appears in "Connectivity PMs"'s queue.
  await navigatePortal(page, state, "/group-queue");
  await expect(page.getByTestId("group-queue-row-proj-u")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("group-queue-owning-group-proj-u")).toHaveText(G1_NAME);
});

test("A group list with no match offers nothing to select", async ({ page }) => {
  const store = makeStore();
  store.projects.push(project("proj-u", { name: "Acme new project" }));
  const state = makeState(store, makeCaller({ sub: "admin-1", roles: ["admin"] }));
  await openPortal(page, state, "/queue");

  await page.getByTestId("queue-assign-proj-u").click();
  const dialog = page.getByTestId("queue-assign-dialog");
  await expect(dialog).toBeVisible();
  await dialog.getByTestId("queue-assign-tab-group").click();
  await expect(dialog.getByTestId(`queue-assign-picker-option-${G1}`)).toBeVisible({
    timeout: 15_000,
  });
  await dialog.getByTestId("queue-assign-picker-search").fill("Zzz");
  await expect(dialog.getByTestId("queue-assign-picker-empty")).toBeVisible({ timeout: 15_000 });
  await expect(dialog.locator('[data-testid^="queue-assign-picker-option-"]')).toHaveCount(0);
  await expect(dialog.getByTestId("queue-assign-confirm")).toBeDisabled();
});

test("A platform admin reassigns a project from one group to another from the list", async ({
  page,
}) => {
  const store = makeStore();
  store.projects.push(
    project("proj-g", {
      name: "Acme queued",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const state = makeState(store, makeCaller({ sub: "admin-1", roles: ["admin"] }));
  await openPortal(page, state, "/group-queue");

  await expect(page.getByTestId("group-queue-row-proj-g")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("group-queue-owning-group-proj-g")).toHaveText(G1_NAME);
  await page.getByTestId("group-queue-transfer-proj-g").click();

  const dialog = page.getByTestId("group-queue-transfer-dialog");
  await expect(dialog).toBeVisible();
  await dialog.getByTestId("group-queue-transfer-tab-group").click();
  await expect(dialog.getByTestId(`group-queue-transfer-picker-option-${G2}`)).toBeVisible({
    timeout: 15_000,
  });
  await dialog.getByTestId(`group-queue-transfer-picker-option-${G2}`).click();
  await dialog.getByTestId("group-queue-transfer-confirm").click();

  await expect(dialog).toBeHidden({ timeout: 15_000 });
  // The row stays (the project is still queued) and shows the new owning group
  // without a reload.
  await expect(page.getByTestId("group-queue-row-proj-g")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("group-queue-owning-group-proj-g")).toHaveText(G2_NAME);
  const transferRequests = state.requests.filter(
    (req) => req.method === "POST" && req.path === "/customerProject/proj-g/transfer",
  );
  expect(transferRequests).toHaveLength(1);
  expect(transferRequests[0]?.body).toEqual({ targetGroupId: G2 });
});

/* -------------------------------------------------------------------------- */
/* Requirement: searchable eligible lists (people, members, task transfer)    */
/* -------------------------------------------------------------------------- */

test("Assign dialog lists eligible people with their names and groups", async ({ page }) => {
  const store = makeStore();
  store.projects.push(project("proj-u", { name: "Acme new project" }));
  const state = makeState(store, makeCaller({ sub: "admin-1", roles: ["admin"] }));
  await openPortal(page, state, "/queue");

  await page.getByTestId("queue-assign-proj-u").click();
  const dialog = page.getByTestId("queue-assign-dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog.getByTestId("queue-assign-picker-option-pm-2")).toContainText(
    "pm-2@example.internal",
  );
  await expect(dialog.getByTestId("queue-assign-picker-option-pm-2")).toContainText(G1_NAME);
  // Only eligible people: no pm-3 (covers another customer), ops-1 (not a PM)
  // or u-9 (inactive).
  await expect(dialog.getByTestId("queue-assign-picker-option-pm-3")).toHaveCount(0);
  await expect(dialog.getByTestId("queue-assign-picker-option-ops-1")).toHaveCount(0);
  await expect(dialog.getByTestId("queue-assign-picker-option-u-9")).toHaveCount(0);
  // No dialog field accepts a typed user identifier.
  expect(await dialog.locator('input:not([type="search"])').count()).toBe(0);

  await dialog.getByTestId("queue-assign-picker-search").fill("pm-2");
  await expect(dialog.getByTestId("queue-assign-picker-option-pm-2")).toBeVisible({
    timeout: 15_000,
  });
  await expect(dialog.locator('[data-testid^="queue-assign-picker-option-"]')).toHaveCount(1);
  await dialog.getByTestId("queue-assign-picker-option-pm-2").click();
  await dialog.getByTestId("queue-assign-confirm").click();

  await expect(dialog).toBeHidden({ timeout: 15_000 });
  await expect(page.getByTestId("queue-row-proj-u")).toBeHidden({ timeout: 15_000 });
  const assignRequests = state.requests.filter(
    (req) => req.method === "POST" && req.path === "/customerProject/proj-u/assign",
  );
  expect(assignRequests[0]?.body).toEqual({ targetOwner: "pm-2" });
});

test("A list with no match offers nothing to select", async ({ page }) => {
  const store = makeStore();
  store.projects.push(project("proj-u", { name: "Acme new project" }));
  const state = makeState(store, makeCaller({ sub: "admin-1", roles: ["admin"] }));
  await openPortal(page, state, "/queue");

  await page.getByTestId("queue-assign-proj-u").click();
  const dialog = page.getByTestId("queue-assign-dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog.getByTestId("queue-assign-picker-option-pm-2")).toBeVisible({
    timeout: 15_000,
  });
  await dialog.getByTestId("queue-assign-picker-search").fill("Zzz");
  await expect(dialog.getByTestId("queue-assign-picker-empty")).toBeVisible({ timeout: 15_000 });
  await expect(dialog.locator('[data-testid^="queue-assign-picker-option-"]')).toHaveCount(0);
  await expect(dialog.getByTestId("queue-assign-confirm")).toBeDisabled();
});

/* -------------------------------------------------------------------------- */
/* Requirement: group queues and group assignment in the portal               */
/* -------------------------------------------------------------------------- */

test("A member sees their group's queue", async ({ page }) => {
  const store = makeStore();
  store.projects.push(
    project("proj-q", {
      name: "Acme queued project",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const state = makeState(
    store,
    makeCaller({ sub: "pm-2", roles: ["customerProjectManager"], memberOf: [G1] }),
  );
  await openPortal(page, state, "/group-queue");

  const row = page.getByTestId("group-queue-row-proj-q");
  await expect(row).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("group-queue-project-proj-q")).toContainText("Acme queued project");
  await expect(page.getByTestId("group-queue-customer-proj-q")).toHaveText("c-1");
  await expect(page.getByTestId("group-queue-owning-group-proj-q")).toHaveText(G1_NAME);
  await expect(page.getByTestId("group-queue-created-proj-q")).not.toHaveText("—");
  await expect(page.getByTestId("group-queue-claim-proj-q")).toBeVisible();
  await expect(page.getByTestId("group-queue-poll-interval")).toContainText("30s");
});

test("A group admin sees only the queues they administer and is offered assign", async ({
  page,
}) => {
  const store = makeStore();
  store.projects.push(
    project("proj-a", {
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
    project("proj-b", {
      ownerGroupId: G2,
      ownerGroupName: G2_NAME,
      ownerDisplayName: G2_NAME,
    }),
  );
  const state = makeState(
    store,
    makeCaller({ sub: "gadmin-1", roles: ["customerProjectManager"], administeredOf: [G1] }),
  );
  await openPortal(page, state, "/group-queue");

  await expect(page.getByTestId("group-queue-row-proj-a")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("group-queue-row-proj-b")).toHaveCount(0);
  await expect(page.getByTestId("group-queue-assign-proj-a")).toBeVisible();
  await expect(page.getByTestId("group-queue-transfer-proj-a")).toHaveCount(0);
});

test("A platform admin sees every group's queue", async ({ page }) => {
  const store = makeStore();
  store.projects.push(
    project("proj-a", {
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
    project("proj-b", {
      ownerGroupId: G2,
      ownerGroupName: G2_NAME,
      ownerDisplayName: G2_NAME,
    }),
  );
  const state = makeState(store, makeCaller({ sub: "admin-1", roles: ["admin"] }));
  await openPortal(page, state, "/group-queue");

  await expect(page.getByTestId("group-queue-row-proj-a")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("group-queue-row-proj-b")).toBeVisible();
  await expect(page.getByTestId("group-queue-owning-group-proj-a")).toHaveText(G1_NAME);
  await expect(page.getByTestId("group-queue-owning-group-proj-b")).toHaveText(G2_NAME);
  await expect(page.getByTestId("group-queue-assign-proj-a")).toBeVisible();
  await expect(page.getByTestId("group-queue-transfer-proj-a")).toBeVisible();
  await expect(page.getByTestId("group-queue-group-selector")).toBeVisible();
  await expect(page.getByTestId(`group-queue-group-${G1_NAME}`)).toBeVisible();
  await expect(page.getByTestId(`group-queue-group-${G2_NAME}`)).toBeVisible();
});

test("Other callers see no group queue", async ({ page }) => {
  const store = makeStore();
  store.projects.push(
    project("proj-a", {
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const state = makeState(store, makeCaller({ sub: "ro-1", roles: ["internalReadOnly"] }));
  await openPortal(page, state, "/group-queue");

  await expect(page.getByTestId("access-refused")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("access-refused-reason")).toHaveText("Forbidden");
  await expect(page.getByTestId("access-refused-correlation-id")).toHaveText(
    "corr-group-queue-403",
  );
  await expect(page.locator('[data-testid^="group-queue-row"]')).toHaveCount(0);
});

test("A group admin assigns a queued project to a member and the member sees it in my follow-ups", async ({
  page,
}) => {
  const store = makeStore();
  store.projects.push(
    project("proj-q", {
      name: "Acme queued project",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const adminState = makeState(
    store,
    makeCaller({
      sub: "group-admin-1",
      roles: ["customerProjectManager"],
      administeredOf: [G1],
    }),
  );
  await openPortal(page, adminState, "/group-queue");

  await expect(page.getByTestId("group-queue-row-proj-q")).toBeVisible({ timeout: 15_000 });
  await page.getByTestId("group-queue-assign-proj-q").click();
  const dialog = page.getByTestId("group-queue-assign-dialog");
  await expect(dialog).toBeVisible();
  // The dialog lists only members of the group, with names and group names.
  await expect(dialog.getByTestId("group-queue-assign-picker-option-pm-2")).toContainText(
    "pm-2@example.internal",
  );
  await expect(dialog.getByTestId("group-queue-assign-picker-option-pm-2")).toContainText(G1_NAME);
  await expect(dialog.getByTestId("group-queue-assign-picker-option-pm-1")).toHaveCount(0);
  await expect(dialog.getByTestId("group-queue-assign-picker-option-pm-4")).toHaveCount(0);
  expect(await dialog.locator('input:not([type="search"])').count()).toBe(0);

  await dialog.getByTestId("group-queue-assign-picker-option-pm-2").click();
  await dialog.getByTestId("group-queue-assign-confirm").click();
  await expect(dialog).toBeHidden({ timeout: 15_000 });
  // The row leaves the assigning user's own view without a reload.
  await expect(page.getByTestId("group-queue-row-proj-q")).toBeHidden({ timeout: 15_000 });
  const assignRequests = adminState.requests.filter(
    (req) => req.method === "POST" && req.path === "/customerProject/proj-q/assign",
  );
  expect(assignRequests[0]?.body).toEqual({ targetOwner: "pm-2" });

  // The member now sees the project in My follow-ups (a second browser).
  const memberState = makeState(
    store,
    makeCaller({
      sub: "pm-2",
      roles: ["customerProjectManager"],
      memberOf: [G1],
      displayName: "pm-2@example.internal",
    }),
  );
  const memberPage = await page.context().newPage();
  await openPortal(memberPage, memberState, "/follow-ups");
  await expect(memberPage.getByTestId("followup-project-row-proj-q")).toBeVisible({
    timeout: 15_000,
  });
  await expect(memberPage.getByTestId("followup-project-owner-proj-q")).toHaveText(
    "pm-2@example.internal",
  );
  await memberPage.close();
});

test("A member claims a queued project and the row leaves the queue without a reload", async ({
  page,
}) => {
  const store = makeStore();
  store.projects.push(
    project("proj-q", {
      name: "Acme queued project",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const state = makeState(
    store,
    makeCaller({
      sub: "pm-2",
      roles: ["customerProjectManager"],
      memberOf: [G1],
      displayName: "pm-2@example.internal",
    }),
  );
  await openPortal(page, state, "/group-queue");

  await expect(page.getByTestId("group-queue-row-proj-q")).toBeVisible({ timeout: 15_000 });
  await page.getByTestId("group-queue-claim-proj-q").click();
  await page.getByTestId("group-queue-claim-confirm-proj-q").click();
  await expect(page.getByTestId("group-queue-row-proj-q")).toBeHidden({ timeout: 15_000 });
  const claimRequests = state.requests.filter(
    (req) => req.method === "POST" && req.path === "/customerProject/proj-q/claim",
  );
  expect(claimRequests).toHaveLength(1);
  expect(store.projects[0]?.ownerUserId).toBe("pm-2");
  expect(store.projects[0]?.ownerGroupId).toBeNull();
});

test("A member is offered claim in a group whose members do not cover the project's customer", async ({
  page,
}) => {
  const store = makeStore();
  store.projects.push(
    project("proj-c1", {
      name: "Acme customer one",
      customerExternalId: "c-1",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const state = makeState(
    store,
    makeCaller({ sub: "pm-3", roles: ["customerProjectManager"], memberOf: [G1] }),
    {
      refusal: {
        method: "POST",
        path: /^\/customerProject\/proj-c1\/claim$/,
        status: 400,
        reason: "InvalidTarget",
        message: "User 'pm-3' does not cover customer 'c-1'",
        correlationId: "corr-claim-400",
      },
    },
  );
  await openPortal(page, state, "/group-queue");

  await expect(page.getByTestId("group-queue-claim-proj-c1")).toBeVisible({ timeout: 15_000 });
  await page.getByTestId("group-queue-claim-proj-c1").click();
  await page.getByTestId("group-queue-claim-confirm-proj-c1").click();
  const notice = page.getByTestId("refusal-notice");
  await expect(notice).toBeVisible({ timeout: 15_000 });
  await expect(notice).toHaveAttribute("data-variant", "refusal");
  await expect(page.getByTestId("refusal-message")).toContainText(
    "does not cover customer 'c-1'",
  );
  await expect(page.getByTestId("refusal-reason")).toHaveText("InvalidTarget");
  await expect(page.getByTestId("refusal-correlation-id")).toHaveText("corr-claim-400");
  // The project still waits in the group's queue, owner unchanged.
  await expect(page.getByTestId("group-queue-row-proj-c1")).toBeVisible();
  expect(store.projects[0]?.ownerGroupId).toBe(G1);
});

test("A 403 refusal renders as access refused with reason and correlation id", async ({
  page,
}) => {
  const store = makeStore();
  store.projects.push(
    project("proj-q", {
      name: "Acme queued project",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const state = makeState(
    store,
    makeCaller({ sub: "pm-2", roles: ["customerProjectManager"], memberOf: [G1] }),
    {
      refusal: {
        method: "POST",
        path: /^\/customerProject\/proj-q\/claim$/,
        status: 403,
        reason: "Forbidden",
        message:
          "Caller is not a member of the user group that owns project 'proj-q'",
        correlationId: "corr-claim-403",
      },
    },
  );
  await openPortal(page, state, "/group-queue");

  await page.getByTestId("group-queue-claim-proj-q").click();
  await page.getByTestId("group-queue-claim-confirm-proj-q").click();
  const notice = page.getByTestId("refusal-notice");
  await expect(notice).toBeVisible({ timeout: 15_000 });
  await expect(notice).toHaveAttribute("data-variant", "access-refused");
  await expect(page.getByTestId("refusal-reason")).toHaveText("Forbidden");
  await expect(page.getByTestId("refusal-correlation-id")).toHaveText("corr-claim-403");
  await expect(page.getByTestId("refusal-message")).toContainText(
    "Caller is not a member of the user group that owns project 'proj-q'",
  );
  // The row stays in the queue; the owner did not change.
  await expect(page.getByTestId("group-queue-row-proj-q")).toBeVisible();
  expect(store.projects[0]?.ownerGroupId).toBe(G1);
});

test("Group admin's assign dialog lists only members of the group", async ({ page }) => {
  const store = makeStore();
  store.projects.push(
    project("proj-q", {
      name: "Acme queued project",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const state = makeState(
    store,
    makeCaller({
      sub: "group-admin-1",
      roles: ["customerProjectManager"],
      administeredOf: [G1],
    }),
  );
  await openPortal(page, state, "/group-queue");

  await page.getByTestId("group-queue-assign-proj-q").click();
  const dialog = page.getByTestId("group-queue-assign-dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog.getByTestId("group-queue-assign-picker-option-pm-2")).toContainText(
    G1_NAME,
  );
  await expect(dialog.getByTestId("group-queue-assign-picker-option-pm-4")).toHaveCount(0);
  await dialog.getByTestId("group-queue-assign-picker-search").fill("Zzz");
  await expect(dialog.getByTestId("group-queue-assign-picker-empty")).toBeVisible({
    timeout: 15_000,
  });
  await expect(dialog.getByTestId("group-queue-assign-confirm")).toBeDisabled();
});

test("Group assign refused for a non-member names the group", async ({ page }) => {
  const store = makeStore();
  store.projects.push(
    project("proj-q", {
      name: "Acme queued project",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const state = makeState(
    store,
    makeCaller({
      sub: "group-admin-1",
      roles: ["customerProjectManager"],
      administeredOf: [G1],
    }),
    {
      refusal: {
        method: "POST",
        path: /^\/customerProject\/proj-q\/assign$/,
        status: 403,
        reason: "Forbidden",
        message: "User 'pm-3' is not a member of user group 'Connectivity PMs'",
        correlationId: "corr-assign-403",
      },
    },
  );
  await openPortal(page, state, "/group-queue");

  await page.getByTestId("group-queue-assign-proj-q").click();
  const dialog = page.getByTestId("group-queue-assign-dialog");
  await expect(dialog).toBeVisible();
  await dialog.getByTestId("group-queue-assign-picker-option-pm-2").click();
  await dialog.getByTestId("group-queue-assign-confirm").click();

  // The refusal renders inside the still-open dialog.
  await expect(dialog.getByTestId("refusal-notice")).toBeVisible({ timeout: 15_000 });
  await expect(dialog.getByTestId("refusal-notice")).toHaveAttribute(
    "data-variant",
    "access-refused",
  );
  await expect(dialog.getByTestId("refusal-message")).toContainText(
    "is not a member of user group 'Connectivity PMs'",
  );
  await expect(dialog.getByTestId("refusal-reason")).toHaveText("Forbidden");
  await expect(dialog.getByTestId("refusal-correlation-id")).toHaveText("corr-assign-403");
  await expect(page.getByTestId("group-queue-row-proj-q")).toBeVisible();
  expect(store.projects[0]?.ownerGroupId).toBe(G1);
});

test("A refused transfer shows that the caller may not transfer", async ({ page }) => {
  const store = makeStore();
  store.projects.push(
    project("proj-g", {
      name: "Acme queued",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const state = makeState(
    store,
    makeCaller({ sub: "admin-1", roles: ["admin"] }),
    {
      refusal: {
        method: "POST",
        path: /^\/customerProject\/proj-g\/transfer$/,
        status: 403,
        reason: "Forbidden",
        message: "pm-2 may not transfer a project it does not own or oversee",
        correlationId: "corr-transfer-403",
      },
    },
  );
  await openPortal(page, state, "/group-queue");

  await page.getByTestId("group-queue-transfer-proj-g").click();
  const dialog = page.getByTestId("group-queue-transfer-dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog.getByTestId("group-queue-transfer-picker-option-pm-2")).toBeVisible({
    timeout: 15_000,
  });
  await dialog.getByTestId("group-queue-transfer-picker-option-pm-2").click();
  await dialog.getByTestId("group-queue-transfer-confirm").click();

  await expect(dialog.getByTestId("refusal-notice")).toBeVisible({ timeout: 15_000 });
  await expect(dialog.getByTestId("refusal-notice")).toHaveAttribute(
    "data-variant",
    "access-refused",
  );
  await expect(dialog.getByTestId("refusal-message")).toContainText(
    "may not transfer a project it does not own or oversee",
  );
  await expect(dialog.getByTestId("refusal-reason")).toHaveText("Forbidden");
  await expect(dialog.getByTestId("refusal-correlation-id")).toHaveText("corr-transfer-403");
  await expect(page.getByTestId("group-queue-row-proj-g")).toBeVisible();
  expect(store.projects[0]?.ownerGroupId).toBe(G1);
});

test("Task transfer dialog lists active users with names and groups", async ({ page }) => {
  const store = makeStore();
  store.projects.push(
    project("p1", {
      name: "Acme owned project",
      ownerUserId: "pm-1",
      ownerDisplayName: "pm-1@example.internal",
    }),
  );
  store.tasks.push({
    id: "t1",
    customerProjectId: "p1",
    title: "Install CPE",
    owner: "pm-1",
    ownerDisplayName: "pm-1@example.internal",
    status: "open",
    dueDate: "2027-01-10T00:00:00Z",
  });
  const state = makeState(
    store,
    makeCaller({ sub: "pm-1", roles: ["customerProjectManager"], displayName: "pm-1@example.internal" }),
  );
  await openPortal(page, state, "/projects/p1");

  await expect(page.getByTestId("task-owner-t1")).toHaveText("pm-1@example.internal", {
    timeout: 15_000,
  });
  await page.getByTestId("task-transfer-t1").click();
  const dialog = page.getByTestId("task-transfer-dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog.getByTestId("task-transfer-picker-option-pm-2")).toContainText(
    "pm-2@example.internal",
  );
  await expect(dialog.getByTestId("task-transfer-picker-option-pm-2")).toContainText(G1_NAME);
  // The current owner and the deactivated user are not offered.
  await expect(dialog.getByTestId("task-transfer-picker-option-pm-1")).toHaveCount(0);
  await expect(dialog.getByTestId("task-transfer-picker-option-u-9")).toHaveCount(0);
  expect(await dialog.locator('input:not([type="search"])').count()).toBe(0);

  await dialog.getByTestId("task-transfer-picker-option-pm-2").click();
  await dialog.getByTestId("task-transfer-confirm").click();
  await expect(dialog).toBeHidden({ timeout: 15_000 });
  await expect(page.getByTestId("task-owner-t1")).toHaveText("pm-2@example.internal", {
    timeout: 15_000,
  });
  const transferRequests = state.requests.filter(
    (req) => req.method === "POST" && req.path === "/projectTask/t1/transfer",
  );
  expect(transferRequests[0]?.body).toEqual({ targetOwner: "pm-2" });
});

/* -------------------------------------------------------------------------- */
/* Requirement: owners are shown by name in the portal                        */
/* -------------------------------------------------------------------------- */

test("The project detail shows the owner by name", async ({ page }) => {
  const store = makeStore();
  store.projects.push(
    project("p-name", {
      name: "Emailed owner project",
      ownerUserId: "pm-2",
      ownerDisplayName: "pm-2@example.internal",
    }),
    project("p-group", {
      name: "Group owned project",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
    project("p-noemail", {
      name: "No-email owner project",
      ownerUserId: "pm-noemail",
      ownerDisplayName: "pm-noemail",
    }),
  );
  const state = makeState(
    store,
    makeCaller({ sub: "pm-1", roles: ["customerProjectManager"], displayName: "pm-1@example.internal" }),
  );
  await openPortal(page, state, "/projects/p-name");
  await expect(page.getByTestId("project-owner")).toContainText("pm-2@example.internal", {
    timeout: 15_000,
  });

  await navigatePortal(page, state, "/projects/p-group");
  await expect(page.getByTestId("project-owner")).toContainText(G1_NAME, { timeout: 15_000 });

  await navigatePortal(page, state, "/projects/p-noemail");
  await expect(page.getByTestId("project-owner")).toContainText("pm-noemail", { timeout: 15_000 });
  await expect(page.getByTestId("project-owner")).not.toContainText("@");
});

test("My follow-ups and overdue tasks show owners by name", async ({ page }) => {
  const store = makeStore();
  store.projects.push(
    project("p1", {
      name: "Acme owned project",
      ownerUserId: "pm-1",
      ownerDisplayName: "pm-1@example.internal",
    }),
  );
  store.tasks.push({
    id: "t1",
    customerProjectId: "p1",
    title: "Install CPE",
    owner: "pm-1",
    ownerDisplayName: "pm-1@example.internal",
    status: "open",
    dueDate: "2026-12-01T00:00:00Z",
  });
  store.overdue.push({
    id: "t1",
    title: "Install CPE",
    customerProjectId: "p1",
    customerExternalId: "c-1",
    owner: "pm-1",
    ownerDisplayName: "pm-1@example.internal",
    dueDate: "2026-12-01T00:00:00Z",
    daysPastDue: 30,
    status: "open",
  });
  const state = makeState(
    store,
    makeCaller({
      sub: "pm-1",
      roles: ["customerProjectManager"],
      displayName: "pm-1@example.internal",
    }),
  );
  await openPortal(page, state, "/follow-ups");
  await expect(page.getByTestId("followup-project-owner-p1")).toHaveText(
    "pm-1@example.internal",
    { timeout: 15_000 },
  );
  await expect(page.getByTestId("followup-task-owner-t1")).toHaveText(
    "pm-1@example.internal",
    { timeout: 15_000 },
  );

  await navigatePortal(page, state, "/overdue");
  await expect(page.getByTestId("overdue-row-t1")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("overdue-owner-t1")).toHaveText("pm-1@example.internal");
});

test("The oversight view shows each project's owner by name and a group-owned project by group name", async ({
  page,
}) => {
  const store = makeStore();
  store.projects.push(
    project("p1", {
      name: "Acme owned project",
      ownerUserId: "pm-1",
      ownerDisplayName: "pm-1@example.internal",
    }),
    project("p-group", {
      name: "Acme group project",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const state = makeState(
    store,
    makeCaller({ sub: "pgm-1", roles: ["programManager"], displayName: "pgm-1@example.internal" }),
  );
  await openPortal(page, state, "/oversight");

  await expect(page.getByTestId("oversight-row-p1")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("oversight-owner-p1")).toHaveText("pm-1@example.internal");
  // ADV-5: a group-owned project appears in the program manager's oversight
  // view by the owning group's name (not the identifier).
  await expect(page.getByTestId("oversight-row-p-group")).toBeVisible();
  await expect(page.getByTestId("oversight-owner-p-group")).toHaveText(G1_NAME);
});

/* -------------------------------------------------------------------------- */
/* Requirement: a backend change appears without a reload through live events */
/* -------------------------------------------------------------------------- */

test("A backend change appears without a reload through the configured live channel", async ({
  page,
}) => {
  const store = makeStore();
  store.projects.push(
    project("p1", {
      name: "Acme live project",
      ownerUserId: "pm-1",
      ownerDisplayName: "pm-1@example.internal",
    }),
  );
  const state = makeState(
    store,
    makeCaller({
      sub: "pm-1",
      roles: ["customerProjectManager"],
      displayName: "pm-1@example.internal",
    }),
    { liveUrl: "wss://mock-appsync.example/event/realtime" },
  );
  const live = await mockLiveSocket(page);
  await openPortal(page, state, "/projects/p1");

  await expect(page.getByTestId("live-indicator")).toHaveAttribute("data-state", "connected", {
    timeout: 20_000,
  });
  await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);
  await expect(page.getByTestId("project-owner")).toContainText("pm-1@example.internal", {
    timeout: 15_000,
  });
  await page.evaluate(() => {
    (window as unknown as { __assignmentNoReload?: string }).__assignmentNoReload = "kept";
  });

  // The backend changes the owner (the project read now returns pm-2) and an
  // assignment event arrives on the open project's channel.
  store.projects[0]!.ownerUserId = "pm-2";
  store.projects[0]!.ownerDisplayName = "pm-2@example.internal";
  await live.emit("/projects/p1", {
    id: "evt-assignment-live-1",
    type: "galaxy.project-management.CustomerProjectAssignmentChangeEvent",
    subject: "p1",
    time: "2026-12-20T08:00:00Z",
    data: {
      event: {
        customerProjectId: "p1",
        assignment: {
          previousOwnerUserId: "pm-1",
          previousOwnerGroupId: null,
          ownerUserId: "pm-2",
          ownerGroupId: null,
          mode: "assign",
          actorUserId: "admin-1",
          assignedAt: "2026-12-20T08:00:00Z",
        },
      },
    },
    correlationid: "corr-live-1",
  });

  await expect(page.getByTestId("project-owner")).toContainText("pm-2@example.internal", {
    timeout: 15_000,
  });
  const marker = await page.evaluate(
    () => (window as unknown as { __assignmentNoReload?: string }).__assignmentNoReload,
  );
  expect(marker).toBe("kept"); // the page was not reloaded
});
