/**
 * Playwright e2e — Galaxy Studio Users and groups screen
 * (add-user-groups task 8.5; specs/studio: Users and groups screen configures
 * groups, memberships and user access; Users and groups screen uses
 * searchable pickers with no typed identifiers; Users and groups screen gates
 * access by platform admin and group administration; Group admin view is
 * limited to members of administered groups).
 *
 * The suite skips cleanly unless `GALAXY_STUDIO_BASE_URL` points at a running
 * Studio (local `npm run dev` / preview or the dev deploy). Every identity-access
 * API call is intercepted at the browser boundary (`page.route`) with an
 * in-memory, per-test model of the authority probe, groups, users, roles,
 * assignments and the demo customers, so the scenarios are deterministic and
 * never mutate a deployed environment. The Cognito PKCE redirect is also
 * intercepted (the authorize redirect returns to the screen with a test code
 * and the token endpoint returns an unsigned test ID token whose claims drive
 * the shell) — no credentials are needed for the mocked run.
 *
 * Run (against a Studio whose runtime config carries Cognito):
 *
 *     GALAXY_STUDIO_BASE_URL=http://localhost:5173 \
 *       npx playwright test tests/e2e/users-and-groups.spec.ts
 *
 * Without `GALAXY_STUDIO_BASE_URL` the whole suite is skipped.
 */

import { test, expect, type Page, type Route, type Request, type Locator } from "@playwright/test";

const BASE_URL = (process.env.GALAXY_STUDIO_BASE_URL ?? "").replace(/\/+$/, "");

test.skip(
  !BASE_URL,
  "Users and groups e2e needs GALAXY_STUDIO_BASE_URL (a running Studio or a mocked Studio URL)",
);

// The editor dialogs carry the name field plus three searchable pickers; a
// tall desktop viewport keeps every option in view without clipping.
test.use({ viewport: { width: 1400, height: 2200 } });

const API_PREFIX = "/tmf-api/identityAccessManagement/v1";
const SCREEN_PATH = "/admin/users-and-groups";

interface Authority {
  id: string;
  href: string;
  "@type": string;
  platformAdmin: boolean;
  groupAdmin: boolean;
}

interface Reference {
  id: string;
}

interface MemberRef {
  id: string;
  href: string;
  "@type": string;
  user: Reference;
  addedAt: string;
}

interface UserGroup {
  id: string;
  href: string;
  "@type": string;
  name: string;
  administrators: Reference[];
  members: MemberRef[];
  coveredCustomers: Reference[];
  createdAt: string;
  updatedAt: string;
}

interface User {
  id: string;
  href: string;
  "@type": string;
  email: string;
  status: string;
}

interface Role {
  id: string;
  href: string;
  "@type": string;
  name: string;
  description?: string;
  isSystem?: boolean;
}

interface UserRole {
  id: string;
  href: string;
  "@type": string;
  user: Reference;
  role: Reference;
  assignedAt: string;
}

interface CustomerAssignment {
  id: string;
  href: string;
  "@type": string;
  user: Reference;
  customer: Reference;
  assignedAt: string;
}

interface DemoCustomer {
  id: string;
  href: string;
  "@type": string;
  customerKey: string;
  name: string;
}

interface RecordedRequest {
  method: string;
  path: string;
  search: string;
  headers: Record<string, string>;
  body?: unknown;
}

interface MockApiError {
  status: number;
  reason: string;
  correlationId: string;
  message?: string;
}

interface MockState {
  authority: Authority;
  groups: UserGroup[];
  users: User[];
  roles: Role[];
  userRoles: UserRole[];
  assignments: CustomerAssignment[];
  customers: DemoCustomer[];
  landingPath: string;
  requests: RecordedRequest[];
  probes: number;
  probeError: MockApiError | null;
  groupsReadError: MockApiError | null;
  usersReadError: MockApiError | null;
  postGroupStatuses: number[];
  patchGroupError: MockApiError | null;
  postMemberError: MockApiError | null;
  memberSeq: number;
  groupSeq: number;
  roleSeq: number;
  assignmentSeq: number;
}

const BASE = API_PREFIX;

function authority(
  platformAdmin: boolean,
  groupAdmin: boolean,
): Authority {
  return {
    id: "authority",
    href: `${BASE}/userGroupAuthority`,
    "@type": "UserGroupAuthority",
    platformAdmin,
    groupAdmin,
  };
}

function user(id: string, email: string, status = "active"): User {
  return { id, href: `${BASE}/user/${id}`, "@type": "User", email, status };
}

function role(id: string, name: string): Role {
  return { id, href: `${BASE}/role/${id}`, "@type": "Role", name, isSystem: true };
}

function customer(key: string, name: string): DemoCustomer {
  return {
    id: key,
    href: `${BASE}/demoCustomer/${key}`,
    "@type": "DemoCustomer",
    customerKey: key,
    name,
  };
}

function memberRef(id: string, userId: string): MemberRef {
  return {
    id,
    href: `${BASE}/userGroupMember/${id}`,
    "@type": "UserGroupMember",
    user: { id: userId },
    addedAt: "2026-12-02T10:00:00Z",
  };
}

function group(
  id: string,
  name: string,
  admins: string[],
  members: MemberRef[],
  coveredCustomers: string[],
): UserGroup {
  return {
    id,
    href: `${BASE}/userGroup/${id}`,
    "@type": "UserGroup",
    name,
    administrators: admins.map((admin) => ({ id: admin })),
    members,
    coveredCustomers: coveredCustomers.map((key) => ({ id: key })),
    createdAt: "2026-12-01T10:00:00Z",
    updatedAt: "2026-12-01T10:00:00Z",
  };
}

const USERS: User[] = [
  user("galaxy-pm", "galaxy-pm@example.internal"),
  user("pm-1", "pm-1@example.internal"),
  user("pm-2", "pm-2@example.internal"),
  user("pm-3", "pm-3@example.internal"),
];

const ROLES: Role[] = [
  role("role-cpm", "customerProjectManager"),
  role("role-pgm", "programManager"),
  role("role-ops", "orderOperations"),
  role("role-ro", "internalReadOnly"),
];

const CUSTOMERS: DemoCustomer[] = [
  customer("customer-a", "Customer A"),
  customer("customer-b", "Customer B"),
];

