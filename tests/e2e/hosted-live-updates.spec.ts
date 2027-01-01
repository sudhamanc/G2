/**
 * Playwright e2e — hosted live channel and hosted Studio event-hub forwarding
 * (assign-projects-through-user-groups, task 11.1).
 *
 * Covers, scenario by scenario:
 *
 * specs/project-portal/spec.md › The hosted Project Portal connects to its
 * live channel:
 *  - "The hosted portal shows the live indicator instead of the not-configured
 *    banner" — the runtime-config live address, the live indicator connected
 *    and no stale banner, the project channel subscribed;
 *  - "A backend change appears without a reload in the hosted portal" — a
 *    milestone state-change event on the open status view updates the view
 *    without a reload;
 *  - "The claimant's open My follow-ups view shows the claimed project live" —
 *    a second browser claims the project and the open follow-ups view shows it
 *    without a reload;
 *  - "An open project view of a viewer covering the customer shows the new
 *    owner live" — the group admin assigns in a second browser and the open
 *    project view shows the new owner without a reload;
 *  - "A third-party viewer's open queue refreshes at the delivered fallback" —
 *    the queue row of a project the viewer does not cover is not delivered
 *    live and is removed only by the ≤ 30 s fallback poll;
 *  - "The published configuration and loaded code carry no publishing key" —
 *    the runtime config and every loaded script carry the live address as a
 *    public identifier and no publishing key or secret;
 *  - "A deployment with no channel address keeps the banner and slow refresh" —
 *    the not-configured banner, the offline poll indicator, no socket opened
 *    and the status queries re-reading at the fallback interval.
 *
 * specs/studio/spec.md › The hosted Studio serves the event hub interface on
 * its own address:
 *  - "A dead-letter request from the hosted Studio is answered by the event
 *    hub" — the browser's `/tmf-api/event/v4/deadLetter` request goes to the
 *    Studio's own origin with the sign-in token, its status/body are returned
 *    unchanged and the browser makes no request to another origin;
 *  - "The event hub address in the Studio's configuration is its own origin" —
 *    `VITE_EVENT_HUB_API_BASE_URL` is `/` and the configuration carries no
 *    secret;
 *  - "The Studio address does not open the event hub without a sign-in" — a
 *    request to `/tmf-api/event/v4/deadLetter` without a token is refused with
 *    the event hub's own 401 error response and the signed-out UI issues no
 *    event-hub request;
 *  - "The event hub is not reachable from the Studio by another origin" — the
 *    hosted CSP connect-src names only the Studio's origin and the sign-in
 *    origin; a fetch to another event-hub origin is blocked by the browser's
 *    permitted connections;
 *  - "A redrive command submitted through the Studio address reaches the event
 *    hub" — the POST carries the sign-in token and an `Idempotency-Key` to the
 *    Studio's origin, the event hub's result is returned unchanged and a
 *    repeat with the same key returns the original result.
 *
 * GATING (the delivered convention):
 *  - The Portal suite runs when `GALAXY_PORTAL_BASE_URL` points at a Project
 *    Portal (a built `vite preview --host 127.0.0.1` or the hosted deployment);
 *    the Studio suite runs when `GALAXY_STUDIO_BASE_URL` points at Galaxy
 *    Studio. Without the matching base URL the tests skip cleanly.
 *  - No credentials are needed for the mocked runs: `/runtime-config.js`, the
 *    Cognito PKCE redirect/token exchange and the component APIs are
 *    intercepted in the browser (the `project-assignment.spec.ts` pattern).
 *  - Each document is served with the hosting stack's exact response-header
 *    CSP for that app (`infra/lib/web-hosting-stack.ts`; the connect-src sets
 *    are pinned in `infra/test/web-hosting-stack.test.ts`), so the browser
 *    enforces the same permitted connections as CloudFront: the Portal's
 *    `connect-src` names its origin, the sign-in origin, the documents origin
 *    and (only when configured) exactly the live channel host; the Studio's
 *    names only its origin and the sign-in origin. The actual CloudFront
 *    behaviors (the Studio `/tmf-api/event/*` forwarding with caching disabled
 *    and `Authorization` forwarded, the Portal banner absent on a deployment
 *    with the live address) are pinned by `infra/test/web-hosting-stack.test.ts`
 *    and exercised live against the dev deployment at deploy stage 13.2 (after
 *    this change's release); no live call runs here.
 *
 * Run:
 *
 *     GALAXY_PORTAL_BASE_URL=http://127.0.0.1:4173 \
 *     GALAXY_STUDIO_BASE_URL=http://127.0.0.1:4174 \
 *       npx playwright test tests/e2e/hosted-live-updates.spec.ts
 */

import { expect, test, type Page, type Route } from "@playwright/test";

/* -------------------------------------------------------------------------- */
/* Configuration, origins and gating                                          */
/* -------------------------------------------------------------------------- */

const PORTAL_BASE = (process.env.GALAXY_PORTAL_BASE_URL ?? "").replace(/\/+$/, "");
const STUDIO_BASE = (process.env.GALAXY_STUDIO_BASE_URL ?? "").replace(/\/+$/, "");

const PM_API = "/tmf-api/projectManagement/v5";
const EVENT_API = "/tmf-api/event/v4";

/** The mocked sign-in (Cognito hosted UI) origin the apps' PKCE flow targets. */
const MOCK_COGNITO = "https://mock-cognito.example";
/** The documents host the hosted Portal's CSP names (unused by the mocked runs). */
const MOCK_DOCUMENTS = "https://mock-documents.example";
/** The AppSync Events realtime address shape `wss://<host>/event/realtime`. */
const MOCK_LIVE_URL = "wss://mock-appsync.example/event/realtime";
const MOCK_LIVE_ORIGIN = "wss://mock-appsync.example";
const PORTAL_CLIENT_ID = "mock-portal-client";
const STUDIO_CLIENT_ID = "mock-studio-client";
const MOCK_ACCESS_TOKEN = "mock-access-token";

const G1 = "5f5b1f42-0000-4000-8000-000000000101";
const G2 = "5f5b1f42-0000-4000-8000-000000000102";
const G1_NAME = "Connectivity PMs";
const G2_NAME = "Field Services";

function originOf(url: string): string {
  try {
    return new URL(url).origin;
  } catch {
    return "";
  }
}

const PORTAL_ORIGIN = originOf(PORTAL_BASE);
const STUDIO_ORIGIN = originOf(STUDIO_BASE);
const MOCK_COGNITO_ORIGIN = originOf(MOCK_COGNITO);

function requirePortal(): void {
  test.skip(
    !PORTAL_BASE,
    "hosted Portal live-channel e2e needs GALAXY_PORTAL_BASE_URL (a running Project Portal or a built preview)",
  );
}

function requireStudio(): void {
  test.skip(
    !STUDIO_BASE,
    "hosted Studio event-hub e2e needs GALAXY_STUDIO_BASE_URL (a running Galaxy Studio or a built preview)",
  );
}

function assertOnlyOrigins(
  allowedOrigins: string[],
  observedUrls: string[],
  ignoredPrefixes: string[] = [],
): void {
  const unexpected = observedUrls
    .filter((url) => !ignoredPrefixes.some((prefix) => url.startsWith(prefix)))
    .filter((url) => !allowedOrigins.includes(originOf(url)));
  expect(
    unexpected,
    `requests to origins outside the permitted set: ${unexpected.join(", ")}`,
  ).toEqual([]);
}

/* -------------------------------------------------------------------------- */
/* Hosted CSP (the exact response-header policy the hosting stack emits)     */
/* -------------------------------------------------------------------------- */

/**
 * The Portal's CSP as `WebHostingStack` builds it: connect-src names the
 * Portal's origin, the sign-in origin, the documents host and — only when a
 * live channel address is configured — exactly that `wss://<host>`.
 */
function cspForPortal(live: boolean): string {
  const connect = ["'self'", MOCK_COGNITO, MOCK_DOCUMENTS];
  if (live) connect.push(MOCK_LIVE_ORIGIN);
  return [
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    `connect-src ${connect.join(" ")}`,
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ].join("; ");
}

/**
 * The Studio's CSP as `WebHostingStack` builds it: connect-src names only the
 * Studio's own origin and the sign-in origin (the event hub is on its own
 * origin; no event-hub origin or live channel host is permitted).
 */
function cspForStudio(): string {
  return [
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    `connect-src 'self' ${MOCK_COGNITO}`,
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ].join("; ");
}

