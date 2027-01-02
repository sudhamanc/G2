/**
 * Playwright e2e — Galaxy Studio shell grouping and admin screens
 * (harden-studio-shell-and-admin task 5.4; design › Test criteria › End-to-end,
 * Test design hooks › Playwright e2e; specs/studio: shell navigation by area,
 * admin-only gating, role creation, agent rebind, connectivity test and the
 * registry audit trail).
 *
 * The suite is GATED like the other Studio specs: it skips cleanly unless
 * `GALAXY_STUDIO_BASE_URL` points at a running Studio (local `npm run dev` /
 * preview or the dev deploy) and `GALAXY_E2E_USERNAME` / `GALAXY_E2E_PASSWORD`
 * name a platform administrator (`galaxy-admin`). The admin walk signs in
 * through the real Cognito hosted UI with those credentials (the
 * studio-order-operations helper); the catalog-manager refusal and
 * access-change legs intercept the OAuth token response so `cognito:groups` is
 * deterministic per sign-in (each sign-in obtains a new access token).
 *
 * Every admin API call is intercepted at the browser boundary (`page.route`
 * over `**\/tmf-api/identityAccessManagement/v1/**` and
 * `**\/tmf-api/modelRegistryManagement/v1/**`) with an in-memory, per-test
 * model of roles, model profiles, bindings and both audit lists, so the demo
 * story is deterministic and never mutates a deployed environment. The
 * mock records every request (method, path, headers including the
 * `Idempotency-Key`) so the suite can assert the key is present on commands and
 * absent on `/modelProfile/{id}/test`, and that a catalog manager's refusal
 * walk issues zero admin-path requests.
 *
 * Run (from the checkout root)::
 *
 *     GALAXY_STUDIO_BASE_URL=http://127.0.0.1:5174 \
 *       GALAXY_E2E_USERNAME=galaxy-admin \
 *       GALAXY_E2E_PASSWORD="<the galaxy-admin password>" \
 *       npx playwright test tests/e2e/studio-shell-and-admin.spec.ts
 *
 * Without the three env vars the whole suite is skipped.
 */

import { test, expect, type Page, type Route, type Request } from "@playwright/test";

const BASE_URL = (process.env.GALAXY_STUDIO_BASE_URL ?? "").replace(/\/+$/, "");
const USERNAME = process.env.GALAXY_E2E_USERNAME ?? "";
const PASSWORD = process.env.GALAXY_E2E_PASSWORD ?? "";

test.skip(
  !BASE_URL || !USERNAME || !PASSWORD,
  "Studio shell and admin e2e needs GALAXY_STUDIO_BASE_URL + GALAXY_E2E_USERNAME + GALAXY_E2E_PASSWORD",
);

const ID_PREFIX = "/tmf-api/identityAccessManagement/v1";
const MR_PREFIX = "/tmf-api/modelRegistryManagement/v1";
const ADMIN_ROLES = ["admin"];

/* -------------------------------------------------------------------------- */
/* Deterministic fixtures (the design's seed data)                            */
/* -------------------------------------------------------------------------- */

interface Role {
  id: string;
  href: string;
  "@type": "Role";
  name: string;
  description?: string;
  isSystem: boolean;
  createdAt: string;
  updatedAt: string;
}

interface ModelProfile {
  id: string;
  href: string;
  "@type": "ModelProfile";
  name: string;
  provider: string;
  baseUrl: string;
  modelId: string;
  authType: string;
  secretReference: string;
  timeoutSeconds: number;
  maxTokens: number;
  fallbackProfileName: string | null;
  state: "active" | "inactive";
  createdAt: string;
  updatedAt: string;
}

interface AgentModelBinding {
  id: string;
  href: string;
  "@type": "AgentModelBinding";
  agent: string;
  profileName: string;
  createdAt: string;
  updatedAt: string;
}

interface AuditEntry {
  id: string;
  href: string;
  "@type": "AuditEntry";
  actor: string;
  actorKind: string;
  action: string;
  target: string;
  outcome: string;
  correlationId: string;
  createdAt: string;
}

interface ChangedField {
  field: string;
  oldValue: string | null;
  newValue: string | null;
}

interface RegistryAuditEntry {
  id: string;
  href: string;
  "@type": "RegistryAuditEntry";
  actor: string;
  actorKind: string;
  action: string;
  targetType: string;
  targetId: string;
  targetName: string | null;
  changedFields: ChangedField[] | null;
  correlationId: string;
  createdAt: string;
}