function makeState(overrides: Partial<MockState> = {}): MockState {
  const roles = overrides.roles ?? ROLES;
  const customers = overrides.customers ?? CUSTOMERS;
  return {
    authority: authority(true, false),
    groups: [
      group("g-1", "Connectivity PMs", ["pm-1"], [memberRef("m-1", "pm-2")], ["customer-b"]),
      group("g-2", "Field Services", ["pm-3"], [], ["customer-a"]),
    ],
    users: USERS,
    roles,
    userRoles: [
      {
        id: "ur-1",
        href: `${BASE}/userRole/ur-1`,
        "@type": "UserRole",
        user: { id: "pm-3" },
        role: { id: "role-cpm" },
        assignedAt: "2026-12-03T10:00:00Z",
      },
    ],
    assignments: [
      {
        id: "ca-1",
        href: `${BASE}/customerAssignment/ca-1`,
        "@type": "CustomerAssignment",
        user: { id: "pm-3" },
        customer: { id: "customer-a" },
        assignedAt: "2026-12-03T10:00:00Z",
      },
    ],
    customers,
    landingPath: SCREEN_PATH,
    requests: [],
    probes: 0,
    probeError: null,
    groupsReadError: null,
    usersReadError: null,
    postGroupStatuses: [],
    patchGroupError: null,
    postMemberError: null,
    memberSeq: 10,
    groupSeq: 0,
    roleSeq: 10,
    assignmentSeq: 10,
    ...overrides,
  };
}

function header(request: Request, name: string): string {
  const headers = request.headers();
  return headers[name.toLowerCase()] ?? headers[name] ?? "";
}

function tmfError(error: MockApiError): Record<string, unknown> {
  return {
    code: String(error.status),
    reason: error.reason,
    message: error.message ?? `${error.reason} from identity-access`,
    status: String(error.status),
  };
}

async function fulfillJson(
  route: Route,
  status: number,
  body: unknown,
  headers: Record<string, string> = {},
): Promise<void> {
  await route.fulfill({
    status,
    headers: {
      "content-type": "application/json",
      "x-correlation-id": "corr-mock",
      ...headers,
    },
    body: JSON.stringify(body),
  });
}

async function fulfillError(
  route: Route,
  error: MockApiError,
  headers: Record<string, string> = {},
): Promise<void> {
  await fulfillJson(route, error.status, tmfError(error), {
    "x-correlation-id": error.correlationId,
    ...headers,
  });
}