function connectSrcOf(csp: string): string[] {
  const directive = csp.split("; ").find((part) => part.startsWith("connect-src "));
  expect(directive, "CSP carries a connect-src directive").toBeDefined();
  return directive!.slice("connect-src ".length).split(" ");
}

/** Serve every document response under the hosted CSP header, as CloudFront does. */
async function withHostedCsp(
  page: Page,
  baseUrl: string,
  csp: string,
  network?: string[],
): Promise<void> {
  await page.route(`${baseUrl}/**`, async (route: Route) => {
    const request = route.request();
    if (request.resourceType() === "document") {
      network?.push(request.url());
      const response = await route.fetch();
      await route.fulfill({
        response,
        headers: { ...response.headers(), "content-security-policy": csp },
      });
      return;
    }
    await route.fallback();
  });
}

/* -------------------------------------------------------------------------- */
/* Shared mock helpers                                                         */
/* -------------------------------------------------------------------------- */

function base64UrlJson(value: unknown): string {
  return Buffer.from(JSON.stringify(value)).toString("base64url");
}

function unsignedIdToken(claims: Record<string, unknown>): string {
  const header = base64UrlJson({ alg: "none", typ: "JWT" });
  const payload = base64UrlJson({ ...claims, token_use: "id" });
  return `${header}.${payload}.sig`;
}

function parseBody(request: { postData(): string | null }): Record<string, unknown> | undefined {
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

interface MockError {
  status: number;
  reason: string;
  message: string;
  correlationId?: string;
}

async function fulfillError(route: Route, error: MockError): Promise<void> {
  await route.fulfill({
    status: error.status,
    contentType: "application/json",
    headers: { "x-correlation-id": error.correlationId ?? "corr-mock" },
    body: JSON.stringify({
      code: String(error.status),
      reason: error.reason,
      message: error.message,
      status: String(error.status),
    }),
  });
}

async function mockRuntimeConfig(page: Page, config: Record<string, string>): Promise<void> {
  await page.route("**/runtime-config.js*", async (route) => {
    await route.fulfill({
      status: 200,
      headers: { "content-type": "application/javascript" },
      body: `window.__GALAXY_CONFIG__ = ${JSON.stringify(config)};`,
    });
  });
}

/**
 * Mock the Cognito PKCE flow (the delivered `project-assignment.spec.ts`
 * pattern): authorize redirects straight back to the app with a mock code and
 * the token endpoint returns an unsigned ID token for the caller. No
 * credentials are needed.
 */
async function mockOAuth(
  page: Page,
  baseUrl: string,
  landingPath: { current: string },
  claims: Record<string, unknown>,
  network: string[],
): Promise<void> {
  await page.route("**/oauth2/authorize*", async (route) => {
    const request = route.request();
    network.push(request.url());
    const url = new URL(request.url());
    const oauthState = url.searchParams.get("state") ?? "";
    const target = `${baseUrl}${landingPath.current}?code=mock-code&state=${encodeURIComponent(oauthState)}`;
    // Redirect from a small page rather than a 302 fulfilment: a browser
    // follow-up to an intercepted 302 is not re-routed, so the final app
    // document would skip the hosted CSP header injected by withHostedCsp.
    await route.fulfill({
      status: 200,
      contentType: "text/html",
      body: `<!doctype html><script>window.location.replace(${JSON.stringify(target)});</script>`,
    });
  });
  await page.route("**/oauth2/token", async (route) => {
    network.push(route.request().url());
    await route.fulfill({
      status: 200,
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        access_token: MOCK_ACCESS_TOKEN,
        id_token: unsignedIdToken(claims),
        token_type: "Bearer",
        expires_in: 3600,
      }),
    });
  });
}

/* -------------------------------------------------------------------------- */
/* Project Portal — in-memory model and mocked API                             */
/* -------------------------------------------------------------------------- */

interface GroupRef {
  id: string;
  name: string;
}

