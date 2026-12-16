/**
 * Playwright e2e — the reference-data demo story on the Galaxy Studio
 * reference-data screen (add-reference-data-management, task 6.3).
 *
 * The four scenarios of the "New reference data values take effect
 * immediately without a code release" requirement (both spec deltas):
 *
 *   1. an order-operations user creates reason code `SITE_ACCESS_DENIED`
 *      from the UI — it appears in the list immediately and is returned by
 *      the API collection filtered by `type=reasonCode`, with no deploy;
 *   2. a name of `Generic` surfaces the SERVER's TMF 400 message in the
 *      form's error banner and creates nothing (no client-side rule);
 *   3. retire through the UI → the entry leaves the `status=active` filter
 *      and stays in the unfiltered list with status `retired`;
 *   4. the component toggle switches the type set (product-catalog:
 *      vendor/accessProvider/reasonCode; service-catalog:
 *      milestoneCode/jeopardyCode).
 *
 * STATUS — PENDING FRONTEND (tasks 4.1/4.2): `apps/studio` does not exist
 * yet, so this suite is GATED: it skips unless `GALAXY_STUDIO_BASE_URL`
 * points at a running Studio (local `npm run dev` or the dev deploy) and
 * `GALAXY_E2E_USERNAME`/`GALAXY_E2E_PASSWORD` name an order-operations user
 * (no order-operations demo user is seeded today — the identity stack seeds
 * only the role row; the deploy stage must provide one, as the task 8.2
 * smoke requires). The `data-testid`s are the design › UI pinned
 * conventions; the login form field names and the dialog internals follow
 * the identity-signin spec's Cognito managed-login conventions and MUST be
 * re-verified against the delivered Studio app (recorded in
 * factory/test-report.md).
 *
 * Run (once Studio exists):
 *
 *     GALAXY_STUDIO_BASE_URL=http://localhost:5173 \
 *       GALAXY_E2E_USERNAME=galaxy-order-ops \
 *       GALAXY_E2E_PASSWORD="$(aws secretsmanager get-secret-value \
 *         --secret-id galaxy/dev/identity/order-ops-user-password \
 *         --query SecretString --output text --profile aws-toolkit)" \
 *       npx playwright test tests/e2e/reference-data.spec.ts
 */

import { test, expect } from "@playwright/test";

const BASE_URL = process.env.GALAXY_STUDIO_BASE_URL;
const USERNAME = process.env.GALAXY_E2E_USERNAME;
const PASSWORD = process.env.GALAXY_E2E_PASSWORD;

/** The route pinned by design › UI. */
const SCREEN_PATH = "/operations/reference-data";

/** Skip the whole suite unless a running Studio + credentials are provided. */
test.skip(
  !BASE_URL || !USERNAME || !PASSWORD,
  "reference-data e2e needs GALAXY_STUDIO_BASE_URL + GALAXY_E2E_USERNAME + " +
    "GALAXY_E2E_PASSWORD (apps/studio lands with tasks 4.1/4.2; no " +
    "order-operations demo user is seeded yet)",
);

/** Sign in through the app's Cognito PKCE login redirect, then land on the
 * reference-data screen. The hosted-UI field names follow the Cognito
 * managed login page (the identity-signin spec's convention) — re-verify
 * against the delivered app. */
async function signInAndOpen(page: import("@playwright/test").Page) {
  await page.goto(`${BASE_URL}${SCREEN_PATH}`);
  // The auth guard redirects unauthenticated visits to the Cognito hosted UI.
  if (page.url().includes("oauth2") || page.url().includes("login")) {
    await page.fill('input[name="username"], input#username', USERNAME!);
    await page.fill('input[name="password"], input#password', PASSWORD!);
    await page.click('input[name="signInSubmit"], button[type="submit"]');
    await page.waitForURL((url) => !url.href.includes("oauth2"), { timeout: 30_000 });
    await page.goto(`${BASE_URL}${SCREEN_PATH}`);
  }
  await expect(page.getByTestId("reference-data-screen")).toBeVisible();
}