async function fulfillEmpty(route: Route, status: number, headers: Record<string, string> = {}): Promise<void> {
  await route.fulfill({
    status,
    headers: { "x-correlation-id": "corr-mock", ...headers },
    body: "",
  });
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

async function mockIdentityApi(page: Page, state: MockState): Promise<void> {
  await page.route(`**${API_PREFIX}/**`, async (route) => {
    const request = route.request();
    const method = request.method();
    const url = new URL(request.url());
    const index = url.pathname.indexOf(API_PREFIX);
    const path = index >= 0 ? url.pathname.slice(index + API_PREFIX.length) : url.pathname;
    const search = url.searchParams.get("search");
    const body = parseBody(request);
    state.requests.push({
      method,
      path,
      search: search ?? "",
      headers: request.headers(),
      body,
    });

    // --- Reads -------------------------------------------------------------
    if (method === "GET" && path === "/userGroupAuthority") {
      state.probes += 1;
      if (state.probeError) return fulfillError(route, state.probeError);
      return fulfillJson(route, 200, state.authority);
    }
    if (method === "GET" && path === "/userGroup") {
      if (state.groupsReadError) return fulfillError(route, state.groupsReadError);
      return fulfillJson(route, 200, state.groups, {
        "x-total-count": String(state.groups.length),
        "x-result-count": String(state.groups.length),
      });
    }
    if (method === "GET" && path === "/user") {
      if (state.usersReadError) return fulfillError(route, state.usersReadError);
      let list = state.users;
      if (search !== null) {
        const term = search.trim().toLowerCase();
        list = state.users.filter(
          (u) => u.status === "active" && u.email.toLowerCase().includes(term),
        );
      }
      return fulfillJson(route, 200, list, {
        "x-total-count": String(list.length),
        "x-result-count": String(list.length),
      });
    }
    if (method === "GET" && path === "/role") {
      return fulfillJson(route, 200, state.roles, {
        "x-total-count": String(state.roles.length),
        "x-result-count": String(state.roles.length),
      });
    }
    if (method === "GET" && path === "/userRole") {
      return fulfillJson(route, 200, state.userRoles, {
        "x-total-count": String(state.userRoles.length),
        "x-result-count": String(state.userRoles.length),
      });
    }
    if (method === "GET" && path === "/customerAssignment") {
      return fulfillJson(route, 200, state.assignments, {
        "x-total-count": String(state.assignments.length),
        "x-result-count": String(state.assignments.length),
      });
    }
    if (method === "GET" && path === "/demoCustomer") {
      return fulfillJson(route, 200, state.customers, {
        "x-total-count": String(state.customers.length),
        "x-result-count": String(state.customers.length),
      });
    }

    // --- Group commands ----------------------------------------------------
    if (method === "POST" && path === "/userGroup") {
      if (state.postGroupStatuses.length > 0) {
        const status = state.postGroupStatuses.shift()!;
        return fulfillError(route, {
          status,
          reason: status === 503 ? "PolicyServiceUnavailable" : "Conflict",
          correlationId: status === 503 ? "corr-9" : "corr-2",
        });
      }
      state.groupSeq += 1;
      const groupId = state.groupSeq === 1 ? "g-new" : `g-new-${state.groupSeq}`;
      const admins = ((body?.administrators as Reference[] | undefined) ?? []).map((ref) => ref.id);
      const members = ((body?.members as Reference[] | undefined) ?? []).map((ref) => {
        state.memberSeq += 1;
        return memberRef(`m-new-${state.memberSeq}`, ref.id);
      });
      const covered = ((body?.coveredCustomers as Reference[] | undefined) ?? []).map((ref) => ref.id);
      const created = group(
        groupId,
        String(body?.name ?? ""),
        admins,
        members,
        covered,
      );
      state.groups.push(created);
      return fulfillJson(route, 201, created, { location: created.href });
    }
    if (method === "PATCH" && path.startsWith("/userGroup/")) {
      if (state.patchGroupError) return fulfillError(route, state.patchGroupError);
      const id = path.slice("/userGroup/".length);
      const current = state.groups.find((g) => g.id === id);
      if (!current) {
        return fulfillError(route, { status: 404, reason: "NotFound", correlationId: "corr-404" });
      }
      if (typeof body?.name === "string") current.name = body.name;
      if (Array.isArray(body?.administrators)) {
        current.administrators = (body.administrators as Reference[]).map((ref) => ({ id: ref.id }));
      }
      if (Array.isArray(body?.members)) {
        current.members = (body.members as Reference[]).map((ref) => {
          state.memberSeq += 1;
          return memberRef(`m-new-${state.memberSeq}`, ref.id);
        });
      }
      if (Array.isArray(body?.coveredCustomers)) {
        current.coveredCustomers = (body.coveredCustomers as Reference[]).map((ref) => ({ id: ref.id }));
      }
      current.updatedAt = "2026-12-31T00:00:00Z";
      return fulfillJson(route, 200, current);
    }
    if (method === "DELETE" && path.startsWith("/userGroup/")) {
      const id = path.slice("/userGroup/".length);
      state.groups = state.groups.filter((g) => g.id !== id);
      return fulfillEmpty(route, 204);
    }

    // --- Member commands ---------------------------------------------------
    if (method === "POST" && path === "/userGroupMember") {
      if (state.postMemberError) return fulfillError(route, state.postMemberError);
      const groupId = String((body?.group as Reference | undefined)?.id ?? "");
      const userId = String((body?.user as Reference | undefined)?.id ?? "");
      const current = state.groups.find((g) => g.id === groupId);
      if (!current) {
        return fulfillError(route, { status: 404, reason: "NotFound", correlationId: "corr-404" });
      }
      state.memberSeq += 1;
      const memberId = `m-new-${state.memberSeq}`;
      const membership = memberRef(memberId, userId);
      current.members.push(membership);
      return fulfillJson(
        route,
        201,
        {
          id: memberId,
          href: `${BASE}/userGroupMember/${memberId}`,
          "@type": "UserGroupMember",
          group: { id: groupId },
          user: { id: userId },
          addedAt: membership.addedAt,
        },
        { location: `${BASE}/userGroupMember/${memberId}` },
      );
    }
    if (method === "DELETE" && path.startsWith("/userGroupMember/")) {
      const memberId = path.slice("/userGroupMember/".length);
      state.groups = state.groups.map((g) => ({
        ...g,
        members: g.members.filter((m) => m.id !== memberId),
      }));
      return fulfillEmpty(route, 204);
    }

    // --- User access commands (UserEditorDialog) ---------------------------
    if (method === "POST" && path === "/userRole") {
      state.roleSeq += 1;
      const created: UserRole = {
        id: `ur-new-${state.roleSeq}`,
        href: `${BASE}/userRole/ur-new-${state.roleSeq}`,
        "@type": "UserRole",
        user: { id: String((body?.user as Reference | undefined)?.id ?? "") },
        role: { id: String((body?.role as Reference | undefined)?.id ?? "") },
        assignedAt: "2026-12-31T00:00:00Z",
      };
      state.userRoles.push(created);
      return fulfillJson(route, 201, created, { location: created.href });
    }
    if (method === "DELETE" && path.startsWith("/userRole/")) {
      const id = path.slice("/userRole/".length);
      state.userRoles = state.userRoles.filter((ur) => ur.id !== id);
      return fulfillEmpty(route, 204);
    }
    if (method === "POST" && path === "/customerAssignment") {
      state.assignmentSeq += 1;
      const created: CustomerAssignment = {
        id: `ca-new-${state.assignmentSeq}`,
        href: `${BASE}/customerAssignment/ca-new-${state.assignmentSeq}`,
        "@type": "CustomerAssignment",
        user: { id: String((body?.user as Reference | undefined)?.id ?? "") },
        customer: { id: String((body?.customer as Reference | undefined)?.id ?? "") },
        assignedAt: "2026-12-31T00:00:00Z",
      };
      state.assignments.push(created);
      return fulfillJson(route, 201, created, { location: created.href });
    }
    if (method === "DELETE" && path.startsWith("/customerAssignment/")) {
      const id = path.slice("/customerAssignment/".length);
      state.assignments = state.assignments.filter((ca) => ca.id !== id);
      return fulfillEmpty(route, 204);
    }

    return fulfillError(route, { status: 404, reason: "NotFound", correlationId: "corr-404" });
  });
}

function base64UrlJson(value: unknown): string {
  return Buffer.from(JSON.stringify(value)).toString("base64url");
}

function unsignedIdToken(subject: string): string {
  const header = base64UrlJson({ alg: "none", typ: "JWT" });
  const payload = base64UrlJson({
    sub: subject,
    email: `${subject}@example.internal`,
    "cognito:groups": [],
    token_use: "id",
  });
  return `${header}.${payload}.sig`;
}

/**
 * Intercept the Cognito PKCE redirect and token exchange with a mocked session
 * so the screen can be exercised without credentials. The authorize redirect
 * preserves the deep-link query (`?group=...`) through the post-login URL
 * cleanup (the app replaces the URL with the pathname only).
 */
async function mockAuth(page: Page, state: MockState): Promise<void> {
  await page.addInitScript(() => {
    const original = window.history.replaceState.bind(window.history);
    window.history.replaceState = (
      data: unknown,
      unused: string,
      url?: string | URL | null,
    ) => {
      if (typeof url === "string" && url === window.location.pathname) {
        // The app cleans the OAuth code/state off the URL after the token
        // exchange; keep only the addressed-group deep-link parameter.
        const group = new URLSearchParams(window.location.search).get("group");
        const target = group
          ? `${window.location.pathname}?group=${encodeURIComponent(group)}`
          : window.location.pathname;
        return original(data, unused, target);
      }
      return original(data, unused, url ?? null);
    };
  });

  // Supply a test Cognito + identity-access runtime config so the mocked
  // OAuth flow works against any Studio build (including a local static
  // preview whose runtime-config.js is empty).
  await page.route("**/runtime-config.js*", async (route) => {
    await route.fulfill({
      status: 200,
      headers: { "content-type": "application/javascript" },
      body: `window.__GALAXY_CONFIG__ = ${JSON.stringify({
        VITE_COGNITO_DOMAIN: "https://mock-cognito.example",
        VITE_COGNITO_CLIENT_ID: "mock-studio-client",
        VITE_IDENTITY_ACCESS_API_BASE_URL: "/",
      })};`,
    });
  });

  await page.route("**/oauth2/authorize*", async (route) => {
    const url = new URL(route.request().url());
    const oauthState = url.searchParams.get("state") ?? "";
    const separator = state.landingPath.includes("?") ? "&" : "?";
    const target = `${BASE_URL}${state.landingPath}${separator}code=mock-code&state=${encodeURIComponent(oauthState)}`;
    await route.fulfill({ status: 302, headers: { location: target } });
  });

  await page.route("**/oauth2/token", async (route) => {
    await route.fulfill({
      status: 200,
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        access_token: "mock-access-token",
        id_token: unsignedIdToken("e2e-admin"),
        token_type: "Bearer",
        expires_in: 3600,
      }),
    });
  });
}