interface Person {
  id: string;
  displayName: string;
  groupIds: string[];
  covers: string[];
  active: boolean;
  projectManager: boolean;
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

interface ProjectSite {
  id: string;
  customerProjectId: string;
  siteCode?: string;
  siteName: string;
  rolledUpStatus: string;
  services: {
    orderItemId: string;
    orderId: string;
    name?: string;
    fulfillmentStatus: string;
  }[];
  lastUpdated: string;
}

interface Milestone {
  id: string;
  customerProjectId?: string;
  orderId?: string;
  name?: string;
  dueDate?: string | null;
  state?: string;
  jeopardy?: boolean;
  jeopardyReason?: string;
  achievedDate?: string | null;
}

interface PortalCaller {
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

interface PortalStore {
  groups: GroupRef[];
  people: Person[];
  projects: Project[];
  sites: ProjectSite[];
  milestones: Milestone[];
}

interface RecordedRequest {
  method: string;
  url: string;
  path: string;
  query: Record<string, string>;
  headers: Record<string, string>;
  body?: unknown;
}

interface PortalState {
  store: PortalStore;
  caller: PortalCaller;
  landingPath: string;
  liveUrl?: string;
  requests: RecordedRequest[];
  network: string[];
  websockets: string[];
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
    covers,
    active: options.active ?? true,
    projectManager: options.projectManager ?? true,
  };
}

function makeStore(): PortalStore {
  return {
    groups: [
      { id: G1, name: G1_NAME },
      { id: G2, name: G2_NAME },
    ],
    people: [
      person("pm-1", "pm-1@example.internal", [], ["c-1"]),
      person("pm-2", "pm-2@example.internal", [G1], ["c-1", "c-2"]),
      person("pm-3", "pm-3@example.internal", [G1], ["c-2"]),
      person("pm-4", "pm-4@example.internal", [G2], ["c-1"]),
      person("pm-noemail", "pm-noemail", [], ["c-1"]),
    ],
    projects: [],
    sites: [],
    milestones: [],
  };
}

function makeProject(id: string, overrides: Partial<Project> = {}): Project {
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

function makePortalState(
  store: PortalStore,
  caller: PortalCaller,
  extras: { liveUrl?: string } = {},
): PortalState {
  return {
    store,
    caller,
    landingPath: "/",
    liveUrl: extras.liveUrl,
    requests: [],
    network: [],
    websockets: [],
  };
}

/** The hosted Project Portal runtime config (public identifiers only). */
function portalConfig(state: PortalState): Record<string, string> {
  const config: Record<string, string> = {
    VITE_COGNITO_DOMAIN: MOCK_COGNITO,
    VITE_COGNITO_CLIENT_ID: PORTAL_CLIENT_ID,
    VITE_PRODUCT_ORDERING_API_BASE_URL: "/",
  };
  if (state.liveUrl) config.VITE_APPSYNC_EVENTS_URL = state.liveUrl;
  return config;
}

function portalClaims(caller: PortalCaller): Record<string, unknown> {
  return {
    sub: caller.sub,
    email: caller.email,
    "cognito:groups": caller.roles,
  };
}

function customerProjectResource(p: Project): Record<string, unknown> {
  return {
    id: p.id,
    href: `${PM_API}/customerProject/${p.id}`,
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
    href: `${PM_API}/customerProject/${p.id}`,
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
    href: `${PM_API}/customerProject/${p.id}`,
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

function siteResource(site: ProjectSite): Record<string, unknown> {
  return {
    id: site.id,
    href: `${PM_API}/projectSite/${site.id}`,
    "@type": "ProjectSite",
    customerProjectId: site.customerProjectId,
    ...(site.siteCode ? { siteCode: site.siteCode } : {}),
    siteName: site.siteName,
    rolledUpStatus: site.rolledUpStatus,
    services: site.services,
    lastUpdated: site.lastUpdated,
  };
}

function milestoneResource(milestone: Milestone): Record<string, unknown> {
  return {
    id: milestone.id,
    href: `${PM_API}/milestone/${milestone.id}`,
    "@type": "Milestone",
    ...(milestone.customerProjectId ? { customerProjectId: milestone.customerProjectId } : {}),
    ...(milestone.orderId ? { orderId: milestone.orderId } : {}),
    ...(milestone.name ? { name: milestone.name } : {}),
    ...(milestone.dueDate ? { dueDate: milestone.dueDate } : {}),
    ...(milestone.state ? { state: milestone.state } : {}),
    ...(milestone.jeopardy !== undefined ? { jeopardy: milestone.jeopardy } : {}),
    ...(milestone.jeopardyReason ? { jeopardyReason: milestone.jeopardyReason } : {}),
    ...(milestone.achievedDate ? { achievedDate: milestone.achievedDate } : {}),
  };
}

function groupNameOf(store: PortalStore, groupId: string): string | undefined {
  return store.groups.find((group) => group.id === groupId)?.name;
}

function labelOfPerson(store: PortalStore, personId: string, fallback: string): string {
  return store.people.find((p) => p.id === personId)?.displayName ?? fallback;
}

/** Seed a project with a site and a milestone (the status view's projections). */
function seedStatusProject(store: PortalStore): void {
  store.projects.push(
    makeProject("p1", {
      id: "p1",
      name: "Acme enterprise rollout",
      ownerUserId: "pm-1",
      ownerDisplayName: "pm-1@example.internal",
    }),
  );
  store.sites.push({
    id: "site-a",
    customerProjectId: "p1",
    siteCode: "SITE-A",
    siteName: "Site A",
    rolledUpStatus: "inProgress",
    services: [
      {
        orderItemId: "oi-1",
        orderId: "po-1",
        name: "OTT Security",
        fulfillmentStatus: "inProgress",
      },
    ],
    lastUpdated: "2026-12-19T10:00:00Z",
  });
  store.milestones.push({
    id: "ms-1",
    customerProjectId: "p1",
    orderId: "po-1",
    name: "Order po-1",
    dueDate: "2027-02-20T00:00:00Z",
    state: "pending",
    jeopardy: false,
  });
}

/**
 * Mock the Project Portal's project-management API from the in-memory model:
 * queues, eligible targets, project reads, status sites/milestones, follow-ups
 * and the claim/assign commands. Every request is recorded for assertions.
 */
async function mockProjectApi(page: Page, state: PortalState): Promise<void> {
  await page.route(`**${PM_API}/**`, async (route) => {
    const request = route.request();
    const method = request.method();
    const url = new URL(request.url());
    const index = url.pathname.indexOf(PM_API);
    const path = index >= 0 ? url.pathname.slice(index + PM_API.length) : url.pathname;
    const query = Object.fromEntries(url.searchParams.entries());
    const body = parseBody(request);
    const { store, caller } = state;
    const isAdmin = caller.roles.includes("admin");
    const isPgm = caller.roles.includes("programManager");

    state.network.push(request.url());
    state.requests.push({
      method,
      url: request.url(),
      path,
      query,
      headers: request.headers(),
      body,
    });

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
        groupQueueEntry(p, groupNameOf(store, p.ownerGroupId ?? "") ?? (p.ownerGroupId ?? "")),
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
          .map((group) => ({ id: group.id, kind: "group" as const, displayName: group.name }))
          .filter(
            (entry) => search.length === 0 || entry.displayName.toLowerCase().includes(search),
          );
        await fulfillJson(route, 200, entries, countHeaders(entries.length));
        return;
      }

      const scopeProject =
        projectId !== null ? store.projects.find((p) => p.id === projectId) : undefined;
      if (!scopeProject) {
        await fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: `customer project '${projectId ?? ""}' does not exist`,
          correlationId: "corr-targets-404",
        });
        return;
      }
      const allowed =
        isAdmin ||
        isPgm ||
        (scopeProject.ownerGroupId !== null && caller.administeredOf.includes(scopeProject.ownerGroupId)) ||
        scopeProject.ownerUserId === caller.sub ||
        (scopeProject.ownerGroupId === null &&
          scopeProject.ownerUserId === null &&
          caller.roles.includes("customerProjectManager"));
      if (!allowed) {
        await fulfillError(route, {
          status: 403,
          reason: "Forbidden",
          message: `Caller may not assign or transfer project '${scopeProject.id}'`,
          correlationId: "corr-targets-403",
        });
        return;
      }

      let candidates = store.people.filter(
        (p) => p.active && p.projectManager && p.covers.includes(scopeProject.customerExternalId),
      );
      if (scopeProject.ownerGroupId !== null && !isAdmin) {
        const owningGroup = scopeProject.ownerGroupId;
        candidates = candidates.filter((p) => p.groupIds.includes(owningGroup));
      }
      const entries = candidates
        .map((p) => {
          const groups = p.groupIds
            .map((id) => ({ id, name: groupNameOf(store, id) }))
            .filter((group): group is GroupRef => typeof group.name === "string");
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
            (entry.userGroups ?? []).some((group) => group.name.toLowerCase().includes(search)),
        );
      await fulfillJson(route, 200, entries, countHeaders(entries.length));
      return;
    }

    // --- Project and status reads -----------------------------------------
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
      const project = store.projects.find((item) => item.id === rest);
      if (!project) {
        await fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: `customer project '${rest}' does not exist`,
          correlationId: "corr-project-404",
        });
        return;
      }
      await fulfillJson(route, 200, customerProjectResource(project));
      return;
    }
    if (method === "GET" && path === "/projectSite") {
      const projectId = query.customerProjectId;
      const rows = store.sites
        .filter((site) => projectId === undefined || site.customerProjectId === projectId)
        .map(siteResource);
      await fulfillJson(route, 200, rows, countHeaders(rows.length));
      return;
    }
    if (method === "GET" && path === "/milestone") {
      const projectId = query.customerProjectId;
      const rows = store.milestones
        .filter((milestone) => projectId === undefined || milestone.customerProjectId === projectId)
        .map(milestoneResource);
      await fulfillJson(route, 200, rows, countHeaders(rows.length));
      return;
    }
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
      await fulfillJson(route, 200, { projects, tasks: [] });
      return;
    }
    if (
      method === "GET" &&
      [
        "/projectTask",
        "/projectChecklist",
        "/projectChecklistItem",
        "/overdueTask",
        "/projectSite",
        "/milestone",
      ].includes(path)
    ) {
      await fulfillJson(route, 200, [], countHeaders(0));
      return;
    }

    // --- Assignment commands ----------------------------------------------
    if (method === "POST" && path.startsWith("/customerProject/")) {
      const rest = path.slice("/customerProject/".length);
      const parts = rest.split("/");
      const projectId = parts[0] ?? "";
      const action = parts[1] ?? "";
      const project = store.projects.find((item) => item.id === projectId);
      if (!project) {
        await fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: `customer project '${projectId}' does not exist`,
          correlationId: "corr-project-404",
        });
        return;
      }
      if (action === "claim") {
        if (project.ownerGroupId !== null && !(isAdmin || caller.memberOf.includes(project.ownerGroupId))) {
          await fulfillError(route, {
            status: 403,
            reason: "Forbidden",
            message: "Caller is not a member of the user group that owns project",
            correlationId: "corr-claim-403",
          });
          return;
        }
        project.ownerUserId = caller.sub;
        project.ownerGroupId = null;
        project.ownerGroupName = null;
        project.ownerDisplayName = caller.displayName;
        await fulfillJson(route, 200, customerProjectResource(project));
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
          project.ownerGroupId = targetGroupId;
          project.ownerGroupName = groupName;
          project.ownerDisplayName = groupName;
          project.ownerUserId = null;
        } else if (targetOwner !== null) {
          project.ownerUserId = targetOwner;
          project.ownerGroupId = null;
          project.ownerGroupName = null;
          project.ownerDisplayName =
            targetOwner === caller.sub
              ? caller.displayName
              : labelOfPerson(store, targetOwner, targetOwner);
        }
        await fulfillJson(route, 200, customerProjectResource(project));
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

/** Mock the AppSync Events WebSocket (the delivered transport's frame protocol). */
async function mockLiveSocket(page: Page): Promise<{
  channels: Set<string>;
  connectionUrls: string[];
  emit: (channel: string, envelope: unknown) => Promise<void>;
}> {
  const subscriptions = new Map<string, { ws: import("@playwright/test").WebSocketRoute; id: string }>();
  const channels = new Set<string>();
  const connectionUrls: string[] = [];
  await page.routeWebSocket(/\/event\/realtime/, (ws) => {
    connectionUrls.push(ws.url());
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
          channels.add(frame.channel);
        }
        ws.send(JSON.stringify({ type: "subscribe_success", id: frame.id }));
        return;
      }
      if (frame.type === "unsubscribe" && typeof frame.id === "string") {
        ws.send(JSON.stringify({ type: "unsubscribe_success", id: frame.id }));
      }
    });
  });

  async function emit(channel: string, envelope: unknown): Promise<void> {
    await expect.poll(() => subscriptions.has(channel), { timeout: 15_000 }).toBe(true);
    const subscription = subscriptions.get(channel)!;
    subscription.ws.send(
      JSON.stringify({
        type: "data",
        id: subscription.id,
        event: [JSON.stringify(envelope)],
      }),
    );
  }

  return { channels, connectionUrls, emit };
}

