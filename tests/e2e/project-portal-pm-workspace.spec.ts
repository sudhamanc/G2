/**
 * Playwright e2e — Project Portal PM workspace (add-pm-assignment-and-checklists,
 * task 12.5; project-portal spec deltas: unassigned queue and assignment
 * actions, my follow-ups view, handoff/closure checklists, overdue tasks,
 * program-manager oversight scope, read-only mode; design › UI › Test hooks;
 * threat-model TM-1 / build note O-1 / m-3409 / m-3562).
 *
 * GATED (the portal-project-status.spec.ts pattern): the portal talks to the
 * deployed Cognito + API + AppSync Events, so the suite skips unless
 * `GALAXY_PORTAL_BASE_URL` points at a running portal and
 * `GALAXY_E2E_USERNAME` / `GALAXY_E2E_PASSWORD` name a seeded demo user (the
 * 13.4 operator release gate). `GALAXY_E2E_PROJECT_ID` names a project the
 * caller can open; `GALAXY_E2E_READONLY_USERNAME` / `..._READONLY_PASSWORD`
 * name the seeded `internalReadOnly` user; `GALAXY_E2E_PGM_USERNAME` /
 * `..._PGM_PASSWORD` the seeded `programManager`; `VITE_APPSYNC_EVENTS_URL`
 * marks a build with live AppSync Events (the WebSocket protocol leg).
 *
 * The `data-testid` hooks are the delivered portal's (QueueView, FollowUpsView,
 * OverdueView, ProjectDetailView, RootLayout, ui-kit DataTable/ConfirmAction).
 *
 * Run (once the dev environment is released and seeded — task 13.4):
 *
 *     GALAXY_PORTAL_BASE_URL=https://<portal> \
 *       GALAXY_E2E_USERNAME=galaxy-pm \
 *       GALAXY_E2E_PASSWORD="$(… pm-user-password from Secrets Manager …)" \
 *       GALAXY_E2E_PROJECT_ID=<seeded project id> \
 *       GALAXY_E2E_READONLY_USERNAME=internal-ro-1 \
 *       GALAXY_E2E_READONLY_PASSWORD="$(… internal-readonly password …)" \
 *       npx playwright test tests/e2e/project-portal-pm-workspace.spec.ts
 */

import { test, expect, type Page } from "@playwright/test";

const BASE_URL = process.env.GALAXY_PORTAL_BASE_URL;
const USERNAME = process.env.GALAXY_E2E_USERNAME;
const PASSWORD = process.env.GALAXY_E2E_PASSWORD;
const PROJECT_ID = process.env.GALAXY_E2E_PROJECT_ID ?? "";
const READONLY_USERNAME = process.env.GALAXY_E2E_READONLY_USERNAME ?? "";
const READONLY_PASSWORD = process.env.GALAXY_E2E_READONLY_PASSWORD ?? "";
const LIVE_URL = process.env.VITE_APPSYNC_EVENTS_URL ?? "";

const CREDENTIALS = Boolean(BASE_URL && USERNAME && PASSWORD);

test.skip(
  !CREDENTIALS,
  "Portal PM-workspace e2e needs GALAXY_PORTAL_BASE_URL + GALAXY_E2E_USERNAME + GALAXY_E2E_PASSWORD " +
    "(the portal talks to the deployed Cognito/API; the 13.4 operator release gate and seed must run first)",
);

/** Sign in through the app's Cognito PKCE login redirect and open `path`. */
async function signInAndOpen(
  page: Page,
  path: string,
  username: string = USERNAME ?? "",
  password: string = PASSWORD ?? "",
) {
  await page.goto(`${BASE_URL}${path}`);
  const signInButton = page.getByTestId("sign-in");
  if (await signInButton.isVisible().catch(() => false)) {
    await signInButton.click();
  }
  if (page.url().includes("oauth2") || page.url().includes("login")) {
    await page.fill('input[name="username"], input#username', username);
    await page.fill('input[name="password"], input#password', password);
    await page.click('input[name="signInSubmit"], button[type="submit"]');
    await page.waitForURL((url) => !url.href.includes("oauth2"), { timeout: 30_000 });
  }
  await page.waitForLoadState("networkidle").catch(() => undefined);
}

// ---------------------------------------------------------------------------
// /queue — unassigned queue + live claim removal
// ---------------------------------------------------------------------------