async function openUsersAndGroups(
  page: Page,
  state: MockState,
  path = SCREEN_PATH,
): Promise<void> {
  state.landingPath = path;
  await mockAuth(page, state);
  await mockIdentityApi(page, state);
  await page.goto(`${BASE_URL}${path}`);

  // If the app rendered the sign-in fallback instead of auto-redirecting,
  // click sign-in so the mocked authorize/token routes complete the session.
  const signIn = page.getByTestId("sign-in");
  if (await signIn.isVisible().catch(() => false)) {
    await signIn.click();
  }
  await expect(page.getByTestId("studio-shell")).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId("users-and-groups-screen")).toBeVisible({ timeout: 30_000 });
}

/**
 * Activate an element through its DOM click handler. The dialogs are tall and
 * their scroll container can place options below the viewport fold; a DOM
 * click exercises the same React handler without depending on pointer
 * position (the behaviour under test is the form flow, not the scroll bar).
 */
async function tap(locator: Locator): Promise<void> {
  await locator.waitFor({ state: "attached", timeout: 15_000 });
  await locator.evaluate((element) => (element as HTMLElement).click());
}

async function reloadScreen(page: Page, state: MockState): Promise<void> {
  const current = new URL(page.url());
  const group = current.searchParams.get("group");
  state.landingPath = group
    ? `${current.pathname}?group=${encodeURIComponent(group)}`
    : current.pathname;
  await page.reload();
  await expect(page.getByTestId("studio-shell")).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId("users-and-groups-screen")).toBeVisible({ timeout: 30_000 });
}

function requestsTo(state: MockState, path: string): RecordedRequest[] {
  return state.requests.filter((req) => req.method === "GET" && req.path === path);
}

function groupDataRequests(state: MockState): RecordedRequest[] {
  return state.requests.filter((req) => {
    if (req.method !== "GET") return false;
    return (
      req.path === "/userGroup" ||
      req.path.startsWith("/userGroup/") ||
      req.path === "/user" ||
      req.path.startsWith("/user/")
    );
  });
}

function readModeRequests(state: MockState): RecordedRequest[] {
  return state.requests.filter((req) => {
    if (req.method !== "GET") return false;
    return (
      req.path === "/role" ||
      req.path === "/userRole" ||
      req.path === "/customerAssignment" ||
      req.path === "/demoCustomer"
    );
  });
}

/* -------------------------------------------------------------------------- */
/* Requirement: screen configures groups, memberships and user access        */
/* -------------------------------------------------------------------------- */