/** Register the hosted document CSP, the runtime config and the mocked session/API. */
async function preparePortal(page: Page, state: PortalState): Promise<void> {
  page.on("request", (request) => state.network.push(request.url()));
  page.on("websocket", (ws) => state.websockets.push(ws.url()));
  await withHostedCsp(page, PORTAL_BASE, cspForPortal(Boolean(state.liveUrl)), state.network);
  await mockRuntimeConfig(page, portalConfig(state));
  const landingPath = { get current() { return state.landingPath; } };
  await mockOAuth(page, PORTAL_BASE, landingPath, portalClaims(state.caller), state.network);
  await mockProjectApi(page, state);
}

/** Navigate an already-prepared page to `path`, signing in through the mocked flow. */
async function navigatePortal(page: Page, state: PortalState, path: string): Promise<void> {
  state.landingPath = path;
  await page.goto(`${PORTAL_BASE}${path}`);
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

/** Open the Portal at `path` with the mocked session and API. */
async function openPortal(page: Page, state: PortalState, path: string): Promise<void> {
  await preparePortal(page, state);
  await navigatePortal(page, state, path);
}

const PROJECT_CHANNEL = (projectId: string): string => `/projects/${projectId}`;
const USER_CHANNEL = (userId: string): string => `/users/${userId}/followups`;

/* -------------------------------------------------------------------------- */
/* Requirement: The hosted Project Portal connects to its live channel        */
/* -------------------------------------------------------------------------- */

test("The hosted portal shows the live indicator instead of the not-configured banner", async ({ page }) => {
  requirePortal();
  const store = makeStore();
  seedStatusProject(store);
  const state = makePortalState(
    store,
    makeCaller({
      sub: "pm-1",
      roles: ["customerProjectManager"],
      displayName: "pm-1@example.internal",
    }),
    { liveUrl: MOCK_LIVE_URL },
  );
  const live = await mockLiveSocket(page);
  await openPortal(page, state, "/projects/p1/status");

  // The live indicator is shown and the not-configured banner is absent.
  await expect(page.getByTestId("live-indicator")).toHaveAttribute("data-state", "connected", {
    timeout: 20_000,
  });
  await expect(page.getByTestId("live-indicator")).toHaveText("Live");
  await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);
  await expect(page.getByTestId("project-status-view")).toBeVisible({ timeout: 15_000 });

  // The live channel address is the public identifier from the runtime config,
  // and the view opened a live connection to that exact address.
  const config = await page.evaluate(
    () => (window as unknown as { __GALAXY_CONFIG__?: Record<string, string> }).__GALAXY_CONFIG__ ?? {},
  );
  expect(config.VITE_APPSYNC_EVENTS_URL).toBe(MOCK_LIVE_URL);
  expect(new URL(MOCK_LIVE_URL).protocol).toBe("wss:");
  expect(new URL(MOCK_LIVE_URL).pathname).toBe("/event/realtime");
  expect(live.connectionUrls.length).toBeGreaterThan(0);
  expect(live.connectionUrls.every((url) => url === MOCK_LIVE_URL)).toBe(true);

  // The session and the open project view subscribed their channels.
  await expect.poll(() => live.channels.has(USER_CHANNEL("pm-1")), { timeout: 15_000 }).toBe(true);
  await expect.poll(() => live.channels.has(PROJECT_CHANNEL("p1")), { timeout: 15_000 }).toBe(true);

  assertOnlyOrigins([PORTAL_ORIGIN, MOCK_COGNITO_ORIGIN, MOCK_LIVE_ORIGIN], state.network);
});

test("A backend change appears without a reload in the hosted portal", async ({ page }) => {
  requirePortal();
  const store = makeStore();
  seedStatusProject(store);
  const state = makePortalState(
    store,
    makeCaller({
      sub: "pm-1",
      roles: ["customerProjectManager"],
      displayName: "pm-1@example.internal",
    }),
    { liveUrl: MOCK_LIVE_URL },
  );
  const live = await mockLiveSocket(page);
  await openPortal(page, state, "/projects/p1/status");

  await expect(page.getByTestId("live-indicator")).toHaveAttribute("data-state", "connected", {
    timeout: 20_000,
  });
  await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);
  await expect(page.getByTestId("project-milestone-name-ms-1")).toHaveText("Order po-1", {
    timeout: 15_000,
  });
  await expect.poll(() => live.channels.has(PROJECT_CHANNEL("p1")), { timeout: 15_000 }).toBe(true);
  await page.evaluate(() => {
    (window as unknown as { __liveNoReload?: string }).__liveNoReload = "kept";
  });

  // The backend changes the milestone projection and reports the state change
  // on the open project's channel.
  store.milestones[0]!.name = "Order po-1 — renegotiated";
  await live.emit(PROJECT_CHANNEL("p1"), {
    id: "evt-milestone-live-1",
    type: "galaxy.project-management.MilestoneStateChangeEvent",
    subject: "ms-1",
    time: "2026-12-20T08:00:00Z",
    data: {
      event: {
        milestone: {
          id: "ms-1",
          customerProjectId: "p1",
          orderId: "po-1",
          name: "Order po-1 — renegotiated",
          dueDate: "2027-02-20T00:00:00Z",
          state: "pending",
          jeopardy: false,
        },
      },
    },
    correlationid: "corr-live-milestone-1",
  });

  await expect(page.getByTestId("project-milestone-name-ms-1")).toHaveText(
    "Order po-1 — renegotiated",
    { timeout: 15_000 },
  );
  const marker = await page.evaluate(
    () => (window as unknown as { __liveNoReload?: string }).__liveNoReload,
  );
  expect(marker).toBe("kept");
  await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);
  // The projection re-read happened after the event (the invalidation refetch).
  const milestoneReads = state.requests.filter(
    (req) => req.method === "GET" && req.path === "/milestone",
  );
  expect(milestoneReads.length).toBeGreaterThanOrEqual(2);

  assertOnlyOrigins([PORTAL_ORIGIN, MOCK_COGNITO_ORIGIN, MOCK_LIVE_ORIGIN], state.network);
});

test("The claimant's open My follow-ups view shows the claimed project live", async ({ page }) => {
  requirePortal();
  const store = makeStore();
  store.projects.push(
    makeProject("proj-1", {
      id: "proj-1",
      name: "Acme unassigned rollout",
      customerExternalId: "c-1",
    }),
  );
  const caller = makeCaller({
    sub: "pm-2",
    roles: ["customerProjectManager"],
    displayName: "pm-2@example.internal",
    memberOf: [G1],
  });
  const stateA = makePortalState(store, caller, { liveUrl: MOCK_LIVE_URL });
  const live = await mockLiveSocket(page);
  await openPortal(page, stateA, "/follow-ups");

  await expect(page.getByTestId("live-indicator")).toHaveAttribute("data-state", "connected", {
    timeout: 20_000,
  });
  await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);
  await expect(page.getByTestId("followup-project-row-proj-1")).toHaveCount(0);
  await expect.poll(() => live.channels.has(USER_CHANNEL("pm-2")), { timeout: 15_000 }).toBe(true);
  await page.evaluate(() => {
    (window as unknown as { __liveNoReload?: string }).__liveNoReload = "kept";
  });

  // pm-2 claims proj-1 in a second browser.
  const stateB = makePortalState(store, caller);
  const second = await page.context().newPage();
  await openPortal(second, stateB, "/queue");
  await expect(second.getByTestId("queue-row-proj-1")).toBeVisible({ timeout: 15_000 });
  await second.getByTestId("queue-claim-proj-1").click();
  await second.getByTestId("queue-claim-confirm-proj-1").click();
  await expect(second.getByTestId("queue-row-proj-1")).toBeHidden({ timeout: 15_000 });
  await second.close();
  expect(store.projects.find((p) => p.id === "proj-1")?.ownerUserId).toBe("pm-2");

  // The assignment event arrives on pm-2's follow-ups channel.
  await live.emit(USER_CHANNEL("pm-2"), {
    id: "evt-claim-live-1",
    type: "galaxy.project-management.CustomerProjectAssignmentChangeEvent",
    subject: "proj-1",
    time: "2026-12-20T08:00:00Z",
    data: {
      event: {
        customerProjectId: "proj-1",
        assignment: {
          previousOwnerUserId: null,
          previousOwnerGroupId: null,
          ownerUserId: "pm-2",
          ownerGroupId: null,
          mode: "claim",
          actorUserId: "pm-2",
          assignedAt: "2026-12-20T08:00:00Z",
        },
      },
    },
    correlationid: "corr-live-claim-1",
  });

  await expect(page.getByTestId("followup-project-row-proj-1")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("followup-project-owner-proj-1")).toHaveText(
    "pm-2@example.internal",
  );
  const marker = await page.evaluate(
    () => (window as unknown as { __liveNoReload?: string }).__liveNoReload,
  );
  expect(marker).toBe("kept");
  await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);

  assertOnlyOrigins([PORTAL_ORIGIN, MOCK_COGNITO_ORIGIN, MOCK_LIVE_ORIGIN], stateA.network);
});