interface RecordedRequest {
  method: string;
  path: string;
  headers: Record<string, string>;
  idempotencyKey: string | null;
  body?: unknown;
}

interface MockApiError {
  status: number;
  reason: string;
  message: string;
  correlationId: string;
}

interface MockState {
  roles: Role[];
  profiles: ModelProfile[];
  bindings: AgentModelBinding[];
  platformAudit: AuditEntry[];
  registryAudit: RegistryAuditEntry[];
  requests: RecordedRequest[];
  sequence: number;
}

const ISO_NOW = "2026-12-31T00:00:00Z";

function role(
  id: string,
  name: string,
  description: string,
  isSystem: boolean,
): Role {
  return {
    id,
    href: `${ID_PREFIX}/role/${id}`,
    "@type": "Role",
    name,
    description,
    isSystem,
    createdAt: ISO_NOW,
    updatedAt: ISO_NOW,
  };
}

function profile(
  id: string,
  name: string,
  provider: string,
  baseUrl: string,
  modelId: string,
  secretReference: string,
  timeoutSeconds: number,
  maxTokens: number,
  fallbackProfileName: string | null,
  state: "active" | "inactive",
): ModelProfile {
  return {
    id,
    href: `${MR_PREFIX}/modelProfile/${id}`,
    "@type": "ModelProfile",
    name,
    provider,
    baseUrl,
    modelId,
    authType: "apiKey",
    secretReference,
    timeoutSeconds,
    maxTokens,
    fallbackProfileName,
    state,
    createdAt: ISO_NOW,
    updatedAt: ISO_NOW,
  };
}

function binding(id: string, agent: string, profileName: string): AgentModelBinding {
  return {
    id,
    href: `${MR_PREFIX}/agentModelBinding/${id}`,
    "@type": "AgentModelBinding",
    agent,
    profileName,
    createdAt: ISO_NOW,
    updatedAt: ISO_NOW,
  };
}

function auditEntry(
  id: string,
  actor: string,
  action: string,
  target: string,
  outcome: string,
  correlationId: string,
  createdAt: string,
): AuditEntry {
  return {
    id,
    href: `${ID_PREFIX}/auditEntry/${id}`,
    "@type": "AuditEntry",
    actor,
    actorKind: "user",
    action,
    target,
    outcome,
    correlationId,
    createdAt,
  };
}

function registryAuditEntry(
  id: string,
  action: string,
  targetType: string,
  targetId: string,
  targetName: string | null,
  changedFields: ChangedField[] | null,
  correlationId: string,
  createdAt: string,
): RegistryAuditEntry {
  return {
    id,
    href: `${MR_PREFIX}/registryAuditEntry/${id}`,
    "@type": "RegistryAuditEntry",
    actor: "admin-user-sub",
    actorKind: "user",
    action,
    targetType,
    targetId,
    targetName,
    changedFields,
    correlationId,
    createdAt,
  };
}

function makeState(): MockState {
  return {
    roles: [
      role(
        "r-admin",
        "admin",
        "Platform administrator — sees all customers and all admin APIs.",
        true,
      ),
      role(
        "r-customer-project-manager",
        "customerProjectManager",
        "Customer project manager — sees only assigned customers' data.",
        true,
      ),
    ],
    profiles: [
      profile(
        "p-reasoning",
        "reasoning",
        "openai",
        "https://api.openai.com/v1",
        "gpt-4o",
        "galaxy-model-openai-primary",
        60,
        4096,
        "fast",
        "active",
      ),
      profile(
        "p-fast",
        "fast",
        "anthropic",
        "https://api.anthropic.com",
        "claude-3-5-haiku-20241022",
        "galaxy-model-anthropic-fast",
        30,
        2048,
        null,
        "active",
      ),
      profile(
        "p-slowpoke",
        "slowpoke",
        "vllm",
        "https://vllm.example.test/v1",
        "llama-3",
        "galaxy-model-slowpoke",
        90,
        2048,
        null,
        "inactive",
      ),
    ],
    bindings: [binding("binding-order-intake", "order-intake", "reasoning")],
    platformAudit: [
      auditEntry(
        "e-2",
        "admin-demo-sub",
        "assignment.create",
        "9c4e8a1b-0000-4000-8000-000000000002",
        "success",
        "corr-b-2",
        "2026-12-04T10:10:00Z",
      ),
      auditEntry(
        "e-1",
        "pm-1",
        "request.denied",
        "customer-b",
        "denied",
        "corr-a-1",
        "2026-12-04T10:00:00Z",
      ),
    ],
    registryAudit: [
      registryAuditEntry(
        "r-profile-update",
        "profile.update",
        "modelProfile",
        "p-reasoning",
        "reasoning",
        [{ field: "modelId", oldValue: "model-a", newValue: "model-b" }],
        "corr-2",
        "2026-12-08T10:30:00Z",
      ),
    ],
    requests: [],
    sequence: 0,
  };
}