test.describe("Users and groups screen configures groups, memberships and user access", () => {
  test("Admin creates a group from the Users and groups screen", async ({ page }) => {
    const state = makeState({ groups: [] });
    await openUsersAndGroups(page, state);

    // Empty state offers "New group".
    await expect(page.getByTestId("users-and-groups-groups-empty")).toBeVisible();
    await page.getByTestId("users-and-groups-new-group").click();
    const dialog = page.getByTestId("group-editor-dialog");
    await expect(dialog).toBeVisible();

    await dialog.getByTestId("group-editor-name").fill("Connectivity PMs");
    const admins = dialog.getByTestId("group-editor-administrators");
    await expect(admins.getByTestId("group-editor-administrators-option-pm-1")).toBeVisible();
    await tap(admins.getByTestId("group-editor-administrators-option-pm-1"));
    const customers = dialog.getByTestId("group-editor-customers");
    await expect(customers.getByTestId("group-editor-customers-option-customer-b")).toBeVisible();
    await tap(customers.getByTestId("group-editor-customers-option-customer-b"));
    await tap(dialog.getByTestId("group-editor-save"));

    await expect(dialog).toHaveCount(0);
    const row = page.locator('[data-testid="user-group-row-g-new"]');
    await expect(row).toBeVisible();
    await expect(page.getByTestId("user-group-name-g-new")).toHaveText("Connectivity PMs");
    await expect(page.getByTestId("user-group-administrators-g-new")).toContainText(
      "pm-1@example.internal",
    );
    await expect(page.getByTestId("user-group-members-g-new")).toHaveText("—");
    await expect(page.getByTestId("user-group-covered-customers-g-new")).toContainText("Customer B");

    // The create command carried an Idempotency-Key and the merge-patch-free JSON body.
    const post = state.requests.find((req) => req.method === "POST" && req.path === "/userGroup");
    expect(post).toBeDefined();
    expect(headerFromRecord(post!, "idempotency-key")).not.toBe("");
    expect(post!.body).toEqual({
      name: "Connectivity PMs",
      administrators: [{ id: "pm-1" }],
      members: [],
      coveredCustomers: [{ id: "customer-b" }],
    });

    // Re-opening the screen (reload -> re-probe -> fresh uncached reads) shows
    // the saved group.
    await reloadScreen(page, state);
    await expect(page.locator('[data-testid="user-group-row-g-new"]')).toBeVisible();
    await expect(page.getByTestId("user-group-name-g-new")).toHaveText("Connectivity PMs");
    await expect(page.getByTestId("user-group-covered-customers-g-new")).toContainText("Customer B");
  });

  test("Admin sets a user's roles and direct customers", async ({ page }) => {
    const state = makeState({ userRoles: [], assignments: [] });
    await openUsersAndGroups(page, state);

    await expect(page.getByTestId("user-row-pm-3")).toBeVisible();
    await expect(page.getByTestId("user-roles-pm-3")).toHaveText("—");
    await expect(page.getByTestId("user-direct-customers-pm-3")).toHaveText("—");

    await page.getByTestId("user-edit-pm-3").click();
    const dialog = page.getByTestId("user-editor-dialog");
    await expect(dialog).toBeVisible();
    const roles = dialog.getByTestId("user-editor-roles");
    await expect(roles.getByTestId("user-editor-roles-option-role-cpm")).toBeVisible();
    await tap(roles.getByTestId("user-editor-roles-option-role-cpm"));
    const customers = dialog.getByTestId("user-editor-customers");
    await expect(customers.getByTestId("user-editor-customers-option-customer-a")).toBeVisible();
    await tap(customers.getByTestId("user-editor-customers-option-customer-a"));
    await tap(dialog.getByTestId("user-editor-save"));

    await expect(dialog).toHaveCount(0);
    await expect(page.getByTestId("user-roles-pm-3")).toContainText("customerProjectManager");
    await expect(page.getByTestId("user-direct-customers-pm-3")).toContainText("Customer A");

    // Re-opening the screen shows the same roles and direct customer.
    await reloadScreen(page, state);
    await expect(page.getByTestId("user-roles-pm-3")).toContainText("customerProjectManager");
    await expect(page.getByTestId("user-direct-customers-pm-3")).toContainText("Customer A");
  });

  test("Admin sees a user's group memberships", async ({ page }) => {
    const state = makeState();
    await openUsersAndGroups(page, state);
    await expect(page.getByTestId("user-row-pm-2")).toBeVisible();
    await expect(page.getByTestId("user-group-memberships-pm-2")).toContainText("Connectivity PMs");
    await expect(page.getByTestId("user-group-memberships-pm-1")).toHaveText("—");
  });

  test("Admin deletes a group", async ({ page }) => {
    const state = makeState();
    await openUsersAndGroups(page, state);

    await expect(page.locator('[data-testid="user-group-row-g-1"]')).toBeVisible();
    await page.getByTestId("user-group-delete-g-1").click();
    const confirmDialog = page.getByTestId("user-group-delete-dialog-g-1");
    await expect(confirmDialog).toBeVisible();
    await tap(page.getByTestId("user-group-delete-confirm-g-1"));

    await expect(page.locator('[data-testid="user-group-row-g-1"]')).toHaveCount(0);
    await expect(page.locator('[data-testid="user-group-row-g-2"]')).toBeVisible();
    const del = state.requests.find(
      (req) => req.method === "DELETE" && req.path === "/userGroup/g-1",
    );
    expect(del).toBeDefined();
    expect(headerFromRecord(del!, "idempotency-key")).not.toBe("");

    await reloadScreen(page, state);
    await expect(page.locator('[data-testid="user-group-row-g-1"]')).toHaveCount(0);
    await expect(page.locator('[data-testid="user-group-row-g-2"]')).toBeVisible();
  });

  test("A refused save shows the reason and leaves the change unapplied", async ({ page }) => {
    const state = makeState({
      patchGroupError: { status: 409, reason: "Conflict", correlationId: "corr-2" },
    });
    await openUsersAndGroups(page, state);

    await page.getByTestId("user-group-edit-g-1").click();
    const dialog = page.getByTestId("group-editor-dialog");
    await expect(dialog).toBeVisible();
    await dialog.getByTestId("group-editor-name").fill("Field Services");
    await tap(dialog.getByTestId("group-editor-save"));

    const alert = dialog.getByTestId("users-and-groups-save-error");
    await expect(alert).toBeVisible();
    await expect(alert.getByTestId("users-and-groups-save-error-reason")).toHaveText("Conflict");
    await expect(alert.getByTestId("users-and-groups-save-error-correlation-id")).toHaveText(
      "corr-2",
    );

    // The change is unapplied and the list reloads showing the original name.
    await expect(page.getByTestId("user-group-name-g-1")).toHaveText("Connectivity PMs");
    await expect(
      page.locator('[data-testid="user-group-name-g-1"]', { hasText: "Field Services" }),
    ).toHaveCount(0);
    // No duplicate Field Services group exists.
    await expect(page.locator('[data-testid="user-group-row-g-2"]')).toHaveCount(1);
  });

  test("A failed save shows an error state with its correlation id and a retry", async ({ page }) => {
    const state = makeState({ groups: [], postGroupStatuses: [503] });
    await openUsersAndGroups(page, state);

    await page.getByTestId("users-and-groups-new-group").click();
    const dialog = page.getByTestId("group-editor-dialog");
    await expect(dialog).toBeVisible();
    await dialog.getByTestId("group-editor-name").fill("Connectivity PMs");
    await tap(dialog.getByTestId("group-editor-administrators-option-pm-1"));
    await tap(dialog.getByTestId("group-editor-customers-option-customer-b"));
    await tap(dialog.getByTestId("group-editor-save"));

    const errorState = dialog.getByTestId("error-state");
    await expect(errorState).toBeVisible();
    await expect(errorState.getByTestId("error-correlation-id")).toHaveText("corr-9");

    // The entered name, administrator and covered customer remain in the form.
    await expect(dialog.getByTestId("group-editor-name")).toHaveValue("Connectivity PMs");
    await expect(dialog.getByTestId("group-editor-administrators-selected-pm-1")).toBeVisible();
    await expect(dialog.getByTestId("group-editor-customers-selected-customer-b")).toBeVisible();

    const postsBeforeRetry = state.requests.filter(
      (req) => req.method === "POST" && req.path === "/userGroup",
    );
    expect(postsBeforeRetry).toHaveLength(1);

    await tap(errorState.getByTestId("error-retry"));
    await expect(dialog).toHaveCount(0);
    await expect(page.locator('[data-testid="user-group-row-g-new"]')).toBeVisible();
    await expect(page.getByTestId("user-group-name-g-new")).toHaveText("Connectivity PMs");

    const postsAfterRetry = state.requests.filter(
      (req) => req.method === "POST" && req.path === "/userGroup",
    );
    expect(postsAfterRetry).toHaveLength(2);
    expect(headerFromRecord(postsAfterRetry[1], "idempotency-key")).toBe(
      headerFromRecord(postsAfterRetry[0], "idempotency-key"),
    );
    expect(postsAfterRetry[1].body).toEqual(postsAfterRetry[0].body);
  });
});