test("An open project view of a viewer covering the customer shows the new owner live", async ({ page }) => {
  requirePortal();
  const store = makeStore();
  store.projects.push(
    makeProject("p1", {
      id: "p1",
      name: "Acme enterprise rollout",
      ownerGroupId: G1,
      ownerGroupName: G1_NAME,
      ownerDisplayName: G1_NAME,
    }),
  );
  const pm1 = makeCaller({
    sub: "pm-1",
    roles: ["customerProjectManager"],
    displayName: "pm-1@example.internal",
  });
  const stateA = makePortalState(store, pm1, { liveUrl: MOCK_LIVE_URL });
  const live = await mockLiveSocket(page);
  await openPortal(page, stateA, "/projects/p1");

  await expect(page.getByTestId("live-indicator")).toHaveAttribute("data-state", "connected", {
    timeout: 20_000,
  });
  await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);
  await expect(page.getByTestId("project-owner")).toContainText(G1_NAME, { timeout: 15_000 });
  await expect.poll(() => live.channels.has(PROJECT_CHANNEL("p1")), { timeout: 15_000 }).toBe(true);
  await page.evaluate(() => {
    (window as unknown as { __liveNoReload?: string }).__liveNoReload = "kept";
  });

  // The group's admin assigns proj-1 to pm-2 in another browser.
  const adminCaller = makeCaller({
    sub: "group-admin-1",
    roles: ["customerProjectManager"],
    displayName: "group-admin-1@example.internal",
    administeredOf: [G1],
  });
  const stateB = makePortalState(store, adminCaller);
  const second = await page.context().newPage();
  await openPortal(second, stateB, "/group-queue");
  await expect(second.getByTestId("group-queue-row-p1")).toBeVisible({ timeout: 15_000 });
  await second.getByTestId("group-queue-assign-p1").click();
  const dialog = second.getByTestId("group-queue-assign-dialog");
  await expect(dialog).toBeVisible({ timeout: 15_000 });
  await expect(dialog.getByTestId("group-queue-assign-picker-option-pm-2")).toContainText(
    "pm-2@example.internal",
  );
  await dialog.getByTestId("group-queue-assign-picker-option-pm-2").click();
  await dialog.getByTestId("group-queue-assign-confirm").click();
  await expect(dialog).toBeHidden({ timeout: 15_000 });
  await second.close();
  const assignRequest = stateB.requests.find(
    (req) => req.method === "POST" && req.path === "/customerProject/p1/assign",
  );
  expect(assignRequest?.body).toEqual({ targetOwner: "pm-2" });
  expect(store.projects[0]?.ownerUserId).toBe("pm-2");
  expect(store.projects[0]?.ownerDisplayName).toBe("pm-2@example.internal");

  // The assignment event arrives on pm-1's open project channel.
  await live.emit(PROJECT_CHANNEL("p1"), {
    id: "evt-assign-live-1",
    type: "galaxy.project-management.CustomerProjectAssignmentChangeEvent",
    subject: "p1",
    time: "2026-12-20T08:00:00Z",
    data: {
      event: {
        customerProjectId: "p1",
        assignment: {
          previousOwnerUserId: null,
          previousOwnerGroupId: G1,
          ownerUserId: "pm-2",
          ownerGroupId: null,
          mode: "assign",
          actorUserId: "group-admin-1",
          assignedAt: "2026-12-20T08:00:00Z",
        },
      },
    },
    correlationid: "corr-live-assign-1",
  });

  await expect(page.getByTestId("project-owner")).toContainText("pm-2@example.internal", {
    timeout: 15_000,
  });
  const marker = await page.evaluate(
    () => (window as unknown as { __liveNoReload?: string }).__liveNoReload,
  );
  expect(marker).toBe("kept");
  await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);

  assertOnlyOrigins([PORTAL_ORIGIN, MOCK_COGNITO_ORIGIN, MOCK_LIVE_ORIGIN], stateA.network);
});

test(
  "A third-party viewer's open queue refreshes at the delivered fallback",
  async ({ page }) => {
    requirePortal();
    test.setTimeout(75_000);
    const store = makeStore();
    store.projects.push(
      makeProject("proj-c1", {
        id: "proj-c1",
        name: "Covered customer project",
        customerExternalId: "c-1",
      }),
      makeProject("proj-c2", {
        id: "proj-c2",
        name: "Other customer project",
        customerExternalId: "c-2",
      }),
    );
    const pm1 = makeCaller({
      sub: "pm-1",
      roles: ["customerProjectManager"],
      displayName: "pm-1@example.internal",
    });
    const stateA = makePortalState(store, pm1, { liveUrl: MOCK_LIVE_URL });
    const live = await mockLiveSocket(page);
    await openPortal(page, stateA, "/queue");

    await expect(page.getByTestId("live-indicator")).toHaveAttribute("data-state", "connected", {
      timeout: 20_000,
    });
    await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);
    await expect(page.getByTestId("queue-row-proj-c1")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("queue-row-proj-c2")).toBeVisible();
    await expect(page.getByTestId("queue-poll-interval")).toHaveText("Fallback poll: 30s");
    await expect.poll(() => live.channels.has(USER_CHANNEL("pm-1")), { timeout: 15_000 }).toBe(true);
    // The unassigned queue has no per-project live channel: a project the
    // viewer is not viewing (c-2) carries no subscription that could deliver it.
    expect(
      Array.from(live.channels).filter((channel) => channel.startsWith("/projects/")),
    ).toEqual([]);

    // pm-2, who covers c-2, claims proj-c2 in another browser.
    const pm2 = makeCaller({
      sub: "pm-2",
      roles: ["customerProjectManager"],
      displayName: "pm-2@example.internal",
      memberOf: [G1],
    });
    const stateB = makePortalState(store, pm2);
    const second = await page.context().newPage();
    await openPortal(second, stateB, "/queue");
    await expect(second.getByTestId("queue-row-proj-c2")).toBeVisible({ timeout: 15_000 });
    await second.getByTestId("queue-claim-proj-c2").click();
    await second.getByTestId("queue-claim-confirm-proj-c2").click();
    await expect(second.getByTestId("queue-row-proj-c2")).toBeHidden({ timeout: 15_000 });
    await second.close();
    expect(store.projects.find((p) => p.id === "proj-c2")?.ownerUserId).toBe("pm-2");

    // No live event is delivered to pm-1's open queue: the row stays until the
    // ≤ 30 s fallback poll re-reads the queue and removes it.
    await expect(page.getByTestId("queue-row-proj-c2")).toBeVisible();
    const before = stateA.requests.filter(
      (req) => req.method === "GET" && req.path === "/unassignedQueue",
    ).length;
    await expect(page.getByTestId("queue-row-proj-c2")).toHaveCount(0, { timeout: 45_000 });
    const after = stateA.requests.filter(
      (req) => req.method === "GET" && req.path === "/unassignedQueue",
    ).length;
    expect(after).toBeGreaterThan(before);
    await expect(page.getByTestId("queue-row-proj-c1")).toBeVisible();
    await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);

    assertOnlyOrigins([PORTAL_ORIGIN, MOCK_COGNITO_ORIGIN, MOCK_LIVE_ORIGIN], stateA.network);
  },
);

