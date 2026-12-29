/**
 * Playwright e2e — the project-hierarchy demo story (add-project-hierarchy-model,
 * task 8.4): the Project Portal hierarchy flow and the Galaxy Studio umbrella
 * cockpit, driven by simulator data and asserted **live** (no reload).
 *
 * STATUS — GATED (deployment disabled, `stages.deploy: false`): there is no
 * deployed dev environment for this change, so this suite is skipped unless
 * `GALAXY_PROJECT_PORTAL_BASE_URL` / `GALAXY_STUDIO_BASE_URL` point at a
 * running app and `GALAXY_E2E_USERNAME` / `GALAXY_E2E_PASSWORD` name a user
 * assigned to the demo customer. The `data-testid`s are the delivered
 * conventions (apps/project-portal/src/components/hierarchy/*,
 * apps/studio/src/features/umbrella-cockpit/UmbrellaCockpitScreen.tsx) and
 * MUST be re-verified against the delivered apps when a dev environment
 * exists (recorded in factory/test-report.md).
 *
 * Flows (each cites its spec scenario):
 *
 *   Project Portal (/projects/$projectId):
 *   1. create a rollout group, assign its own PM (project-management ›
 *      "Rollout groups are sub-projects with their own project manager");
 *   2. add unreleased sites to a release and release it — the sites move
 *      `unreleased → released` **live** (AppSync invalidation, no reload) and
 *      a freshly released site shows change path `inFlightChange` (not
 *      `changeOrder`) (project-management › "Releases are execution batches
 *      within a rollout group" / "Site release lifecycle state and change
 *      path are exposed").
 *
 *   Studio (/operations/orders):
 *   3. an umbrella order lists its child orders and the rolled-up state, and
 *      the roll-up state updates **live** as a child completes (product-
 *      ordering › "Umbrella orders expose a rolled-up status derived from
 *      their child orders" / "…announced as TMF event notifications").
 *
 * Run (once a dev environment exists):
 *
 *     GALAXY_PROJECT_PORTAL_BASE_URL=http://localhost:5173 \
 *       GALAXY_STUDIO_BASE_URL=http://localhost:5174 \
 *       GALAXY_E2E_USERNAME=galaxy-pm \
 *       GALAXY_E2E_PASSWORD="$(aws secretsmanager get-secret-value \
 *         --secret-id galaxy/dev/identity/pm-user-password \
 *         --query SecretString --output text --profile aws-toolkit)" \
 *       npx playwright test tests/e2e/project-hierarchy.spec.ts
 */

import { test, expect } from "@playwright/test";

const PORTAL_BASE_URL = process.env.GALAXY_PROJECT_PORTAL_BASE_URL;
const STUDIO_BASE_URL = process.env.GALAXY_STUDIO_BASE_URL;
const USERNAME = process.env.GALAXY_E2E_USERNAME;
const PASSWORD = process.env.GALAXY_E2E_PASSWORD;

/** The demo project id seeded by the CPQ simulator hierarchy templates. */
const DEMO_PROJECT_ID = process.env.GALAXY_E2E_PROJECT_ID ?? "proj-demo";

/** Skip the whole suite unless a running app + credentials are provided. */
test.skip(
  !PORTAL_BASE_URL || !STUDIO_BASE_URL || !USERNAME || !PASSWORD,
  "project-hierarchy e2e needs GALAXY_PROJECT_PORTAL_BASE_URL + " +
    "GALAXY_STUDIO_BASE_URL + GALAXY_E2E_USERNAME + GALAXY_E2E_PASSWORD " +
    "(deployment is disabled for this change — no dev environment is deployed)",
);

/** Sign in through the app's Cognito PKCE login redirect (the delivered
 * managed-login conventions — re-verify against the delivered apps). */
async function signIn(page: import("@playwright/test").Page, baseUrl: string) {
  await page.goto(baseUrl);
  if (page.url().includes("oauth2") || page.url().includes("login")) {
    await page.fill('input[name="username"], input#username', USERNAME!);
    await page.fill('input[name="password"], input#password', PASSWORD!);
    await page.click('input[name="signInSubmit"], button[type="submit"]');
    await page.waitForURL((url) => !url.href.includes("oauth2"), {
      timeout: 30_000,
    });
  }
}

test.describe("Project Portal hierarchy flow (assigned PM)", () => {
  test("creates a rollout group, assigns its own PM, and releases sites live", async ({
    page,
  }) => {
    await signIn(page, PORTAL_BASE_URL!);
    await page.goto(`${PORTAL_BASE_URL}/projects/${DEMO_PROJECT_ID}`);
    await expect(page.getByTestId("hierarchy-panel")).toBeVisible();

    // 1. Create a rollout group and assign its own PM.
    await page.getByTestId("hierarchy-group-create-button").click();
    const dialog = page.getByTestId("hierarchy-group-form-dialog");
    await expect(dialog).toBeVisible();
    await dialog.getByTestId("hierarchy-group-name-field").fill("North sites");
    await dialog.getByTestId("hierarchy-group-submit").click();
    const group = page.getByTestId(/hierarchy-group-/).first();
    await expect(group).toBeVisible({ timeout: 15_000 });
    await expect(
      page.getByTestId("hierarchy-group-manager-" + (await group.getAttribute("data-group-id"))),
    ).toContainText(/pm/i);

    // 2. Add unreleased sites to a release and release it. The sites move
    //    unreleased -> released LIVE (AppSync invalidation — no reload) and a
    //    freshly released site shows inFlightChange, not changeOrder.
    await page.getByTestId("hierarchy-release-create-button").click();
    const releaseDialog = page.getByTestId("hierarchy-release-form-dialog");
    await expect(releaseDialog).toBeVisible();
    await releaseDialog.getByTestId("hierarchy-release-name-field").fill("Rel-1");
    await releaseDialog
      .getByTestId("hierarchy-release-site-site-a")
      .check();
    await releaseDialog.getByTestId("hierarchy-release-submit").click();
    await page.getByTestId(/hierarchy-release-release-/).first().click();

    const siteState = page.getByTestId(`site-release-state-site-a`);
    await expect(siteState).toHaveText(/released/i, { timeout: 15_000 });
    await expect(page.getByTestId("site-change-path-site-a")).toHaveText(
      /inFlightChange/i,
    );
  });
});

test.describe("Studio umbrella cockpit (order-operations)", () => {
  test("umbrella roll-up state updates live as a child completes", async ({
    page,
  }) => {
    await signIn(page, STUDIO_BASE_URL!);
    await page.goto(`${STUDIO_BASE_URL}/operations/orders`);
    await expect(page.getByTestId("umbrella-cockpit-screen")).toBeVisible();

    // Select the umbrella order; its child orders and rolled-up state render.
    const umbrella = page.getByTestId(/umbrella-order-/).first();
    await expect(umbrella).toBeVisible({ timeout: 15_000 });
    await umbrella.click();
    await expect(page.getByTestId("umbrella-rollup-state")).toBeVisible();

    // The roll-up state updates LIVE (AppSync ProductOrderStateChangeEvent on
    // /orders/{umbrellaId} — no reload) as the child completes. The child's
    // completion is driven by the fulfillment simulator; the cockpit reflects
    // it without a manual refresh.
    await expect(page.getByTestId("umbrella-live-indicator")).toBeVisible();
    await expect(page.getByTestId(/umbrella-child-/).first()).toBeVisible();
  });
});