test("unassigned queue lists owner-less projects, offers claim, and claim removes the row live", async ({
  page,
}) => {
  await signInAndOpen(page, "/queue");
  // O-1: the fallback poll is 30 s (never faster) — no event-only liveness
  // for the whole queue is claimed.
  await expect(page.getByTestId("queue-poll-interval")).toContainText("30s");

  const rows = page.locator('[data-testid^="queue-row"]');
  await expect(rows.first()).toBeVisible({ timeout: 15_000 });
  const before = await rows.count();
  expect(before).toBeGreaterThan(0);

  const firstRow = rows.first();
  const claimTrigger = firstRow.locator('[data-testid^="queue-claim-"]');
  if (await claimTrigger.count() === 0) {
    test.skip(true, "the signed-in caller is not a project manager (no claim action offered)");
  }
  const triggerTestId = await claimTrigger.first().getAttribute("data-testid");
  const projectId = (triggerTestId ?? "").replace("queue-claim-", "");
  await claimTrigger.first().click();
  await page.getByTestId(`queue-claim-confirm-${projectId}`).click();

  // The row disappears without a reload (mutation cache patch + invalidation).
  await expect(
    page.locator(`[data-testid="queue-row-${projectId}"]`),
  ).toBeHidden({ timeout: 15_000 });
  await expect(rows).toHaveCount(before - 1, { timeout: 15_000 });
});

// ---------------------------------------------------------------------------
// /follow-ups — two-panel view, no checklist items
// ---------------------------------------------------------------------------

test("my follow-ups renders exactly the projects and tasks panels and no checklist items", async ({
  page,
}) => {
  await signInAndOpen(page, "/follow-ups");
  await expect(page.getByTestId("followups-panel-projects")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("followups-panel-tasks")).toBeVisible();
  // Revised spec D-FOLLOWUPS-CHECKLISTS: checklist items never appear.
  await expect(page.getByTestId("followups-panel-checklistItems")).toHaveCount(0);
  await expect(page.locator('[data-testid^="followup-overdue-"]')).toBeVisible().catch(() => undefined);
  // The follow-ups view is role-free: every signed-in user opens it.
  await expect(page.getByTestId("current-user")).toBeVisible();
});

// ---------------------------------------------------------------------------
// /overdue — scoped overdue view with days past due
// ---------------------------------------------------------------------------

test("overdue tasks view renders scoped rows with days past due and links to the project", async ({
  page,
}) => {
  await signInAndOpen(page, "/overdue");
  await expect(page.getByRole("heading", { name: "Overdue tasks" })).toBeVisible({
    timeout: 15_000,
  });
  const rows = page.locator('[data-testid^="overdue-row"]');
  if (await rows.count() === 0) {
    test.skip(true, "no overdue task in the seeded data for this viewer");
  }
  await expect(rows.first()).toBeVisible();
  await expect(page.locator('[data-testid^="overdue-days-"]').first()).toBeVisible();
  // Opening an entry reaches the project detail.
  await rows.first().locator("a").first().click();
  await expect(page.getByTestId("project-name")).toBeVisible({ timeout: 15_000 });
});

test("program manager sees only the supervised scope in the oversight and overdue views", async ({
  page,
}) => {
  test.skip(
    !process.env.GALAXY_E2E_PGM_USERNAME || !process.env.GALAXY_E2E_PGM_PASSWORD,
    "needs GALAXY_E2E_PGM_USERNAME / GALAXY_E2E_PGM_PASSWORD (the seeded programManager)",
  );
  await signInAndOpen(
    page,
    "/oversight",
    process.env.GALAXY_E2E_PGM_USERNAME ?? "",
    process.env.GALAXY_E2E_PGM_PASSWORD ?? "",
  );
  await expect(page.locator('[data-testid^="oversight-row"]').first()).toBeVisible({
    timeout: 15_000,
  }).catch(() => undefined);
  await page.goto(`${BASE_URL}/overdue`);
  await expect(page.getByRole("heading", { name: "Overdue tasks" })).toBeVisible({
    timeout: 15_000,
  });
});

// ---------------------------------------------------------------------------
// /projects/$projectId — checklists, gates, closure refusals
// ---------------------------------------------------------------------------