test("The published configuration and loaded code carry no publishing key", async ({ page }) => {
  requirePortal();
  const store = makeStore();
  seedStatusProject(store);
  const state = makePortalState(
    store,
    makeCaller({
      sub: "pm-1",
      roles: ["customerProjectManager"],
      displayName: "pm-1@example.internal",
    }),
    { liveUrl: MOCK_LIVE_URL },
  );
  const live = await mockLiveSocket(page);
  await openPortal(page, state, "/projects/p1/status");
  await expect(page.getByTestId("live-indicator")).toHaveAttribute("data-state", "connected", {
    timeout: 20_000,
  });

  // The published configuration carries the live address as a public identifier.
  const config = await page.evaluate(
    () => (window as unknown as { __GALAXY_CONFIG__?: Record<string, string> }).__GALAXY_CONFIG__ ?? {},
  );
  expect(Object.keys(config).sort()).toEqual(
    [
      "VITE_APPSYNC_EVENTS_URL",
      "VITE_COGNITO_CLIENT_ID",
      "VITE_COGNITO_DOMAIN",
      "VITE_PRODUCT_ORDERING_API_BASE_URL",
    ].sort(),
  );
  expect(config.VITE_APPSYNC_EVENTS_URL).toBe(MOCK_LIVE_URL);
  for (const [key, value] of Object.entries(config)) {
    expect(key, `configuration key ${key}`).not.toMatch(/api[_-]?key|secret/i);
    expect(value, `configuration value ${key}`).not.toMatch(/da2-[a-z0-9]{8,}/i);
    expect(value, `configuration value ${key}`).not.toMatch(/secret|api[_-]?key/i);
  }

  // The runtime-config script body and the loaded scripts carry no publishing
  // key or secret for the live channel (the browser presents only its JWT).
  const scriptContents = await page.evaluate(async () => {
    const urls = Array.from(document.scripts)
      .map((script) => script.src)
      .filter((src) => src.length > 0);
    const out: { url: string; text: string }[] = [];
    for (const url of urls) {
      const response = await fetch(url);
      out.push({ url, text: await response.text() });
    }
    return out;
  });
  expect(scriptContents.length).toBeGreaterThan(0);
  for (const script of scriptContents) {
    expect(script.text, `script ${script.url}`).not.toMatch(/da2-[a-z0-9]{8,}/i);
    expect(script.text, `script ${script.url}`).not.toMatch(/VITE_APPSYNC[A-Z_]*KEY/i);
    expect(script.text, `script ${script.url}`).not.toMatch(/api[_-]?key\s*[:=]/i);
  }

  // The live socket connects to the public identifier only: no publishing key
  // and no key/token query parameter.
  expect(live.connectionUrls.length).toBeGreaterThan(0);
  for (const url of live.connectionUrls) {
    expect(url).toBe(MOCK_LIVE_URL);
    expect(url).not.toMatch(/[?&](key|api[_-]?key|token)=/i);
  }

  assertOnlyOrigins([PORTAL_ORIGIN, MOCK_COGNITO_ORIGIN, MOCK_LIVE_ORIGIN], state.network);
});

test(
  "A deployment with no channel address keeps the banner and slow refresh",
  async ({ page }) => {
    requirePortal();
    test.setTimeout(75_000);
    const store = makeStore();
    seedStatusProject(store);
    const state = makePortalState(
      store,
      makeCaller({
        sub: "pm-1",
        roles: ["customerProjectManager"],
        displayName: "pm-1@example.internal",
      }),
    );
    // Any WebSocket attempt is recorded (and must stay empty).
    const socketAttempts: string[] = [];
    await page.routeWebSocket(/\/event\/realtime/, (ws) => {
      socketAttempts.push(ws.url());
      ws.close();
    });
    await openPortal(page, state, "/projects/p1/status");

    // The not-configured banner renders from first load and the indicator shows
    // the offline fallback poll copy.
    const banner = page.getByTestId("live-stale-banner");
    await expect(banner).toBeVisible({ timeout: 15_000 });
    await expect(banner).toHaveAttribute("data-reason", "not-configured");
    await expect(banner).toHaveText(
      "Live updates are not configured — data refreshes at most every 30 seconds.",
    );
    await expect(page.getByTestId("live-indicator")).toHaveAttribute("data-state", "disconnected");
    await expect(page.getByTestId("live-indicator")).toHaveText("Offline — polling every 30 s");
    await expect(page.getByTestId("project-status-view")).toBeVisible({ timeout: 15_000 });

    const config = await page.evaluate(
      () => (window as unknown as { __GALAXY_CONFIG__?: Record<string, string> }).__GALAXY_CONFIG__ ?? {},
    );
    expect(config.VITE_APPSYNC_EVENTS_URL).toBeUndefined();
    expect(socketAttempts).toEqual([]);
    expect(state.websockets).toEqual([]);

    // The status projections re-read at the ≤ 30 s fallback interval (the poll
    // re-reads sites/milestones with no event channel configured).
    const pollReads = (): number =>
      state.requests.filter(
        (req) =>
          req.method === "GET" && (req.path === "/projectSite" || req.path === "/milestone"),
      ).length;
    const initialReads = pollReads();
    expect(initialReads).toBeGreaterThan(0);
    await expect.poll(pollReads, { timeout: 40_000 }).toBeGreaterThan(initialReads);
    await expect(banner).toHaveAttribute("data-reason", "not-configured");

    assertOnlyOrigins([PORTAL_ORIGIN, MOCK_COGNITO_ORIGIN], state.network);
  },
);

/* -------------------------------------------------------------------------- */
/* Galaxy Studio — hosted event-hub forwarding                                 */
/* -------------------------------------------------------------------------- */

interface DeadLetterMessage {
  id: string;
  "@type": string;
  messageId: string;
  consumerId: string;
  approximateReceiveCount: number;
  body: Record<string, unknown>;
}

interface StudioState {
  landingPath: string;
  list: DeadLetterMessage[];
  requests: RecordedRequest[];
  /** The event hub's idempotency store: `Idempotency-Key` → original result. */
  idempotency: Map<string, { status: number; body: unknown }>;
  replays: number;
  network: string[];
  websockets: string[];
  csp: string;
}

const REDRIVE_RESULT = {
  messageId: "dl-1",
  consumerId: "walking-skeleton-demo",
  eventId: "evt-1",
  redrivenAt: "2026-12-18T10:05:00Z",
};

function deadLetterMessage(id: string): DeadLetterMessage {
  return {
    id,
    "@type": "DeadLetterMessage",
    messageId: id,
    consumerId: "walking-skeleton-demo",
    approximateReceiveCount: 3,
    body: {
      version: "0",
      id: "evt-1",
      "detail-type": "galaxy.project-management.CustomerProjectAssignmentChangeEvent",
      source: "galaxy",
      detail: { eventId: "evt-1" },
    },
  };
}

function makeStudioState(): StudioState {
  return {
    landingPath: "/",
    list: [deadLetterMessage("dl-1")],
    requests: [],
    idempotency: new Map(),
    replays: 0,
    network: [],
    websockets: [],
    csp: cspForStudio(),
  };
}

/** The hosted Galaxy Studio runtime config (the delivery stack's exact shape). */
function studioConfig(): Record<string, string> {
  return {
    VITE_COGNITO_DOMAIN: MOCK_COGNITO,
    VITE_COGNITO_CLIENT_ID: STUDIO_CLIENT_ID,
    VITE_PRODUCT_ORDERING_API_BASE_URL: "/",
    VITE_IDENTITY_ACCESS_API_BASE_URL: "/",
    VITE_EVENT_HUB_API_BASE_URL: "/",
  };
}

function studioClaims(): Record<string, unknown> {
  return {
    sub: "ev-1",
    email: "ev-1@example.internal",
    "cognito:groups": ["eventOperator"],
  };
}

/**
 * Mock the event hub API behind the Studio's own origin: the browser's
 * `/tmf-api/event/v4/*` requests are answered as the forwarded event hub would
 * answer them, including the 401 TMF `Error` for a request without a valid
 * token and the idempotent redrive replay for a repeated `Idempotency-Key`.
 */