/* -------------------------------------------------------------------------- */
/* Request helpers                                                            */
/* -------------------------------------------------------------------------- */

function parseBody(request: Request): unknown {
  const raw = request.postData();
  if (!raw) return undefined;
  try {
    return JSON.parse(raw) as unknown;
  } catch {
    return undefined;
  }
}

function bodyOf(request: RecordedRequest): Record<string, unknown> | undefined {
  return typeof request.body === "object" && request.body !== null
    ? (request.body as Record<string, unknown>)
    : undefined;
}

function relativeTo(pathname: string, prefix: string): string {
  const index = pathname.indexOf(prefix);
  return index >= 0 ? pathname.slice(index + prefix.length) : pathname;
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
      "x-correlation-id": "corr-e2e",
      ...headers,
    },
    body: JSON.stringify(body),
  });
}

function tmfError(error: MockApiError): Record<string, unknown> {
  return {
    code: String(error.status),
    reason: error.reason,
    message: error.message,
    status: String(error.status),
  };
}

async function fulfillError(route: Route, error: MockApiError): Promise<void> {
  await fulfillJson(route, error.status, tmfError(error), {
    "x-correlation-id": error.correlationId,
  });
}

function totalHeaders(count: number): Record<string, string> {
  return {
    "x-total-count": String(count),
    "x-result-count": String(count),
  };
}

/* -------------------------------------------------------------------------- */
/* Deterministic API interception                                             */
/* -------------------------------------------------------------------------- */