/* -------------------------------------------------------------------------- */
/* Requirement: searchable pickers with no typed identifiers                 */
/* -------------------------------------------------------------------------- */

test.describe("Users and groups screen uses searchable pickers with no typed identifiers", () => {
  test("Covered-customers picker filters as the person types", async ({ page }) => {
    const state = makeState({
      groups: [group("g-1", "Connectivity PMs", ["pm-1"], [], [])],
    });
    await openUsersAndGroups(page, state);
    await page.getByTestId("user-group-edit-g-1").click();
    const dialog = page.getByTestId("group-editor-dialog");
    await expect(dialog).toBeVisible();

    const picker = dialog.getByTestId("group-editor-customers");
    const search = picker.getByTestId("group-editor-customers-search");
    await expect(picker.getByTestId("group-editor-customers-option-customer-b")).toBeVisible();
    await search.fill("B");
    await expect(picker.getByTestId("group-editor-customers-option-customer-b")).toBeVisible();
    await expect(picker.getByTestId("group-editor-customers-option-customer-a")).toHaveCount(0);

    // Selecting Customer B adds it to the group's covered customers (chip).
    await tap(picker.getByTestId("group-editor-customers-option-customer-b"));
    await expect(picker.getByTestId("group-editor-customers-selected-customer-b")).toBeVisible();

    // No field on the screen accepts a customer identifier typed by hand: the
    // picker's input is search-only and the only free-text field is the group
    // name.
    const typedInputs = dialog.locator(
      'input:not([data-testid$="-search"]):not([data-testid="group-editor-name"])',
    );
    await expect(typedInputs).toHaveCount(0);
    await expect(search).toHaveAttribute("type", "search");
  });

  test("Member picker filters users by email", async ({ page }) => {
    const state = makeState({
      authority: authority(false, true),
      groups: [group("g-1", "Connectivity PMs", ["pm-1"], [], ["customer-b"])],
    });
    await openUsersAndGroups(page, state);

    await page.getByTestId("user-group-manage-members-g-1").click();
    const dialog = page.getByTestId("group-members-dialog");
    await expect(dialog).toBeVisible();
    const picker = dialog.getByTestId("group-members-picker");
    await picker.getByTestId("group-members-picker-search").fill("pm-2@");
    await expect(picker.getByTestId("group-members-picker-option-pm-2")).toBeVisible();
    await expect(picker.getByTestId("group-members-picker-option-pm-1")).toHaveCount(0);
    await expect(picker.getByTestId("group-members-picker-option-pm-3")).toHaveCount(0);

    await tap(picker.getByTestId("group-members-picker-option-pm-2"));
    await tap(dialog.getByTestId("group-members-save"));
    await expect(dialog.getByTestId("group-members-list")).toContainText("pm-2@example.internal");
  });

  test("Role picker lists roles by name", async ({ page }) => {
    const state = makeState({ userRoles: [], assignments: [] });
    await openUsersAndGroups(page, state);
    await page.getByTestId("user-edit-pm-3").click();
    const dialog = page.getByTestId("user-editor-dialog");
    await expect(dialog).toBeVisible();
    const roles = dialog.getByTestId("user-editor-roles");
    await expect(roles.getByTestId("user-editor-roles-option-role-cpm")).toContainText(
      "customerProjectManager",
    );
    await expect(roles.getByTestId("user-editor-roles-option-role-pgm")).toBeVisible();
    await expect(roles.getByTestId("user-editor-roles-option-role-ro")).toBeVisible();
    await expect(roles.getByTestId("user-editor-roles-option-role-ops")).toBeVisible();

    await tap(roles.getByTestId("user-editor-roles-option-role-cpm"));
    await expect(roles.getByTestId("user-editor-roles-selected-role-cpm")).toContainText(
      "customerProjectManager",
    );
    await tap(dialog.getByTestId("user-editor-save"));
    await expect(page.getByTestId("user-roles-pm-3")).toContainText("customerProjectManager");
    // The role was selected by name from the picker; no role id was typed.
    const searched = dialog.locator('input:not([data-testid$="-search"])');
    await expect(searched).toHaveCount(0);
  });

  test("A picker with no match offers nothing to select", async ({ page }) => {
    const state = makeState();
    await openUsersAndGroups(page, state);
    await page.getByTestId("user-group-edit-g-1").click();
    const dialog = page.getByTestId("group-editor-dialog");
    const picker = dialog.getByTestId("group-editor-customers");
    await picker.getByTestId("group-editor-customers-search").fill("Zzz");
    await expect(picker.getByTestId("group-editor-customers-empty")).toBeVisible();
    await expect(picker.locator('[data-testid^="group-editor-customers-option-"]')).toHaveCount(0);
  });

  test("No text field on the screen accepts a typed identifier", async ({ page }) => {
    // Admin view.
    const adminState = makeState();
    await openUsersAndGroups(page, adminState);
    await expect(page.getByTestId("users-and-groups-screen")).toBeVisible();
    await expect(page.locator('[data-testid="users-and-groups-screen"] input')).toHaveCount(0);
    await page.getByTestId("user-group-edit-g-1").click();
    const adminDialog = page.getByTestId("group-editor-dialog");
    await expect(adminDialog).toBeVisible();
    await expect(adminDialog.locator('input')).toHaveCount(4); // name + 3 search pickers
    await expect(adminDialog.getByTestId("group-editor-name")).not.toHaveAttribute("type", "search");
    await expect(adminDialog.locator('input[type="search"]')).toHaveCount(3);
    await expect(adminDialog.locator('input[id$="-search"]')).toHaveCount(3);
    await tap(adminDialog.getByTestId("group-editor-cancel"));

    // Group-admin view has no Users section and no role/direct-customer
    // fields or controls; the only text input available is the member picker's
    // search-only input.
    const groupState = makeState({
      authority: authority(false, true),
      groups: [group("g-1", "Connectivity PMs", ["pm-1"], [], ["customer-b"])],
    });
    const page2 = await page.context().newPage();
    await openUsersAndGroups(page2, groupState);
    await expect(page2.locator('[data-testid="users-and-groups-screen"] input')).toHaveCount(0);
    await page2.getByTestId("user-group-manage-members-g-1").click();
    const groupDialog = page2.getByTestId("group-members-dialog");
    await expect(groupDialog).toBeVisible();
    await expect(groupDialog.locator('input')).toHaveCount(1);
    await expect(groupDialog.locator('input')).toHaveAttribute("type", "search");
    await expect(groupDialog.locator('input')).toHaveAttribute("role", "combobox");
    await page2.close();
  });
});