async function mockStudioEventApi(page: Page, state: StudioState): Promise<void> {
  await page.route(`**${EVENT_API}/**`, async (route) => {
    const request = route.request();
    const method = request.method();
    const url = new URL(request.url());
    const index = url.pathname.indexOf(EVENT_API);
    const path = index >= 0 ? url.pathname.slice(index + EVENT_API.length) : url.pathname;
    const query = Object.fromEntries(url.searchParams.entries());
    const headers = request.headers();
    const body = parseBody(request);
    const authorization = headers["authorization"] ?? "";

    state.network.push(request.url());
    state.requests.push({
      method,
      url: request.url(),
      path,
      query,
      headers,
      body,
    });

    // Requests without a valid token are refused with the event hub's own 401
    // TMF error response (the hosted distribution forwards it unchanged).
    if (!authorization.startsWith("Bearer ")) {
      await fulfillError(route, {
        status: 401,
        reason: "Unauthorized",
        message: "A valid access token is required",
        correlationId: "corr-event-401",
      });
      return;
    }

    if (method === "GET" && path === "/deadLetter") {
      await fulfillJson(route, 200, state.list, countHeaders(state.list.length));
      return;
    }
    if (method === "GET" && path.startsWith("/deadLetter/")) {
      const messageId = path.slice("/deadLetter/".length);
      const message = state.list.find((item) => item.messageId === messageId);
      if (!message) {
        await fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: `dead-lettered message '${messageId}' was not found`,
          correlationId: "corr-event-404",
        });
        return;
      }
      await fulfillJson(route, 200, message);
      return;
    }
    if (method === "POST" && path === "/deadLetter/dl-1/redrive") {
      const idempotencyKey = headers["idempotency-key"] ?? "";
      if (idempotencyKey.length === 0) {
        await fulfillError(route, {
          status: 400,
          reason: "InvalidInput",
          message: "Idempotency-Key is required for the redrive command",
          correlationId: "corr-event-400",
        });
        return;
      }
      const stored = state.idempotency.get(idempotencyKey);
      if (stored !== undefined) {
        // The event hub's idempotent replay: the original result, no second copy.
        state.replays += 1;
        await fulfillJson(route, stored.status, stored.body, {
          "x-correlation-id": "corr-event-redrive",
        });
        return;
      }
      state.idempotency.set(idempotencyKey, { status: 200, body: REDRIVE_RESULT });
      await fulfillJson(route, 200, REDRIVE_RESULT, {
        "x-correlation-id": "corr-event-redrive",
      });
      return;
    }

    await fulfillError(route, {
      status: 404,
      reason: "NotFound",
      message: `operation not found: ${method} ${path}`,
      correlationId: "corr-event-404",
    });
  });
}

async function prepareStudio(
  page: Page,
  state: StudioState,
  options: { config?: Record<string, string>; withAuth?: boolean } = {},
): Promise<void> {
  page.on("request", (request) => state.network.push(request.url()));
  page.on("websocket", (ws) => state.websockets.push(ws.url()));
  const config = options.config ?? studioConfig();
  const withAuth = options.withAuth ?? true;
  await withHostedCsp(page, STUDIO_BASE, state.csp, state.network);
  await mockRuntimeConfig(page, config);
  if (withAuth) {
    const landingPath = { get current() { return state.landingPath; } };
    await mockOAuth(page, STUDIO_BASE, landingPath, studioClaims(), state.network);
  }
  await mockStudioEventApi(page, state);
}

/** Open the Studio at `path`, signing in through the mocked PKCE flow when configured. */
async function openStudio(page: Page, state: StudioState, path: string): Promise<void> {
  await prepareStudio(page, state);
  state.landingPath = path;
  try {
    await page.goto(`${STUDIO_BASE}${path}`);
  } catch {
    // The sign-in redirect may abort the first load; the shell settles below.
  }
  await page.waitForSelector('[data-testid="sign-in"], [data-testid="studio-shell"]', {
    timeout: 30_000,
  });
  const signIn = page.getByTestId("sign-in");
  if (await signIn.isVisible().catch(() => false)) {
    await signIn.click();
  }
  await expect(page.getByTestId("studio-shell")).toBeVisible({ timeout: 30_000 });
}

/* -------------------------------------------------------------------------- */
/* Requirement: The hosted Studio serves the event hub on its own address      */
/* -------------------------------------------------------------------------- */

test("The event hub address in the Studio's configuration is its own origin", async ({ page }) => {
  requireStudio();
  const state = makeStudioState();
  await openStudio(page, state, "/operations/dead-letter");
  await expect(page.getByTestId("dead-letter-row-dl-1")).toBeVisible({ timeout: 15_000 });

  const config = await page.evaluate(
    () => (window as unknown as { __GALAXY_CONFIG__?: Record<string, string> }).__GALAXY_CONFIG__ ?? {},
  );
  expect(Object.keys(config).sort()).toEqual(
    [
      "VITE_COGNITO_CLIENT_ID",
      "VITE_COGNITO_DOMAIN",
      "VITE_EVENT_HUB_API_BASE_URL",
      "VITE_IDENTITY_ACCESS_API_BASE_URL",
      "VITE_PRODUCT_ORDERING_API_BASE_URL",
    ].sort(),
  );
  // The event hub's base address is the Studio's own origin ("/"), not an
  // absolute event-hub origin.
  expect(config.VITE_EVENT_HUB_API_BASE_URL).toBe("/");
  expect(config.VITE_EVENT_HUB_API_BASE_URL).not.toMatch(/^https?:\/\/|^wss?:\/\//);
  for (const [key, value] of Object.entries(config)) {
    expect(key, `configuration key ${key}`).not.toMatch(/secret|api[_-]?key/i);
    expect(value, `configuration value ${key}`).not.toMatch(/secret|da2-[a-z0-9]{8,}|api[_-]?key/i);
  }

  // The dead-letter view is configured and its request went to the Studio's
  // own origin (the event hub is never called by an absolute URL).
  await expect(page.getByTestId("dead-letter-not-configured")).toHaveCount(0);
  const listRequest = state.requests.find(
    (req) => req.method === "GET" && req.path === "/deadLetter",
  );
  expect(listRequest).toBeDefined();
  expect(originOf(listRequest!.url)).toBe(STUDIO_ORIGIN);
  expect(listRequest!.url.startsWith(`${STUDIO_BASE}${EVENT_API}/deadLetter`)).toBe(true);

  assertOnlyOrigins([STUDIO_ORIGIN, MOCK_COGNITO_ORIGIN], state.network);
});

test("A dead-letter request from the hosted Studio is answered by the event hub", async ({ page }) => {
  requireStudio();
  const state = makeStudioState();
  await openStudio(page, state, "/operations/dead-letter");

  // The dead-letter list loads through the Studio address with the caller's
  // sign-in token and the event hub's response is returned unchanged.
  await expect(page.getByTestId("dead-letter-screen")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("dead-letter-row-dl-1")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("dead-letter-consumer-dl-1")).toHaveText("walking-skeleton-demo");
  await expect(page.getByTestId("dead-letter-message-id-dl-1")).toHaveText("dl-1");
  const listRequest = state.requests.find(
    (req) => req.method === "GET" && req.path === "/deadLetter",
  );
  expect(listRequest).toBeDefined();
  expect(originOf(listRequest!.url)).toBe(STUDIO_ORIGIN);
  expect(listRequest!.url.startsWith(`${STUDIO_BASE}${EVENT_API}/deadLetter`)).toBe(true);
  expect(listRequest!.query.limit).toBe("100");
  expect(listRequest!.headers["authorization"]).toBe(`Bearer ${MOCK_ACCESS_TOKEN}`);
  expect(listRequest!.headers["x-correlation-id"]).toBeTruthy();

  // Inspect the message: the detail request is also same-origin, with the
  // token, and its status/body are returned unchanged to the view.
  await page.getByTestId("dead-letter-open-dl-1").click();
  await expect(page.getByTestId("dead-letter-detail")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("dead-letter-detail-message-id")).toHaveText("dl-1");
  await expect(page.getByTestId("dead-letter-detail-consumer")).toHaveText(
    "walking-skeleton-demo",
  );
  await expect(page.getByTestId("dead-letter-detail-receive-count")).toHaveText("3");
  await expect(page.getByTestId("dead-letter-detail-body")).toContainText('"eventId": "evt-1"');
  const detailRequest = state.requests.find(
    (req) => req.method === "GET" && req.path === "/deadLetter/dl-1",
  );
  expect(detailRequest).toBeDefined();
  expect(originOf(detailRequest!.url)).toBe(STUDIO_ORIGIN);
  expect(detailRequest!.headers["authorization"]).toBe(`Bearer ${MOCK_ACCESS_TOKEN}`);

  // The browser made no request to another origin (only the Studio origin and
  // the mocked sign-in origin).
  assertOnlyOrigins([STUDIO_ORIGIN, MOCK_COGNITO_ORIGIN], state.network);
});

test("The Studio address does not open the event hub without a sign-in", async ({ page }) => {
  requireStudio();
  const state = makeStudioState();
  // A Studio configured without sign-in settings renders the sign-in screen and
  // never signs in, so no protected read is issued by the app.
  const noSignInConfig: Record<string, string> = {
    VITE_PRODUCT_ORDERING_API_BASE_URL: "/",
    VITE_IDENTITY_ACCESS_API_BASE_URL: "/",
    VITE_EVENT_HUB_API_BASE_URL: "/",
  };
  await prepareStudio(page, state, { config: noSignInConfig, withAuth: false });
  await page.goto(`${STUDIO_BASE}/operations/dead-letter`);
  await expect(page.getByTestId("sign-in")).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId("studio-shell")).toHaveCount(0);
  expect(state.requests).toHaveLength(0);

  // A request reaching the Studio's address without a valid token is refused
  // with the event hub's own 401 error response.
  const probe = await page.evaluate(async () => {
    const response = await fetch("/tmf-api/event/v4/deadLetter");
    return {
      status: response.status,
      body: (await response.json()) as Record<string, unknown>,
      correlationId: response.headers.get("x-correlation-id"),
    };
  });
  expect(probe.status).toBe(401);
  expect(probe.body).toMatchObject({
    code: "401",
    reason: "Unauthorized",
    message: "A valid access token is required",
  });
  expect(probe.correlationId).toBe("corr-event-401");
  expect(state.requests).toHaveLength(1);
  expect(state.requests[0]!.headers["authorization"]).toBeUndefined();
  expect(originOf(state.requests[0]!.url)).toBe(STUDIO_ORIGIN);

  assertOnlyOrigins([STUDIO_ORIGIN], state.network);
});