async function mockGalaxyApi(page: Page, state: MockState): Promise<void> {
  await page.route(`**${ID_PREFIX}/**`, async (route) => {
    const request = route.request();
    const method = request.method();
    const url = new URL(request.url());
    const path = relativeTo(url.pathname, ID_PREFIX);
    const headers = request.headers();
    state.requests.push({
      method,
      path,
      headers,
      idempotencyKey: headers["idempotency-key"] ?? null,
      body: parseBody(request),
    });

    if (method === "GET" && path === "/role") {
      return fulfillJson(route, 200, state.roles, totalHeaders(state.roles.length));
    }
    if (method === "POST" && path === "/role") {
      const body = parseBody(request) as Record<string, unknown> | undefined;
      const name = String(body?.name ?? "");
      if (state.roles.some((existing) => existing.name === name)) {
        return fulfillError(route, {
          status: 409,
          reason: "Conflict",
          message: `Role '${name}' already exists`,
          correlationId: "corr-e2e-role-409",
        });
      }
      state.sequence += 1;
      const created = role(
        `r-new-${state.sequence}`,
        name,
        typeof body?.description === "string" ? body.description : "",
        false,
      );
      state.roles.push(created);
      return fulfillJson(route, 201, created, { location: created.href });
    }
    if (method === "PATCH" && path.startsWith("/role/")) {
      const id = path.slice("/role/".length);
      const current = state.roles.find((candidate) => candidate.id === id);
      if (!current) {
        return fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: "role not found",
          correlationId: "corr-e2e-404",
        });
      }
      const body = parseBody(request) as Record<string, unknown> | undefined;
      if (!current.isSystem && typeof body?.name === "string") current.name = body.name;
      if (typeof body?.description === "string") current.description = body.description;
      current.updatedAt = ISO_NOW;
      return fulfillJson(route, 200, current);
    }
    if (method === "GET" && path === "/userGroupAuthority") {
      return fulfillJson(route, 200, {
        id: "authority",
        href: `${ID_PREFIX}/userGroupAuthority`,
        "@type": "UserGroupAuthority",
        platformAdmin: true,
        groupAdmin: false,
      });
    }
    return fulfillError(route, {
      status: 404,
      reason: "NotFound",
      message: `no mocked identity route for ${method} ${path}`,
      correlationId: "corr-e2e-404",
    });
  });

  await page.route(`**${MR_PREFIX}/**`, async (route) => {
    const request = route.request();
    const method = request.method();
    const url = new URL(request.url());
    const path = relativeTo(url.pathname, MR_PREFIX);
    const headers = request.headers();
    state.requests.push({
      method,
      path,
      headers,
      idempotencyKey: headers["idempotency-key"] ?? null,
      body: parseBody(request),
    });

    if (method === "GET" && path === "/modelProfile") {
      return fulfillJson(
        route,
        200,
        state.profiles,
        totalHeaders(state.profiles.length),
      );
    }
    if (method === "GET" && path === "/agentModelBinding") {
      return fulfillJson(
        route,
        200,
        state.bindings,
        totalHeaders(state.bindings.length),
      );
    }
    if (method === "PATCH" && path.startsWith("/agentModelBinding/")) {
      const id = path.slice("/agentModelBinding/".length);
      const current = state.bindings.find((candidate) => candidate.id === id);
      if (!current) {
        return fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: "agent model binding not found",
          correlationId: "corr-e2e-404",
        });
      }
      const body = parseBody(request) as Record<string, unknown> | undefined;
      const nextProfile = String(body?.profileName ?? "");
      if (!state.profiles.some((candidate) => candidate.name === nextProfile)) {
        return fulfillError(route, {
          status: 400,
          reason: "InvalidInput",
          message: `profileName '${nextProfile}' does not reference an existing profile`,
          correlationId: "corr-e2e-400",
        });
      }
      const previous = current.profileName;
      current.profileName = nextProfile;
      current.updatedAt = ISO_NOW;
      state.sequence += 1;
      const auditId = `r-rebind-${state.sequence}`;
      state.registryAudit.unshift(
        registryAuditEntry(
          auditId,
          "binding.rebind",
          "agentModelBinding",
          current.id,
          current.agent,
          [{ field: "profileName", oldValue: previous, newValue: nextProfile }],
          "corr-e2e-rebind",
          "2026-12-08T10:20:00Z",
        ),
      );
      return fulfillJson(route, 200, current);
    }
    if (method === "GET" && path === "/registryAuditEntry") {
      return fulfillJson(
        route,
        200,
        state.registryAudit,
        totalHeaders(state.registryAudit.length),
      );
    }
    if (method === "GET" && path === "/auditEntry") {
      return fulfillJson(
        route,
        200,
        state.platformAudit,
        totalHeaders(state.platformAudit.length),
      );
    }
    if (method === "GET" && path.startsWith("/auditEntry/")) {
      const id = path.slice("/auditEntry/".length);
      const entry = state.platformAudit.find((candidate) => candidate.id === id);
      if (!entry) {
        return fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: "audit entry not found",
          correlationId: "corr-e2e-404",
        });
      }
      return fulfillJson(route, 200, entry);
    }
    if (method === "POST" && /^\/modelProfile\/[^/]+\/test$/.test(path)) {
      const profileId = path.split("/")[2];
      const target = state.profiles.find((candidate) => candidate.id === profileId);
      if (!target) {
        return fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: "model profile not found",
          correlationId: "corr-e2e-404",
        });
      }
      return fulfillJson(route, 200, {
        id: `test-${profileId}`,
        href: `${MR_PREFIX}/modelProfile/${profileId}/testResult`,
        "@type": "ModelProfileTestResult",
        profile: {
          id: target.id,
          href: `${MR_PREFIX}/modelProfile/${target.id}`,
          "@type": "ModelProfile",
        },
        status: "healthy",
        reason: null,
        testedAt: "2026-12-08T10:05:00Z",
      });
    }
    if (method === "POST" && path === "/modelProfile") {
      const body = parseBody(request) as Record<string, unknown> | undefined;
      const name = String(body?.name ?? "");
      if (state.profiles.some((candidate) => candidate.name === name)) {
        return fulfillError(route, {
          status: 409,
          reason: "Conflict",
          message: `Model profile '${name}' already exists`,
          correlationId: "corr-e2e-409",
        });
      }
      state.sequence += 1;
      const created = profile(
        `p-new-${state.sequence}`,
        name,
        String(body?.provider ?? ""),
        String(body?.baseUrl ?? ""),
        String(body?.modelId ?? ""),
        String(body?.secretReference ?? ""),
        Number(body?.timeoutSeconds ?? 1),
        Number(body?.maxTokens ?? 1),
        typeof body?.fallbackProfileName === "string" ? body.fallbackProfileName : null,
        "active",
      );
      state.profiles.push(created);
      return fulfillJson(route, 201, created, { location: created.href });
    }
    if (method === "PATCH" && path.startsWith("/modelProfile/")) {
      const id = path.slice("/modelProfile/".length);
      const target = state.profiles.find((candidate) => candidate.id === id);
      if (!target) {
        return fulfillError(route, {
          status: 404,
          reason: "NotFound",
          message: "model profile not found",
          correlationId: "corr-e2e-404",
        });
      }
      const body = parseBody(request) as Record<string, unknown> | undefined;
      if (typeof body?.provider === "string") target.provider = body.provider;
      if (typeof body?.baseUrl === "string") target.baseUrl = body.baseUrl;
      if (typeof body?.modelId === "string") target.modelId = body.modelId;
      if (typeof body?.authType === "string") target.authType = body.authType;
      if (typeof body?.secretReference === "string") {
        target.secretReference = body.secretReference;
      }
      if (typeof body?.timeoutSeconds === "number") target.timeoutSeconds = body.timeoutSeconds;
      if (typeof body?.maxTokens === "number") target.maxTokens = body.maxTokens;
      if (body && "fallbackProfileName" in body) {
        target.fallbackProfileName =
          typeof body.fallbackProfileName === "string" ? body.fallbackProfileName : null;
      }
      target.updatedAt = ISO_NOW;
      return fulfillJson(route, 200, target);
    }
    return fulfillError(route, {
      status: 404,
      reason: "NotFound",
      message: `no mocked model-registry route for ${method} ${path}`,
      correlationId: "corr-e2e-404",
    });
  });
}