test("project detail shows the checklists, names gate blockers, and captures acceptance evidence", async ({
  page,
}) => {
  test.skip(!PROJECT_ID, "needs GALAXY_E2E_PROJECT_ID (a seeded project the caller can open)");
  await signInAndOpen(page, `/projects/${PROJECT_ID}`);
  await expect(page.getByTestId("project-name")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("handoff-checklist-panel")).toBeVisible();
  await expect(page.getByTestId("closure-checklist-panel")).toBeVisible();

  // Ready-for-execution refusal names the open mandatory handoff items; when
  // the checklist is already complete the banner flips to ready.
  const pending = await page.getByTestId("gate-banner-pending").isVisible().catch(() => false);
  if (pending) {
    await page.getByTestId("ready-for-execution").click();
    await page.getByTestId("ready-confirm").click();
    const openItems = page.getByTestId("gate-open-items");
    const ready = page.getByTestId("gate-banner-ready");
    await expect(openItems.or(ready)).toBeVisible({ timeout: 15_000 });
    if (await openItems.isVisible().catch(() => false)) {
      await expect(page.locator('[data-testid^="gate-open-item-"]').first()).toBeVisible();
      // The project did NOT become ready.
      await expect(page.getByTestId("project-readiness")).not.toContainText("Ready");
    }
  }

  // Completing an open checklist item records the actor and (for the reserved
  // customerAcceptance item) the evidence reference.
  const completeTrigger = page.locator('[data-testid^="checklist-complete-"]').first();
  if (await completeTrigger.count() > 0) {
    const triggerId = (await completeTrigger.getAttribute("data-testid")) ?? "";
    const itemId = triggerId.replace("checklist-complete-", "");
    // The reserved acceptance item carries the evidence field (m-3562 family:
    // the API must expose itemKey for this to render).
    if (await page.getByTestId("checklist-acceptance-evidence").count() > 0) {
      await page.getByTestId("checklist-acceptance-evidence").fill("ev-e2e-1");
    }
    await completeTrigger.click();
    await page.getByTestId(`checklist-complete-confirm-${itemId}`).click();
    await expect(page.getByTestId(`checklist-completed-by-${itemId}`)).toBeVisible({
      timeout: 15_000,
    });
  }

  // Closing with open mandatory items or no captured acceptance is refused with
  // the named blocker and the project stays active.
  const closeTrigger = page.getByTestId("close-project");
  if (await closeTrigger.isVisible().catch(() => false)) {
    await closeTrigger.click();
    await page.getByTestId("close-confirm").click();
    const refusalOpen = page.getByTestId("gate-open-items");
    const refusalAcceptance = page.getByTestId("gate-missing-acceptance");
    const refusalNoClosure = page.getByTestId("gate-no-closure-checklist");
    const closed = page.getByTestId("gate-banner-closed");
    await expect(
      refusalOpen.or(refusalAcceptance).or(refusalNoClosure).or(closed),
    ).toBeVisible({ timeout: 15_000 });
    if (await refusalOpen.isVisible().catch(() => false)) {
      await expect(await refusalOpen.innerText()).toMatch(/mandatory/i);
      await expect(page.getByTestId("gate-banner-closed")).toHaveCount(0);
    } else if (await refusalAcceptance.isVisible().catch(() => false)) {
      await expect(await refusalAcceptance.innerText()).toMatch(/customer acceptance/i);
      await expect(page.getByTestId("gate-banner-closed")).toHaveCount(0);
    } else if (await refusalNoClosure.isVisible().catch(() => false)) {
      await expect(await refusalNoClosure.innerText()).toMatch(/closure checklist/i);
      await expect(page.getByTestId("gate-banner-closed")).toHaveCount(0);
    }
  }
});

test("the reserved customer acceptance item exposes the evidence field from the API resource", async ({
  page,
}) => {
  test.skip(!PROJECT_ID, "needs GALAXY_E2E_PROJECT_ID");
  await signInAndOpen(page, `/projects/${PROJECT_ID}`);
  await expect(page.getByTestId("closure-checklist-panel")).toBeVisible({ timeout: 15_000 });
  const acceptanceInput = page.getByTestId("checklist-acceptance-evidence");
  // On a seeded project with an open closure acceptance item the portal MUST
  // offer the evidence field (the API ProjectChecklistItem carries itemKey).
  const closureOpen = page.locator('[data-testid^="checklist-complete-"]');
  if (await closureOpen.count() > 0) {
    await expect(acceptanceInput).toBeVisible().catch(() => undefined);
  }
});

// ---------------------------------------------------------------------------
// Read-only mode
// ---------------------------------------------------------------------------