/* -------------------------------------------------------------------------- */
/* Requirement: access gate by platform admin and group administration       */
/* -------------------------------------------------------------------------- */

test.describe("Users and groups screen gates access by platform admin and group administration", () => {
  test("User without admin role and no group administration is refused", async ({ page }) => {
    const state = makeState({ authority: authority(false, false) });
    await openUsersAndGroups(page, state);

    const refused = page.getByTestId("users-and-groups-access-refused");
    await expect(refused).toBeVisible();
    const message = (await refused.getByTestId("access-refused-message").textContent()) ?? "";
    expect(message).toMatch(/platform admin/i);
    expect(message).toMatch(/group administrator/i);
    await expect(page.getByTestId("users-and-groups-groups")).toHaveCount(0);
    await expect(page.getByTestId("users-and-groups-users")).toHaveCount(0);
    await expect(page.getByTestId("user-group-row-g-1")).toHaveCount(0);
    await expect(page.getByTestId("user-row-pm-1")).toHaveCount(0);

    // The probe is the only request: zero /userGroup or /user data reads (note
    // /userGroupAuthority is the probe, not a group/user data read).
    expect(state.probes).toBe(1);
    expect(groupDataRequests(state)).toHaveLength(0);
    expect(readModeRequests(state)).toHaveLength(0);
  });

  test("Group admin access follows an appointment or removal on the next load", async ({
    page,
  }) => {
    const state = makeState({
      authority: authority(false, false),
      groups: [group("g-1", "Connectivity PMs", ["pm-1"], [memberRef("m-1", "pm-2")], ["customer-b"])],
    });
    await openUsersAndGroups(page, state);
    await expect(page.getByTestId("users-and-groups-access-refused")).toBeVisible();

    // Appointment: reload -> the uncached probe sees group-admin authority and
    // the administered group renders.
    state.authority = authority(false, true);
    await reloadScreen(page, state);
    await expect(page.getByTestId("user-group-row-g-1")).toBeVisible();
    await expect(page.getByTestId("user-group-name-g-1")).toHaveText("Connectivity PMs");
    expect(state.probes).toBeGreaterThanOrEqual(2);

    // Removal: reload -> probe both false -> access refused, no data.
    state.authority = authority(false, false);
    await reloadScreen(page, state);
    await expect(page.getByTestId("users-and-groups-access-refused")).toBeVisible();
    await expect(page.getByTestId("user-group-row-g-1")).toHaveCount(0);
    await expect(page.getByTestId("users-and-groups-groups")).toHaveCount(0);
  });

  test("Platform 403 renders as access refused with reason and correlation id", async ({
    page,
  }) => {
    const state = makeState({
      groupsReadError: { status: 403, reason: "Forbidden", correlationId: "corr-3" },
    });
    await openUsersAndGroups(page, state);

    const refused = page.getByTestId("users-and-groups-access-refused");
    await expect(refused).toBeVisible();
    await expect(refused.getByTestId("access-refused-reason")).toHaveText("Forbidden");
    await expect(refused.getByTestId("access-refused-correlation-id")).toHaveText("corr-3");
    await expect(page.getByTestId("users-and-groups-groups")).toHaveCount(0);
    await expect(page.getByTestId("user-group-row-g-1")).toHaveCount(0);
    await expect(page.getByTestId("users-and-groups-users")).toHaveCount(0);
    // The screen refreshed the probe after the later 403.
    expect(state.probes).toBeGreaterThanOrEqual(2);
  });

  test("Admin sees every group and user", async ({ page }) => {
    const state = makeState();
    await openUsersAndGroups(page, state);
    await expect(page.locator('[data-testid="user-group-row-g-1"]')).toBeVisible();
    await expect(page.locator('[data-testid="user-group-row-g-2"]')).toBeVisible();
    await expect(page.getByTestId("user-group-name-g-1")).toHaveText("Connectivity PMs");
    await expect(page.getByTestId("user-group-name-g-2")).toHaveText("Field Services");
    for (const id of ["galaxy-pm", "pm-1", "pm-2", "pm-3"]) {
      await expect(page.locator(`[data-testid="user-row-${id}"]`)).toBeVisible();
    }
  });

  test("A user who is both platform admin and group admin gets the admin view", async ({
    page,
  }) => {
    const state = makeState({ authority: authority(true, true) });
    await openUsersAndGroups(page, state);
    await expect(page.getByTestId("users-and-groups-users")).toBeVisible();
    await expect(page.getByTestId("users-and-groups-new-group")).toBeVisible();
    await expect(page.getByTestId("user-group-edit-g-1")).toBeVisible();
    await expect(page.getByTestId("user-edit-pm-3")).toBeVisible();
    await expect(page.locator('[data-testid="user-row-pm-1"]')).toBeVisible();
  });
});

/* -------------------------------------------------------------------------- */
/* Requirement: group admin view is limited to administered groups           */
/* -------------------------------------------------------------------------- */

function groupAdminState(overrides: Partial<MockState> = {}): MockState {
  return makeState({
    authority: authority(false, true),
    groups: [
      group("g-1", "Connectivity PMs", ["pm-1"], [memberRef("m-1", "pm-2")], ["customer-b"]),
    ],
    ...overrides,
  });
}