/* -------------------------------------------------------------------------- */
/* Sign-in helpers and token-claims control                                   */
/* -------------------------------------------------------------------------- */

function base64UrlJson(value: unknown): string {
  return Buffer.from(JSON.stringify(value)).toString("base64url");
}

function unsignedIdToken(claims: Record<string, unknown>): string {
  const header = base64UrlJson({ alg: "none", typ: "JWT" });
  const payload = base64UrlJson({ ...claims, token_use: "id" });
  return `${header}.${payload}.sig`;
}

/**
 * Intercept the OAuth token exchange so a sign-in obtains a new access token
 * whose ID-token `cognito:groups` claim is set to the chosen groups. This
 * models a role granted or removed and the caller signing in again.
 */
async function mockTokenClaims(
  page: Page,
  groups: string[],
): Promise<{ groups: string[] }> {
  const holder = { groups };
  await page.route("**/oauth2/token*", async (route) => {
    await route.fulfill({
      status: 200,
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        access_token: "mock-access-token",
        id_token: unsignedIdToken({
          sub: "e2e-user",
          email: "e2e-user@example.internal",
          "cognito:groups": holder.groups,
        }),
        refresh_token: "mock-refresh-token",
        token_type: "Bearer",
        expires_in: 3600,
      }),
    });
  });
  return holder;
}

async function clickSignInAndComplete(page: Page): Promise<void> {
  const shell = page.getByTestId("studio-shell");
  if (await shell.isVisible().catch(() => false)) return;
  const signInButton = page.getByTestId("sign-in");
  if (await signInButton.isVisible().catch(() => false)) {
    await signInButton.click();
  }
  const usernameField = page.locator('input[name="username"], input#username').first();
  await expect
    .poll(
      async () =>
        (await usernameField.isVisible().catch(() => false)) ||
        (await shell.isVisible().catch(() => false)),
      { timeout: 30_000 },
    )
    .toBe(true);
  if (await usernameField.isVisible().catch(() => false)) {
    await usernameField.fill(USERNAME);
    await page.locator('input[name="password"], input#password').first().fill(PASSWORD);
    await page.locator('input[name="signInSubmit"], button[type="submit"]').first().click();
  }
  await expect(shell).toBeVisible({ timeout: 30_000 });
}

/** Sign in through the Cognito hosted UI (the studio-order-operations helper). */
async function signIn(page: Page): Promise<void> {
  await page.goto(`${BASE_URL}/`);
  await clickSignInAndComplete(page);
}