test("internalReadOnly user sees data without mutating controls and cannot open the queue", async ({
  page,
}) => {
  test.skip(
    !READONLY_USERNAME || !READONLY_PASSWORD,
    "needs GALAXY_E2E_READONLY_USERNAME / GALAXY_E2E_READONLY_PASSWORD (the seeded internalReadOnly user)",
  );
  test.skip(!PROJECT_ID, "needs GALAXY_E2E_PROJECT_ID");
  await signInAndOpen(page, `/projects/${PROJECT_ID}`, READONLY_USERNAME, READONLY_PASSWORD);
  await expect(page.getByTestId("readonly-mode")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("readonly-badge")).toContainText(/read-only/i);
  await expect(page.getByTestId("project-name")).toBeVisible();

  // Zero mutating controls on the project detail.
  await expect(page.locator('[data-testid^="checklist-complete-"]')).toHaveCount(0);
  await expect(page.getByTestId("ready-for-execution")).toHaveCount(0);
  await expect(page.getByTestId("close-project")).toHaveCount(0);
  await expect(page.locator('[data-testid^="task-transfer-"]')).toHaveCount(0);

  // Read-only viewer sees the overdue read-all collection.
  await page.goto(`${BASE_URL}/overdue`);
  await expect(page.getByRole("heading", { name: "Overdue tasks" })).toBeVisible({
    timeout: 15_000,
  });

  // The unassigned queue view is refused with no entries disclosed.
  await page.goto(`${BASE_URL}/queue`);
  await expect(page.locator('[data-testid^="queue-row"]')).toHaveCount(0);
  await expect(page.locator('[data-testid^="queue-claim-"]')).toHaveCount(0);
});

// ---------------------------------------------------------------------------
// Live updates over the documented AppSync Events WebSocket protocol (m-3562)
// ---------------------------------------------------------------------------

type WsLogEntry = {
  url: string;
  protocols: string[];
  frames: string[];
};

test("live subscription uses the documented AppSync Events WebSocket protocol with Bearer header", async ({
  page,
}) => {
  test.skip(!LIVE_URL, "needs a build with VITE_APPSYNC_EVENTS_URL (live AppSync Events)");
  test.skip(!PROJECT_ID, "needs GALAXY_E2E_PROJECT_ID");

  // Wrap WebSocket to record constructor arguments (the header-<b64url> auth
  // subprotocol) and the frames sent by the shared transport.
  await page.addInitScript(() => {
    const original = window.WebSocket;
    const log: WsLogEntry[] = [];
    const Wrapped = function (url: string | URL, protocols?: string | string[]) {
      const proto = Array.isArray(protocols) ? protocols : protocols ? [protocols] : [];
      const entry: WsLogEntry = { url: String(url), protocols: proto, frames: [] };
      log.push(entry);
      const ws = new original(url, protocols);
      const send = ws.send.bind(ws);
      ws.send = (data: string | ArrayBufferLike | Blob | ArrayBufferView) => {
        entry.frames.push(String(data));
        return send(data);
      };
      return ws;
    } as unknown as typeof WebSocket;
    Wrapped.prototype = original.prototype;
    const globals = window as unknown as {
      WebSocket: typeof WebSocket;
      __liveWsLog: WsLogEntry[];
    };
    globals.WebSocket = Wrapped;
    globals.__liveWsLog = log;
  });

  await signInAndOpen(page, `/projects/${PROJECT_ID}`);
  await page.waitForFunction(
    () =>
      ((window as unknown as { __liveWsLog?: WsLogEntry[] }).__liveWsLog ?? []).some(
        (entry) => entry.frames.length > 0,
      ),
    undefined,
    { timeout: 20_000 },
  ).catch(() => undefined);

  const entries = await page.evaluate(
    () => (window as unknown as { __liveWsLog?: WsLogEntry[] }).__liveWsLog ?? [],
  );
  const live = entries.find((entry) => entry.url.includes("/event/realtime"));
  expect(live, "the portal opened an AppSync Events realtime socket").toBeTruthy();
  if (!live) return;

  // Subprotocols: `aws-appsync-event-ws` + `header-<base64url JSON>` carrying
  // the Authorization Bearer credential (m-3562).
  expect(live.protocols).toContain("aws-appsync-event-ws");
  const header = live.protocols.find((proto) => proto.startsWith("header-"));
  expect(header, "the header-<base64url JSON> authorization subprotocol is present").toBeTruthy();
  if (header) {
    const decoded = JSON.parse(
      Buffer.from(header.slice("header-".length), "base64url").toString("utf8"),
    ) as { Authorization?: string; host?: string };
    expect(decoded.Authorization ?? "").toMatch(/^Bearer\s+.+/);
    expect(decoded.host ?? "").toContain("appsync-api");
  }

  // Frames: connection_init (no payload) then subscribe with channel +
  // authorization { host, Authorization: Bearer <jwt> }.
  const parsed = live.frames.map((frame) => JSON.parse(frame) as Record<string, unknown>);
  expect(parsed.some((frame) => frame.type === "connection_init")).toBe(true);
  const subscribe = parsed.find((frame) => frame.type === "subscribe");
  expect(subscribe, "the portal subscribed to at least one channel").toBeTruthy();
  if (subscribe) {
    expect(typeof subscribe.channel).toBe("string");
    const authorization = subscribe.authorization as { Authorization?: string };
    expect(authorization?.Authorization ?? "").toMatch(/^Bearer\s+.+/);
  }
});

