/**
 * Playwright e2e — Project Portal project status view critical flow
 * (add-vertical-slice-ui task 4.3; design › Test design hooks › Playwright e2e;
 * project-portal spec requirements: status from scoped projections, explicit
 * empty/failed/refused loads, live/no-live updates).
 *
 * The suite is GATED like `project-portal-documents-notes.spec.ts`: it skips
 * unless `GALAXY_PORTAL_BASE_URL` points at a running portal (local
 * `npm run dev` or the dev deploy), `GALAXY_E2E_USERNAME` /
 * `GALAXY_E2E_PASSWORD` name a signed-in project manager (e.g. `galaxy-pm`)
 * and `GALAXY_E2E_PROJECT_ID` names a project the caller is assigned to.
 *
 * The no-live leg is the spec-defined dev/demo path (ADR-0034 / m-2843): with
 * `VITE_APPSYNC_EVENTS_URL` unset no socket opens, `live-stale-banner` renders
 * from first load with `data-reason="not-configured"`, and projections are
 * re-read at most every 30 s. The live leg is skipped unless
 * `VITE_APPSYNC_EVENTS_URL` is configured for the build under test.
 *
 * The `data-testid`s are the design's pinned tables and the delivered view.
 * The Cognito hosted-UI form field names follow the identity-signin spec's
 * managed-login conventions and must be re-verified against the deployed app.
 *
 * Run:
 *
 *     GALAXY_PORTAL_BASE_URL=http://localhost:5173 \
 *       GALAXY_E2E_USERNAME=galaxy-pm \
 *       GALAXY_E2E_PASSWORD="$(aws secretsmanager get-secret-value \
 *         --secret-id galaxy/dev/identity/pm-user-password \
 *         --query SecretString --output text --profile aws-toolkit --region us-east-2)" \
 *       GALAXY_E2E_PROJECT_ID=<customer-a project id> \
 *       npx playwright test tests/e2e/portal-project-status.spec.ts
 */

import { test, expect, type Page } from "@playwright/test";

const BASE_URL = process.env.GALAXY_PORTAL_BASE_URL;
const USERNAME = process.env.GALAXY_E2E_USERNAME;
const PASSWORD = process.env.GALAXY_E2E_PASSWORD;
const PROJECT_ID = process.env.GALAXY_E2E_PROJECT_ID ?? "";

/** Set when the Portal build under test carries a live AppSync Events endpoint. */
const LIVE_URL = process.env.VITE_APPSYNC_EVENTS_URL ?? "";

/** Skip the whole suite unless a running portal + credentials + a project id are provided. */
test.skip(
  !BASE_URL || !USERNAME || !PASSWORD || !PROJECT_ID,
  "Portal project-status e2e needs GALAXY_PORTAL_BASE_URL + GALAXY_E2E_USERNAME + " +
    "GALAXY_E2E_PASSWORD + GALAXY_E2E_PROJECT_ID",
);

/**
 * Sign in through the app's Cognito PKCE login redirect. The hosted-UI field
 * names follow the Cognito managed login page (the identity-signin spec's
 * convention) — re-verify against the deployed app.
 */
async function signIn(page: Page) {
  await page.goto(`${BASE_URL}/`);
  // The session gate redirects unauthenticated visits to the Cognito hosted
  // UI, or shows the sign-in screen first — click through it.
  const signInButton = page.getByTestId("sign-in");
  if (await signInButton.isVisible().catch(() => false)) {
    await signInButton.click();
  }
  if (page.url().includes("oauth2") || page.url().includes("login")) {
    await page.fill('input[name="username"], input#username', USERNAME!);
    await page.fill('input[name="password"], input#password', PASSWORD!);
    await page.click('input[name="signInSubmit"], button[type="submit"]');
    await page.waitForURL((url) => !url.href.includes("oauth2"), { timeout: 30_000 });
  }
  await expect(
    page.getByTestId("portal-shell").or(page.getByTestId("readonly-mode")),
  ).toBeVisible({ timeout: 30_000 });
}

/** Open the project detail view, follow the pinned status link, and assert the route. */
async function openProjectStatus(page: Page) {
  await page.goto(`${BASE_URL}/projects/${PROJECT_ID}`);
  const statusLink = page.getByTestId("project-status-link");
  await expect(statusLink).toBeVisible({ timeout: 30_000 });
  await statusLink.click();
  await expect(page.getByTestId("project-status-view")).toBeVisible({ timeout: 30_000 });
  expect(new URL(page.url()).pathname).toBe(`/projects/${PROJECT_ID}/status`);
}

/** Assert sites, services and milestones rendered from the project projections. */
async function expectProjectContent(page: Page) {
  await expect(page.getByTestId("project-sites-section")).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId("project-milestones-section")).toBeVisible();

  const siteRows = page.locator('[data-testid^="project-site-row-"]');
  await expect(siteRows.first()).toBeVisible({ timeout: 30_000 });
  await expect(page.locator('[data-testid^="project-site-service-"]').first()).toBeVisible();

  const milestoneRows = page.locator('[data-testid^="project-milestone-row-"]');
  await expect(milestoneRows.first()).toBeVisible({ timeout: 30_000 });
  await expect(
    page.locator('[data-testid^="project-milestone-jeopardy-"]').first(),
  ).toBeVisible();
}

test.describe("Project Portal project status (no-live leg)", () => {
  test("follows project-status-link and renders sites, services and milestones with the stale banner", async ({
    page,
  }) => {
    test.skip(
      Boolean(LIVE_URL),
      "VITE_APPSYNC_EVENTS_URL is configured — the no-live assertions do not apply",
    );

    await signIn(page);
    await openProjectStatus(page);

    // No endpoint configured: the stale banner shows from the first load and
    // the view relies on the ≤ 30 s projection re-read.
    const banner = page.getByTestId("live-stale-banner");
    await expect(banner).toBeVisible({ timeout: 30_000 });
    await expect(banner).toHaveAttribute("data-reason", "not-configured");
    await expect(banner).toContainText(/30 seconds/i);
    await expect(page.getByTestId("live-indicator")).toHaveAttribute("data-state", "disconnected");

    await expectProjectContent(page);
  });
});

test.describe("Project Portal project status (live leg)", () => {
  test("the live indicator connects and the project projections render", async ({ page }) => {
    test.skip(
      !LIVE_URL,
      "VITE_APPSYNC_EVENTS_URL is not configured — the live leg is skipped (the no-live leg is asserted above)",
    );

    await signIn(page);
    await openProjectStatus(page);

    await expect(page.getByTestId("live-indicator")).toHaveAttribute(
      "data-state",
      "connected",
      { timeout: 30_000 },
    );
    await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);
    await expectProjectContent(page);
  });
});