/**
 * Navigate in the SPA to an address without a page reload (the tokens are
 * in memory only, so a reload would re-run the OAuth redirect). The Studio
 * router wraps `history.pushState`, which triggers the route update.
 */
async function navigate(page: Page, path: string): Promise<void> {
  await page.evaluate((target) => {
    window.history.pushState({}, "", target);
  }, path);
}

/* -------------------------------------------------------------------------- */
/* Admin demo story (galaxy-admin, real Cognito token)                        */
/* -------------------------------------------------------------------------- */

test.describe("Studio shell and admin — the admin demo story", () => {
  test("galaxy-admin sees both areas and all nine entries, creates a role, rebinds order-intake to fast, tests connectivity and sees the rebind in the Audit trail", async ({
    page,
  }) => {
    const state = makeState();
    await mockGalaxyApi(page, state);
    await signIn(page);

    // The shell shows both areas and all nine entries for an administrator.
    await expect(page.getByTestId("studio-shell")).toBeVisible();
    await expect(page.getByTestId("nav-operations")).toBeVisible();
    await expect(page.getByTestId("nav-admin")).toBeVisible();
    const adminArea = page.getByTestId("nav-admin");
    for (const entry of [
      "nav-link-reference-data",
      "nav-link-orders",
      "nav-link-umbrella-orders",
      "nav-link-fallout",
      "nav-link-dead-letter",
      "nav-link-users-and-groups",
      "nav-link-role-definitions",
      "nav-link-model-registry",
      "nav-link-audit-trail",
    ]) {
      await expect(page.getByTestId(entry)).toBeVisible();
    }
    for (const entry of [
      "nav-link-users-and-groups",
      "nav-link-role-definitions",
      "nav-link-model-registry",
      "nav-link-audit-trail",
    ]) {
      await expect(adminArea.getByTestId(entry)).toBeVisible();
    }

    // Role definitions: create billingClerk with one keyed POST.
    await page.getByTestId("nav-link-role-definitions").click();
    await expect(page.getByTestId("role-definitions-screen")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("role-row-r-admin")).toBeVisible();
    await expect(page.getByTestId("role-system-r-admin")).toHaveText("System role");
    await expect(page.getByTestId("role-system-r-customer-project-manager")).toHaveText(
      "System role",
    );

    await page.getByTestId("role-definitions-new-role").click();
    await expect(page.getByTestId("role-form-dialog")).toBeVisible();
    await page.getByTestId("role-form-name").fill("billingClerk");
    await page.getByTestId("role-form-description").fill("Can read billing-bridge records.");
    await page.getByTestId("role-form-save").click();
    await expect(page.getByTestId("role-form-dialog")).toBeHidden();

    const roleCreateCalls = state.requests.filter(
      (request) => request.method === "POST" && request.path === "/role",
    );
    expect(roleCreateCalls).toHaveLength(1);
    expect(roleCreateCalls[0].idempotencyKey).not.toBeNull();
    expect(roleCreateCalls[0].idempotencyKey).not.toBe("");

    const createdRole = state.roles.find((candidate) => candidate.name === "billingClerk");
    expect(createdRole).toBeDefined();
    const createdRoleId = createdRole!.id;
    await expect(page.getByTestId(`role-row-${createdRoleId}`)).toBeVisible();
    await expect(page.getByTestId(`role-name-${createdRoleId}`)).toHaveText("billingClerk");
    await expect(page.getByTestId(`role-description-${createdRoleId}`)).toHaveText(
      "Can read billing-bridge records.",
    );
    await expect(page.getByTestId(`role-system-${createdRoleId}`)).toHaveText(
      "Not a system role",
    );

    // Model registry: swap order-intake from reasoning to fast (one keyed
    // PATCH), run the connectivity test (no key, no body) and see healthy.
    await page.getByTestId("nav-link-model-registry").click();
    await expect(page.getByTestId("model-registry-screen")).toBeVisible({ timeout: 30_000 });

    const orderIntake = state.bindings.find((candidate) => candidate.agent === "order-intake")!;
    const fast = state.profiles.find((candidate) => candidate.name === "fast")!;
    await expect(page.getByTestId(`model-profile-row-${fast.id}`)).toBeVisible();
    await expect(page.getByTestId(`model-profile-secret-reference-${fast.id}`)).toHaveText(
      "galaxy-model-anthropic-fast",
    );
    await expect(page.getByTestId(`model-profile-state-${fast.id}`)).toContainText("active");
    await expect(page.getByTestId(`agent-binding-row-${orderIntake.id}`)).toBeVisible();
    await expect(page.getByTestId(`agent-binding-profile-${orderIntake.id}`)).toHaveText(
      "reasoning",
    );

    await page.getByTestId(`agent-binding-rebind-${orderIntake.id}`).click();
    await expect(page.getByTestId("agent-binding-form-dialog")).toBeVisible();
    await expect(page.getByTestId("agent-binding-form-agent-readonly")).toHaveText(
      "order-intake",
    );
    await page.getByTestId("agent-binding-form-profile").selectOption("fast");
    await page.getByTestId("agent-binding-form-save").click();
    await expect(page.getByTestId("agent-binding-form-dialog")).toBeHidden();

    const rebindCalls = state.requests.filter(
      (request) =>
        request.method === "PATCH" && request.path.startsWith("/agentModelBinding/"),
    );
    expect(rebindCalls).toHaveLength(1);
    expect(rebindCalls[0].idempotencyKey).not.toBeNull();
    expect(rebindCalls[0].idempotencyKey).not.toBe("");
    expect(bodyOf(rebindCalls[0])?.profileName).toBe("fast");
    await expect(page.getByTestId(`agent-binding-profile-${orderIntake.id}`)).toHaveText("fast");

    // Connectivity test: no Idempotency-Key and no body; healthy with the time.
    await page.getByTestId(`model-profile-test-${fast.id}`).click();
    await expect(page.getByTestId(`model-registry-connectivity-${fast.id}`)).toBeVisible();
    await expect(page.getByTestId("model-registry-connectivity-profile")).toHaveText("fast");
    await expect(page.getByTestId("model-registry-connectivity-status")).toContainText(
      "healthy",
    );
    await expect(page.getByTestId("model-registry-connectivity-time")).toHaveText(
      "2026-12-08T10:05:00Z",
    );
    const testCalls = state.requests.filter(
      (request) =>
        request.method === "POST" && request.path === `/modelProfile/${fast.id}/test`,
    );
    expect(testCalls).toHaveLength(1);
    expect(testCalls[0].idempotencyKey).toBeNull();
    expect(testCalls[0].body).toBeUndefined();

    // A credential value never appears on the screen (fixtures carry only
    // secret references).
    await expect(page.locator("body")).not.toContainText("sk-");
    await expect(page.locator('input[type="password"]')).toHaveCount(0);

    // Re-open: the created role and the rebound binding persist on re-read.
    await page.getByTestId("nav-link-role-definitions").click();
    await expect(page.getByTestId("role-definitions-screen")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId(`role-row-${createdRoleId}`)).toBeVisible();
    await page.getByTestId("nav-link-model-registry").click();
    await expect(page.getByTestId("model-registry-screen")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId(`agent-binding-profile-${orderIntake.id}`)).toHaveText("fast");

    // Audit trail: the rebind appears in the registry audit list with the old
    // → new profile name, and the platform entries are newest first.
    await page.getByTestId("nav-link-audit-trail").click();
    await expect(page.getByTestId("audit-trail-screen")).toBeVisible({ timeout: 30_000 });

    const rebindAudit = state.registryAudit.find((entry) => entry.action === "binding.rebind");
    expect(rebindAudit).toBeDefined();
    const rebindAuditId = rebindAudit!.id;
    await expect(page.getByTestId(`registry-audit-row-${rebindAuditId}`)).toBeVisible();
    await expect(page.getByTestId(`registry-audit-action-${rebindAuditId}`)).toHaveText(
      "binding.rebind",
    );
    await expect(page.getByTestId(`registry-audit-target-name-${rebindAuditId}`)).toHaveText(
      "order-intake",
    );
    await expect(page.getByTestId(`registry-audit-change-${rebindAuditId}-0`)).toHaveText(
      "profileName: reasoning → fast",
    );
    await expect(page.getByTestId(`registry-audit-correlation-id-${rebindAuditId}`)).toHaveText(
      "corr-e2e-rebind",
    );

    const platformRows = page.locator('[data-testid^="audit-row-"]');
    await expect(platformRows).toHaveCount(2);
    await expect(platformRows.nth(0)).toHaveAttribute("data-testid", "audit-row-e-2");
    await expect(platformRows.nth(1)).toHaveAttribute("data-testid", "audit-row-e-1");
    await expect(page.getByTestId("audit-correlation-id-e-2")).toHaveText("corr-b-2");
  });
});