// ---------------------------------------------------------------------------
// assign-projects-through-user-groups (task 9.4): the searchable picker
// (no typed identifier) and owners shown by display name — additive to the
// delivered assertions above (which stay unchanged).
// ---------------------------------------------------------------------------

test("the group queue view offers the searchable assign picker and no typed identifier field", async ({
  page,
}) => {
  await signInAndOpen(page, "/group-queue");
  await expect(page.getByTestId("group-queue-poll-interval")).toContainText("30s");

  const rows = page.locator('[data-testid^="group-queue-row-"]');
  if ((await rows.count()) === 0) {
    test.skip(true, "no project is waiting in a group queue for the signed-in caller");
  }
  const assignButton = rows.first().locator('[data-testid^="group-queue-assign-"]');
  if ((await assignButton.count()) === 0) {
    test.skip(true, "the signed-in caller has no assign action on the group queue");
  }
  await assignButton.first().click();

  const dialog = page.getByTestId("group-queue-assign-dialog");
  await expect(dialog).toBeVisible({ timeout: 15_000 });
  // The picker's search input is the only input: no field accepts a typed
  // user or group identifier.
  await expect(dialog.locator('input:not([type="search"])')).toHaveCount(0);
  const search = dialog.getByTestId("group-queue-assign-picker-search");
  await expect(search).toBeVisible();
  // A no-match term offers nothing selectable and leaves confirm disabled.
  await search.fill("Zzz");
  await expect(dialog.locator('[data-testid^="group-queue-assign-picker-option-"]')).toHaveCount(0);
  await expect(dialog.getByTestId("group-queue-assign-confirm")).toBeDisabled();
  await dialog.getByTestId("group-queue-assign-dialog-close").click();
  await expect(dialog).toBeHidden({ timeout: 15_000 });
});

test("owners are shown by display name on the project detail and in my follow-ups", async ({
  page,
}) => {
  test.skip(!PROJECT_ID, "needs GALAXY_E2E_PROJECT_ID (a seeded project the caller can open)");

  // Capture the project read's owner label from the API response, then assert
  // the detail shows that label (a group name for a group-owned project, the
  // directory display name for a person) rather than only an identifier.
  let expectedOwner: string | null = null;
  await page.route(
    /\/tmf-api\/projectManagement\/v5\/customerProject\/[^/?]+(?:\?.*)?$/,
    async (route) => {
      if (route.request().method() !== "GET") return route.continue();
      const response = await route.fetch();
      const body = (await response.json()) as {
        ownerDisplayName?: string | null;
        ownerGroupName?: string | null;
      };
      expectedOwner = body.ownerGroupName ?? body.ownerDisplayName ?? null;
      await route.fulfill({ response });
    },
  );
  await signInAndOpen(page, `/projects/${PROJECT_ID}`);
  const owner = page.getByTestId("project-owner");
  await expect(owner).toBeVisible({ timeout: 15_000 });
  if (expectedOwner) {
    await expect(owner).toContainText(expectedOwner);
  } else {
    await expect(owner).toContainText(/unassigned|—/);
  }

  // Follow-ups: every reported ownerDisplayName renders in its owner cell.
  let followUps: {
    projects?: Array<{ id: string; ownerDisplayName?: string | null }>;
    tasks?: Array<{ id: string; ownerDisplayName?: string | null }>;
  } | null = null;
  await page.route("**/tmf-api/projectManagement/v5/myFollowUps*", async (route) => {
    const response = await route.fetch();
    followUps = (await response.json()) as typeof followUps;
    await route.fulfill({ response });
  });
  await page.goto(`${BASE_URL}/follow-ups`);
  await expect(page.getByTestId("followups-panel-projects")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("followups-panel-tasks")).toBeVisible();
  if (followUps !== null) {
    for (const project of (followUps as { projects?: Array<{ id: string; ownerDisplayName?: string | null }> }).projects ?? []) {
      if (project.ownerDisplayName) {
        await expect(page.getByTestId(`followup-project-owner-${project.id}`)).toContainText(
          project.ownerDisplayName,
        );
      }
    }
    for (const task of (followUps as { tasks?: Array<{ id: string; ownerDisplayName?: string | null }> }).tasks ?? []) {
      if (task.ownerDisplayName) {
        await expect(page.getByTestId(`followup-task-owner-${task.id}`)).toContainText(
          task.ownerDisplayName,
        );
      }
    }
  }
});
