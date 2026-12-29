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
 * TESTID CONVENTION (design › UI, m-1962 / m-2602): the design pins
 * `reference-data-row-{id}`, `reference-data-status-{id}`,
 * `reference-data-edit-{id}` and `reference-data-retire-{id}` on the TMF
 * resource id (UUID) — never on the entry code. Code is NOT a safe row key:
 * the spec accepts the same code under another type. The delivered Studio
 * screen adds an additive `reference-data-code-{code}` hook on the code cell;
 * this spec resolves each row deterministically from that hook (narrowed by
 * the Type cell) to its entry id, then asserts the id-keyed testids.
 *
 * STATUS — GATED ON DEPLOY: `apps/studio` now exists (tasks 4.1/4.2 landed),
 * but the suite still skips unless `GALAXY_STUDIO_BASE_URL` points at a
 * running Studio (local `npm run dev` or the dev deploy) and
 * `GALAXY_E2E_USERNAME`/`GALAXY_E2E_PASSWORD` name an order-operations user
 * (task 8.2 must seed one — the identity stack seeds only the role row).
 * The Cognito hosted-UI login field names are the identity-signin spec's
 * convention and must be re-verified against the deployed user pool when the
 * gated run happens.
 *
 * Run (once the dev deploy + order-operations user exist):
 *
 *     GALAXY_STUDIO_BASE_URL=http://localhost:5173 \
 *       GALAXY_E2E_USERNAME=galaxy-order-ops \
 *       GALAXY_E2E_PASSWORD="$(aws secretsmanager get-secret-value \
 *         --secret-id galaxy/dev/identity/order-ops-user-password \
 *         --query SecretString --output text --profile aws-toolkit)" \
 *       npx playwright test tests/e2e/reference-data.spec.ts
 */

import { test, expect, type Page } from "@playwright/test";

const BASE_URL = process.env.GALAXY_STUDIO_BASE_URL;
const USERNAME = process.env.GALAXY_E2E_USERNAME;
const PASSWORD = process.env.GALAXY_E2E_PASSWORD;

/** The route pinned by design › UI. */
const SCREEN_PATH = "/operations/reference-data";

/** Skip the whole suite unless a running Studio + credentials are provided. */
test.skip(
  !BASE_URL || !USERNAME || !PASSWORD,
  "reference-data e2e needs GALAXY_STUDIO_BASE_URL + GALAXY_E2E_USERNAME + " +
    "GALAXY_E2E_PASSWORD against a deployed Studio with a seeded " +
    "order-operations user (task 8.2)",
);

/** Sign in through the app's Cognito PKCE login redirect, then land on the
 * reference-data screen. The hosted-UI field names follow the Cognito
 * managed login page (the identity-signin spec's convention) — re-verify
 * against the deployed user pool. */
async function signInAndOpen(page: Page) {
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

function escapeRegex(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Resolve the TMF entry id for a (type, code) pair from the rendered list.
 *
 * The design pins row/status/edit/retire testids on the entry id (UUID); the
 * additive `reference-data-code-{code}` cell hook is the human-readable
 * handle. Because the same code may exist under another type, the row is
 * narrowed by its Type cell too. Exactly one row must match (codes are unique
 * within a type), and the id is read from the row's own `data-testid`.
 */
async function resolveEntryId(page: Page, type: string, code: string): Promise<string> {
  const matchingRows = page
    .locator('tr[data-testid^="reference-data-row-"]')
    .filter({ has: page.locator(`[data-testid="reference-data-code-${code}"]`) })
    .filter({
      has: page.locator('td[data-testid^="reference-data-col-type-"]', {
        hasText: new RegExp(`^${escapeRegex(type)}$`),
      }),
    });
  await expect(matchingRows).toHaveCount(1, { timeout: 15_000 });
  const rowTestId = await matchingRows.first().getAttribute("data-testid");
  const prefix = "reference-data-row-";
  if (!rowTestId || !rowTestId.startsWith(prefix)) {
    throw new Error(`unexpected row test id: ${rowTestId ?? "<none>"}`);
  }
  return rowTestId.slice(prefix.length);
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

    // Resolve the created row from the code cell hook to its entry id, then
    // assert the design's id-keyed row/status testids.
    const entryId = await resolveEntryId(page, "reasonCode", "SITE_ACCESS_DENIED");
    const row = page.getByTestId(`reference-data-row-${entryId}`);
    await expect(row).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId(`reference-data-status-${entryId}`)).toContainText(
      /active/i,
    );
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
    // Nothing was created: no row carries the ACME-FIBER code cell.
    await expect(page.getByTestId("reference-data-code-ACME-FIBER")).toHaveCount(0);
  });

  test("retires an entry through the UI — excluded from the active view", async ({
    page,
  }) => {
    await signInAndOpen(page);

    // Create the entry through the UI first (no seed data).
    await page.getByTestId("reference-data-create-button").click();
    const dialog = page.getByTestId("reference-data-form-dialog");
    await dialog.getByTestId("reference-data-field-type").selectOption("reasonCode");
    await dialog.getByTestId("reference-data-field-code").fill("PERMIT_PENDING");
    await dialog.getByTestId("reference-data-field-name").fill("Permit pending");
    await dialog.getByTestId("reference-data-submit").click();

    const entryId = await resolveEntryId(page, "reasonCode", "PERMIT_PENDING");
    await expect(page.getByTestId(`reference-data-row-${entryId}`)).toBeVisible({
      timeout: 15_000,
    });

    // Retire through the confirmation dialog (irreversibility wording).
    await page.getByTestId(`reference-data-retire-${entryId}`).click();
    await page.getByTestId("reference-data-confirm-retire").click();
    await expect(page.getByTestId(`reference-data-status-${entryId}`)).toContainText(
      /retired/i,
      { timeout: 15_000 },
    );

    // The active-only view no longer returns it; the unfiltered list does.
    // (The screen's status filter is the observable surface of the API's
    // `status=active` filter — the API legs are pinned in the contract and
    // integration suites.)
    const statusFilter = page.getByTestId("reference-data-status-filter");
    await statusFilter.selectOption("active");
    await expect(page.getByTestId(`reference-data-row-${entryId}`)).toHaveCount(0);
    await statusFilter.selectOption("");
    await expect(page.getByTestId(`reference-data-row-${entryId}`)).toBeVisible();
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