/* -------------------------------------------------------------------------- */
/* Catalog manager refusal walk (token claims intercepted as catalogManager)  */
/* -------------------------------------------------------------------------- */

test.describe("Studio shell and admin — catalog manager refusal", () => {
  test("a catalog manager sees only Reference data and Users and groups and is refused at /admin/roles, /admin/model-registry and /admin/audit with zero admin API requests", async ({
    page,
  }) => {
    const state = makeState();
    await mockGalaxyApi(page, state);
    await mockTokenClaims(page, ["catalogManager"]);
    await signIn(page);

    await expect(page.getByTestId("studio-shell")).toBeVisible();
    await expect(page.getByTestId("nav-link-reference-data")).toBeVisible();
    await expect(page.getByTestId("nav-link-users-and-groups")).toBeVisible();
    for (const hidden of [
      "nav-link-role-definitions",
      "nav-link-model-registry",
      "nav-link-audit-trail",
      "nav-link-orders",
      "nav-link-umbrella-orders",
      "nav-link-fallout",
      "nav-link-dead-letter",
    ]) {
      await expect(page.getByTestId(hidden)).toHaveCount(0);
    }

    for (const [path, screenTestId] of [
      ["/admin/roles", "role-definitions-screen"],
      ["/admin/model-registry", "model-registry-screen"],
      ["/admin/audit", "audit-trail-screen"],
    ] as const) {
      await navigate(page, path);
      await expect(page.getByTestId("access-refused")).toBeVisible({ timeout: 30_000 });
      await expect(page.getByTestId("access-refused-message")).toContainText(
        "This screen requires one of these roles: admin.",
      );
      await expect(page.getByTestId(screenTestId)).toHaveCount(0);
      await expect(page.getByTestId("error-state")).toHaveCount(0);
    }

    // Zero admin-path requests across the whole refusal walk.
    const adminPaths = [
      "/role",
      "/modelProfile",
      "/agentModelBinding",
      "/auditEntry",
      "/registryAuditEntry",
    ];
    const adminRequests = state.requests.filter((request) =>
      adminPaths.some(
        (prefix) =>
          request.path === prefix ||
          request.path.startsWith(`${prefix}/`) ||
          request.path.startsWith(`${prefix}?`),
      ),
    );
    expect(adminRequests).toHaveLength(0);
  });
});