test.describe("reference-data screen (order-operations)", () => {
  test("creates a reason code from the UI with no code release", async ({ page }) => {
    await signInAndOpen(page);

    // Product-catalog scope is the default; the type set includes reasonCode.
    await page.getByTestId("reference-data-create-button").click();
    const dialog = page.getByTestId("reference-data-form-dialog");
    await expect(dialog).toBeVisible();
    await dialog.getByTestId("reference-data-field-type").selectOption("reasonCode");
    await dialog.getByTestId("reference-data-field-code").fill("SITE_ACCESS_DENIED");
    await dialog
      .getByTestId("reference-data-field-name")
      .fill("Site access denied at the customer premises");
    await dialog.getByTestId("reference-data-submit").click();

    // The entry appears in the list immediately (no deploy, no polling —
    // TanStack Query invalidation after the mutation).
    const row = page.getByTestId("reference-data-row-SITE_ACCESS_DENIED");
    await expect(row).toBeVisible({ timeout: 15_000 });
    await expect(
      page.getByTestId("reference-data-status-SITE_ACCESS_DENIED"),
    ).toContainText(/active/i);
  });

  test("surfaces the server's catch-all rejection in the error banner", async ({
    page,
  }) => {
    await signInAndOpen(page);

    await page.getByTestId("reference-data-create-button").click();
    const dialog = page.getByTestId("reference-data-form-dialog");
    await expect(dialog).toBeVisible();
    await dialog.getByTestId("reference-data-field-type").selectOption("vendor");
    await dialog.getByTestId("reference-data-field-code").fill("ACME-FIBER");
    // The catch-all value — the SERVER rejects it (TMF 400 naming Generic);
    // the UI renders the server message, never a client-side rule.
    await dialog.getByTestId("reference-data-field-name").fill("Generic");
    await dialog.getByTestId("reference-data-submit").click();

    const banner = page.getByTestId("reference-data-error-banner");
    await expect(banner).toBeVisible({ timeout: 15_000 });
    await expect(banner).toContainText(/Generic/i);
    // Nothing was created: the list does not gain the entry.
    await expect(
      page.getByTestId("reference-data-row-ACME-FIBER"),
    ).toHaveCount(0);
  });

  test("retires an entry through the UI — excluded from the active view", async ({
    page,
  }) => {
    await signInAndOpen(page);

    // Seed an entry through the API-free path: create it in the UI first.
    await page.getByTestId("reference-data-create-button").click();
    const dialog = page.getByTestId("reference-data-form-dialog");
    await dialog.getByTestId("reference-data-field-type").selectOption("reasonCode");
    await dialog.getByTestId("reference-data-field-code").fill("PERMIT_PENDING");
    await dialog.getByTestId("reference-data-field-name").fill("Permit pending");
    await dialog.getByTestId("reference-data-submit").click();
    await expect(page.getByTestId("reference-data-row-PERMIT_PENDING")).toBeVisible({
      timeout: 15_000,
    });

    // Retire through the confirmation dialog (irreversibility wording).
    await page.getByTestId("reference-data-retire-PERMIT_PENDING").click();
    await page.getByTestId("reference-data-confirm-retire").click();
    await expect(
      page.getByTestId("reference-data-status-PERMIT_PENDING"),
    ).toContainText(/retired/i, { timeout: 15_000 });

    // The active-only view no longer returns it; the unfiltered list does.
    // (The screen's status filter is the observable surface of the API's
    // `status=active` filter — the API legs are pinned in the contract and
    // integration suites.)
    const statusFilter = page.getByTestId("reference-data-status-filter");
    await statusFilter.selectOption("active");
    await expect(page.getByTestId("reference-data-row-PERMIT_PENDING")).toHaveCount(0);
    await statusFilter.selectOption("");
    await expect(page.getByTestId("reference-data-row-PERMIT_PENDING")).toBeVisible();
  });

  test("the component toggle switches the type set", async ({ page }) => {
    await signInAndOpen(page);

    // Product-catalog scope (default): reasonCode is offered.
    await page.getByTestId("reference-data-create-button").click();
    let typeSelect = page
      .getByTestId("reference-data-form-dialog")
      .getByTestId("reference-data-field-type");
    await expect(typeSelect).toBeVisible();
    await expect(typeSelect.locator('option[value="reasonCode"]')).toHaveCount(1);
    await page.keyboard.press("Escape");

    // Switch to the service-catalog scope: milestoneCode/jeopardyCode.
    await page.getByTestId("reference-data-component-toggle").click();
    await page.getByTestId("reference-data-component-service").click();
    await page.getByTestId("reference-data-create-button").click();
    typeSelect = page
      .getByTestId("reference-data-form-dialog")
      .getByTestId("reference-data-field-type");
    await expect(typeSelect).toBeVisible();
    await expect(typeSelect.locator('option[value="jeopardyCode"]')).toHaveCount(1);
    await expect(typeSelect.locator('option[value="reasonCode"]')).toHaveCount(0);
  });
});