test("The event hub is not reachable from the Studio by another origin", async ({ page }) => {
  requireStudio();
  const state = makeStudioState();
  await openStudio(page, state, "/operations/dead-letter");
  await expect(page.getByTestId("dead-letter-row-dl-1")).toBeVisible({ timeout: 15_000 });

  // The runtime config puts the event hub on the Studio's own origin.
  const config = await page.evaluate(
    () => (window as unknown as { __GALAXY_CONFIG__?: Record<string, string> }).__GALAXY_CONFIG__ ?? {},
  );
  expect(config.VITE_EVENT_HUB_API_BASE_URL).toBe("/");

  // The page's permitted connections (the hosted Studio's CSP connect-src)
  // name only the Studio's own origin and the sign-in origin — no event-hub
  // origin was added.
  const connectSrc = connectSrcOf(state.csp);
  expect([...connectSrc].sort()).toEqual(["'self'", MOCK_COGNITO].sort());
  expect(connectSrc.some((source) => source.includes("execute-api") || source.includes("event"))).toBe(
    false,
  );
  expect(connectSrc.includes("*")).toBe(false);

  // A request to another event-hub origin is blocked by the browser's
  // permitted connections.
  await page.evaluate(() => {
    (window as unknown as { __cspViolations?: string[] }).__cspViolations = [];
    document.addEventListener("securitypolicyviolation", (event) => {
      const violation = event as unknown as { violatedDirective: string; blockedURI: string };
      (window as unknown as { __cspViolations?: string[] }).__cspViolations!.push(
        `${violation.violatedDirective} ${violation.blockedURI}`,
      );
    });
  });
  await page.evaluate(() => {
    void fetch("https://event-hub-other.example/tmf-api/event/v4/deadLetter").catch(
      () => undefined,
    );
  });
  await expect
    .poll(
      () =>
        page.evaluate(
          () => (window as unknown as { __cspViolations?: string[] }).__cspViolations ?? [],
        ),
      { timeout: 5_000 },
    )
    .not.toEqual([]);
  const violations = await page.evaluate(
    () => (window as unknown as { __cspViolations?: string[] }).__cspViolations ?? [],
  );
  expect(
    violations.some(
      (violation) =>
        violation.includes("connect-src") && violation.includes("event-hub-other.example"),
    ),
  ).toBe(true);

  // The app's own event-hub calls went to the Studio's own origin; no request
  // reached another origin (the deliberately blocked probe is excluded).
  const eventRequests = state.requests.filter((req) => req.path.startsWith("/deadLetter"));
  expect(eventRequests.length).toBeGreaterThan(0);
  for (const request of eventRequests) {
    expect(originOf(request.url)).toBe(STUDIO_ORIGIN);
    expect(request.url.startsWith(`${STUDIO_BASE}${EVENT_API}/`)).toBe(true);
  }
  assertOnlyOrigins([STUDIO_ORIGIN, MOCK_COGNITO_ORIGIN], state.network, [
    "https://event-hub-other.example",
  ]);
});

test("A redrive command submitted through the Studio address reaches the event hub", async ({ page }) => {
  requireStudio();
  const state = makeStudioState();
  await openStudio(page, state, "/operations/dead-letter");
  await expect(page.getByTestId("dead-letter-row-dl-1")).toBeVisible({ timeout: 15_000 });

  // Submit the redrive through the Studio's dead-letter view (one confirmation).
  await page.getByTestId("dead-letter-redrive-dl-1").click();
  const dialog = page.getByTestId("dead-letter-redrive-dialog-dl-1");
  await expect(dialog).toBeVisible({ timeout: 15_000 });
  await expect(dialog.getByTestId("dead-letter-redrive-confirm-dl-1")).toBeVisible();
  // Activate the confirmation with the keyboard (focus + Enter): the shared
  // ui-kit classes position this dialog, and the delivered Studio build does
  // not include the ui-kit Tailwind utilities (pre-existing, out of this
  // change's writes), so the button sits outside the viewport for pointer
  // clicks; keyboard activation still drives the same confirm handler.
  await dialog.getByTestId("dead-letter-redrive-confirm-dl-1").focus();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("dead-letter-redrive-status")).toContainText(
    "Redriven message dl-1 to walking-skeleton-demo (event evt-1) at 2026-12-18T10:05:00Z.",
    { timeout: 15_000 },
  );
  await expect(page.getByTestId("dead-letter-redrive-error")).toHaveCount(0);

  // The POST went to the Studio's own origin with the sign-in token and an
  // Idempotency-Key; the event hub's response is returned unchanged.
  const posts = state.requests.filter(
    (req) => req.method === "POST" && req.path === "/deadLetter/dl-1/redrive",
  );
  expect(posts).toHaveLength(1);
  const first = posts[0]!;
  expect(originOf(first.url)).toBe(STUDIO_ORIGIN);
  expect(first.url).toBe(`${STUDIO_BASE}${EVENT_API}/deadLetter/dl-1/redrive`);
  expect(first.headers["authorization"]).toBe(`Bearer ${MOCK_ACCESS_TOKEN}`);
  const idempotencyKey = first.headers["idempotency-key"];
  expect(idempotencyKey).toBeTruthy();
  expect(first.body).toBeUndefined();
  expect(state.idempotency.get(idempotencyKey!)).toEqual({ status: 200, body: REDRIVE_RESULT });

  // The list refreshed after the command settled (a fresh, uncached path
  // request through the Studio address).
  await expect
    .poll(
      () =>
        state.requests.filter((req) => req.method === "GET" && req.path === "/deadLetter").length,
      { timeout: 10_000 },
    )
    .toBeGreaterThanOrEqual(2);

  // A repeat with the same key through the Studio address returns the original
  // result and redrives no second copy.
  const replay = await page.evaluate(
    async ({ authorization, key }) => {
      const response = await fetch("/tmf-api/event/v4/deadLetter/dl-1/redrive", {
        method: "POST",
        headers: { Authorization: authorization, "Idempotency-Key": key },
      });
      return {
        status: response.status,
        body: (await response.json()) as Record<string, unknown>,
        correlationId: response.headers.get("x-correlation-id"),
      };
    },
    { authorization: first.headers["authorization"]!, key: idempotencyKey! },
  );
  expect(replay.status).toBe(200);
  expect(replay.body).toEqual(REDRIVE_RESULT);
  expect(replay.correlationId).toBe("corr-event-redrive");
  expect(state.replays).toBe(1);

  assertOnlyOrigins([STUDIO_ORIGIN, MOCK_COGNITO_ORIGIN], state.network);
});