/* -------------------------------------------------------------------------- */
/* Access change with a new access token flips access on re-open              */
/* -------------------------------------------------------------------------- */

test.describe("Studio shell and admin — access change takes effect with a new access token", () => {
  test("a role granted or removed with a new access token flips access on /admin/roles", async ({
    page,
  }) => {
    const state = makeState();
    await mockGalaxyApi(page, state);
    const claims = await mockTokenClaims(page, ["catalogManager"]);
    await signIn(page);

    // No admin role: /admin/roles is refused.
    await navigate(page, "/admin/roles");
    await expect(page.getByTestId("access-refused")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("role-definitions-screen")).toHaveCount(0);
    await expect(page.getByTestId("role-row-r-admin")).toHaveCount(0);

    // The administrator grants the admin role; the caller signs in again and
    // obtains a new access token whose claims carry the admin group.
    await page.getByTestId("sign-out").click();
    await expect(page.getByTestId("sign-in")).toBeVisible({ timeout: 30_000 });
    claims.groups = ADMIN_ROLES;
    await clickSignInAndComplete(page);
    await expect(page.getByTestId("studio-shell")).toBeVisible({ timeout: 30_000 });
    await navigate(page, "/admin/roles");
    await expect(page.getByTestId("role-definitions-screen")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("role-row-r-admin")).toBeVisible();

    // The administrator removes the admin role; a new token signs in again and
    // /admin/roles is refused with no role data.
    await page.getByTestId("sign-out").click();
    await expect(page.getByTestId("sign-in")).toBeVisible({ timeout: 30_000 });
    claims.groups = ["catalogManager"];
    await clickSignInAndComplete(page);
    await expect(page.getByTestId("studio-shell")).toBeVisible({ timeout: 30_000 });
    await navigate(page, "/admin/roles");
    await expect(page.getByTestId("access-refused")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("role-definitions-screen")).toHaveCount(0);
    await expect(page.getByTestId("role-row-r-admin")).toHaveCount(0);
  });
});