test.describe("Group admin view is limited to members of administered groups", () => {
  test("Group admin sees only administered groups", async ({ page }) => {
    const state = groupAdminState();
    await openUsersAndGroups(page, state);

    await expect(page.locator('[data-testid="user-group-row-g-1"]')).toBeVisible();
    await expect(page.getByTestId("user-group-name-g-1")).toHaveText("Connectivity PMs");
    await expect(page.getByTestId("user-group-administrators-g-1")).toContainText("pm-1");
    await expect(page.getByTestId("user-group-members-g-1")).toContainText("pm-2");
    await expect(page.getByTestId("user-group-covered-customers-g-1")).toContainText("customer-b");
    await expect(page.locator('[data-testid="user-group-row-g-2"]')).toHaveCount(0);
    // Only the /userGroup read is issued (no Users/roles/assignments/customers).
    expect(readModeRequests(state)).toHaveLength(0);
    expect(requestsTo(state, "/user")).toHaveLength(0);
  });

  test("Group admin opens the address of a group they do not administer", async ({ page }) => {
    const state = groupAdminState();
    await openUsersAndGroups(page, state, `${SCREEN_PATH}?group=g-2`);

    await expect(page.getByTestId("users-and-groups-access-refused")).toBeVisible();
    await expect(page.getByTestId("user-group-row-g-1")).toHaveCount(0);
    await expect(page.getByTestId("user-group-row-g-2")).toHaveCount(0);
    await expect(page.getByTestId("users-and-groups-groups")).toHaveCount(0);
    await expect(page.getByText("Connectivity PMs")).toHaveCount(0);
    expect(readModeRequests(state)).toHaveLength(0);
  });

  test("Group admin adds a member from the screen", async ({ page }) => {
    const state = groupAdminState({
      groups: [group("g-1", "Connectivity PMs", ["pm-1"], [], ["customer-b"])],
    });
    await openUsersAndGroups(page, state);

    await page.getByTestId("user-group-manage-members-g-1").click();
    const dialog = page.getByTestId("group-members-dialog");
    await expect(dialog).toBeVisible();
    await expect(dialog.getByTestId("group-members-empty")).toBeVisible();
    const picker = dialog.getByTestId("group-members-picker");
    await picker.getByTestId("group-members-picker-search").fill("pm-2@");
    await tap(picker.getByTestId("group-members-picker-option-pm-2"));
    await tap(dialog.getByTestId("group-members-save"));
    await expect(dialog.getByTestId("group-members-list")).toContainText("pm-2@example.internal");
    await expect(page.getByTestId("user-group-members-g-1")).toContainText("pm-2");
  });

  test("Group admin removes a member from the screen", async ({ page }) => {
    const state = groupAdminState();
    await openUsersAndGroups(page, state);

    await page.getByTestId("user-group-manage-members-g-1").click();
    const dialog = page.getByTestId("group-members-dialog");
    await expect(dialog).toBeVisible();
    await expect(dialog.getByTestId("group-members-row-m-1")).toBeVisible();
    await tap(dialog.getByTestId("group-members-remove-m-1"));
    await expect(dialog.getByTestId("group-members-row-m-1")).toHaveCount(0);
    await expect(dialog.getByTestId("group-members-empty")).toBeVisible();
    await expect(page.getByTestId("user-group-members-g-1")).toHaveText("—");
  });

  test("Group admin has no user roles or direct customers and no controls for them", async ({
    page,
  }) => {
    // pm-3 holds customerProjectManager and is directly assigned Customer A in
    // the mocked directory; the group-admin view must not show either.
    const state = groupAdminState();
    await openUsersAndGroups(page, state);

    await expect(page.getByTestId("users-and-groups-users")).toHaveCount(0);
    await expect(page.getByText("customerProjectManager")).toHaveCount(0);
    await expect(page.getByText("Customer A")).toHaveCount(0);
    await expect(page.getByTestId("user-edit-pm-3")).toHaveCount(0);
    await expect(page.getByTestId("user-edit-pm-1")).toHaveCount(0);
    // No role/direct-customer or customer-registry requests were issued.
    expect(readModeRequests(state)).toHaveLength(0);
  });

  test("Group admin controls for group admins, customers and name are absent or read-only", async ({
    page,
  }) => {
    const state = groupAdminState();
    await openUsersAndGroups(page, state);

    // Administrators and covered customers are read-only text.
    await expect(page.getByTestId("user-group-administrators-g-1")).toContainText("pm-1");
    await expect(page.getByTestId("user-group-covered-customers-g-1")).toContainText("customer-b");
    // No rename/admins/customers/create/delete control is offered.
    await expect(page.getByTestId("user-group-edit-g-1")).toHaveCount(0);
    await expect(page.getByTestId("user-group-delete-g-1")).toHaveCount(0);
    await expect(page.getByTestId("users-and-groups-new-group")).toHaveCount(0);
    await expect(page.getByTestId("user-group-manage-members-g-1")).toBeVisible();
    // No control that opens the admin group editor.
    await expect(page.getByTestId("group-editor-dialog")).toHaveCount(0);
  });

  test("A stale group admin change is refused and left unapplied", async ({ page }) => {
    const state = groupAdminState({
      groups: [group("g-1", "Connectivity PMs", ["pm-1"], [], ["customer-b"])],
      postMemberError: { status: 403, reason: "Forbidden", correlationId: "corr-5" },
    });
    await openUsersAndGroups(page, state);

    await page.getByTestId("user-group-manage-members-g-1").click();
    const dialog = page.getByTestId("group-members-dialog");
    await expect(dialog).toBeVisible();
    const picker = dialog.getByTestId("group-members-picker");
    await picker.getByTestId("group-members-picker-search").fill("pm-3@");
    await tap(picker.getByTestId("group-members-picker-option-pm-3"));
    await tap(dialog.getByTestId("group-members-save"));

    const refused = page.getByTestId("users-and-groups-access-refused");
    await expect(refused).toBeVisible();
    await expect(refused.getByTestId("access-refused-reason")).toHaveText("Forbidden");
    await expect(refused.getByTestId("access-refused-correlation-id")).toHaveText("corr-5");
    await expect(page.getByTestId("group-members-dialog")).toHaveCount(0);
    await expect(page.getByTestId("user-group-row-g-1")).toHaveCount(0);
    await expect(page.getByText("pm-3@example.internal")).toHaveCount(0);
    expect(
      state.requests.filter((req) => req.method === "DELETE" && req.path.startsWith("/userGroupMember/")),
    ).toHaveLength(0);
    expect(state.probes).toBeGreaterThanOrEqual(2);
  });
});

function headerFromRecord(record: RecordedRequest, name: string): string {
  const lower = name.toLowerCase();
  for (const [key, value] of Object.entries(record.headers)) {
    if (key.toLowerCase() === lower) return String(value);
  }
  return "";
}
