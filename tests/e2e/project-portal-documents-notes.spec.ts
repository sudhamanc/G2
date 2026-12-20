/**
 * Playwright e2e — the Project Portal documents & notes flows of
 * add-project-documents-and-notes (task 8.4), driven through the design › UI
 * `data-testid` hooks.
 *
 * The four project-portal spec requirements:
 *
 *   1. "Documents are uploaded, typed and versioned in the portal" — the
 *      upload-dialog legs: an intent 400 shows the server's TMF message with
 *      the reason code as its own test hook and lists NOTHING; a PUT failure
 *      surfaces "upload failed — please retry"; a successful confirm closes
 *      the dialog and bumps the version badge;
 *   2. "Document versions and downloads are visible in the portal" — the
 *      version-history drawer (oldest first, current marked) and the
 *      previous-version download (the presigned GET is intercepted);
 *   3. "Required-document gaps are shown per project and site" — the gap
 *      indicator's `data-state` assertions (icon + label, never color alone);
 *   4. "Notes are addable and visible per project, site and order" — the
 *      notes panel add/list/delete and the live update to a second viewer
 *      (the AppSync bridge path) without a page reload;
 *   plus the access-refused state on direct navigation to another customer's
 *   document id (the scoping requirement).
 *
 * STATUS — GATED (the reference-data.spec.ts pattern): the portal talks to
 * the deployed Cognito + API, so this suite skips unless
 * `GALAXY_PORTAL_BASE_URL` points at a running Project Portal (local
 * `npm run dev -w apps/project-portal` against the dev API, or the dev
 * deploy) and `GALAXY_E2E_USERNAME`/`GALAXY_E2E_PASSWORD` name a seeded demo
 * user. The `data-testid`s are the delivered portal's conventions
 * (apps/project-portal/src/components/documents/*, components/notes/*); the
 * login form field names follow the identity-signin spec's Cognito managed-
 * login conventions and MUST be re-verified against the deployed app
 * (recorded in factory/test-report.md).
 *
 * Run (once the portal is reachable):
 *
 *     GALAXY_PORTAL_BASE_URL=http://localhost:5173 \
 *       GALAXY_E2E_USERNAME=galaxy-pm \
 *       GALAXY_E2E_PASSWORD="$(aws secretsmanager get-secret-value \
 *         --secret-id galaxy/dev/identity/pm-user-password \
 *         --query SecretString --output text --profile aws-toolkit)" \
 *       npx playwright test tests/e2e/project-portal-documents-notes.spec.ts
 */

import { test, expect, type Page } from "@playwright/test";

const BASE_URL = process.env.GALAXY_PORTAL_BASE_URL;
const USERNAME = process.env.GALAXY_E2E_USERNAME;
const PASSWORD = process.env.GALAXY_E2E_PASSWORD;

/** A seeded demo project the e2e user can reach (the deploy stage's smoke
 * seeds it — recorded in factory/deploy-report.md). */
const PROJECT_ID = process.env.GALAXY_E2E_PROJECT_ID ?? "";

/** Skip the whole suite unless a running portal + credentials are provided. */
test.skip(
  !BASE_URL || !USERNAME || !PASSWORD || !PROJECT_ID,
  "portal documents/notes e2e needs GALAXY_PORTAL_BASE_URL + " +
    "GALAXY_E2E_USERNAME + GALAXY_E2E_PASSWORD + GALAXY_E2E_PROJECT_ID " +
    "(the portal talks to the deployed Cognito/API; the dev deploy's smoke " +
    "seeds the project)",
);

/** Sign in through the app's Cognito PKCE login redirect, then land on the
 * documents area. The hosted-UI field names follow the Cognito managed login
 * page (the identity-signin spec's convention) — re-verify against the
 * delivered app. */
async function signInAndOpen(page: Page, path: string) {
  await page.goto(`${BASE_URL}${path}`);
  // The session gate redirects unauthenticated visits to the Cognito hosted
  // UI (or shows the sign-in screen first — click through it).
  const signInButton = page.getByTestId("sign-in");
  if (await signInButton.isVisible().catch(() => false)) {
    await signInButton.click();
  }
  if (page.url().includes("oauth2") || page.url().includes("login")) {
    await page.fill('input[name="username"], input#username', USERNAME!);
    await page.fill('input[name="password"], input#password', PASSWORD!);
    await page.click('input[name="signInSubmit"], button[type="submit"]');
    await page.waitForURL((url) => !url.href.includes("oauth2"), { timeout: 30_000 });
    await page.goto(`${BASE_URL}${path}`);
  }
}

const documentsPath = `/projects/${PROJECT_ID}/documents`;

test.describe("documents area (Project Portal)", () => {
  test("upload-dialog legs: intent 400 shows the reason and lists nothing", async ({
    page,
  }) => {
    await signInAndOpen(page, documentsPath);
    await expect(page.getByTestId("documents-table")).toBeVisible();
    const rowsBefore = await page.getByTestId("documents-table").locator("[data-testid^='document-row-']").count();

    await page.getByTestId("documents-upload-button").click();
    await expect(page.getByTestId("upload-dialog")).toBeVisible();
    await page.getByTestId("upload-name").fill("E2E Oversized SOW");
    await page.getByTestId("upload-document-type").selectOption("sow");
    await page.getByTestId("upload-scope-project").check();
    // A file over the configured maximum — the SERVER refuses (the client
    // pre-check is friendly, not enforcement): pick a >25 MB file.
    await page.getByTestId("upload-file").setInputFiles({
      name: "oversized.pdf",
      mimeType: "application/pdf",
      buffer: Buffer.alloc(26 * 1024 * 1024, 0x61),
    });
    await page.getByTestId("upload-submit").click();

    // The intent leg's 400: the server's message verbatim + the reason code
    // as its own test hook — and the document is NOT listed.
    await expect(page.getByTestId("upload-intent-error")).toBeVisible();
    await expect(page.getByTestId("FileTooLarge")).toBeVisible();
    await expect(page.getByTestId("upload-retry")).toBeVisible();
    const rowsAfter = await page.getByTestId("documents-table").locator("[data-testid^='document-row-']").count();
    expect(rowsAfter).toBe(rowsBefore);
  });

  test("upload-dialog legs: PUT failure surfaces retry; confirm success bumps the version badge", async ({
    page,
  }) => {
    await signInAndOpen(page, documentsPath);
    await page.getByTestId("documents-upload-button").click();
    await expect(page.getByTestId("upload-dialog")).toBeVisible();
    await page.getByTestId("upload-name").fill("E2E Versioned SOW");
    await page.getByTestId("upload-document-type").selectOption("sow");
    await page.getByTestId("upload-scope-project").check();
    await page.getByTestId("upload-file").setInputFiles({
      name: "sow.pdf",
      mimeType: "application/pdf",
      buffer: Buffer.from("%PDF-1.4 e2e bytes"),
    });

    // (1) PUT failure: abort the S3 PUT — the dialog surfaces "upload failed
    // — please retry" (the put leg's error hook).
    await page.route("**/project-documents-staging/**", (route) => route.abort());
    await page.getByTestId("upload-submit").click();
    await expect(page.getByTestId("upload-put-error")).toBeVisible();
    await page.unroute("**/project-documents-staging/**");

    // (2) Confirm success: the dialog closes and the list shows the document
    // with version badge 1.
    await page.getByTestId("upload-retry").click();
    await expect(page.getByTestId("upload-dialog")).toBeHidden();
    const row = page
      .getByTestId("documents-table")
      .locator("[data-testid^='document-row-']")
      .filter({ hasText: "E2E Versioned SOW" });
    await expect(row).toBeVisible();
    await expect(row).toContainText("1");

    // (3) A second upload of the same name+type+scope bumps the version
    // badge to 2 (the version-history path).
    await page.getByTestId("documents-upload-button").click();
    await expect(page.getByTestId("upload-dialog")).toBeVisible();
    await page.getByTestId("upload-name").fill("E2E Versioned SOW");
    await page.getByTestId("upload-document-type").selectOption("sow");
    await page.getByTestId("upload-scope-project").check();
    await page.getByTestId("upload-file").setInputFiles({
      name: "sow-v2.pdf",
      mimeType: "application/pdf",
      buffer: Buffer.from("%PDF-1.4 e2e v2 bytes"),
    });
    await page.getByTestId("upload-submit").click();
    await expect(page.getByTestId("upload-dialog")).toBeHidden();
    await expect(row).toContainText("2");
  });

  test("version-history drawer and previous-version download", async ({ page }) => {
    await signInAndOpen(page, documentsPath);
    // Open the first document's detail (the row link).
    const row = page
      .getByTestId("documents-table")
      .locator("[data-testid^='document-row-']")
      .first();
    await row.click();
    await expect(page.getByTestId("document-metadata")).toBeVisible();

    // The version-history drawer: oldest first, current marked.
    await page.getByTestId("document-versions-button").click();
    const drawer = page.getByTestId("document-versions-drawer");
    await expect(drawer).toBeVisible();
    const versionRows = drawer.locator("[data-testid^='document-version-row-']");
    await expect(versionRows).toHaveCount(2);
    await expect(versionRows.nth(0)).toContainText("1");
    await expect(versionRows.nth(1)).toContainText("2");

    // The previous-version download: intercept the presigned GET the content
    // leg offers (the portal opens the offered URL).
    let offeredUrl = "";
    await page.route("**/document/**/content", async (route) => {
      const response = await route.fetch();
      const body = await response.json();
      offeredUrl = body.downloadUrl ?? "";
      await route.fulfill({ response });
    });
    await page.getByTestId("document-download-v1").click();
    expect(offeredUrl, "the content leg offered a presigned URL").toBeTruthy();
  });

  test("gap indicator shows data-state per required type (never color alone)", async ({
    page,
  }) => {
    await signInAndOpen(page, documentsPath);
    const indicator = page.getByTestId("gap-indicator-project");
    await expect(indicator).toBeVisible();
    // Every gap item pairs icon + label with the state attribute — the state
    // is never conveyed by color alone (galaxy-ui rule).
    const items = indicator.locator("[data-testid^='gap-item-']");
    await expect(items.first()).toBeVisible();
    const count = await items.count();
    for (let i = 0; i < count; i += 1) {
      const state = await items.nth(i).getAttribute("data-state");
      expect(["satisfied", "missing"]).toContain(state);
      // The label text carries the state too (icon + label, not color).
      await expect(items.nth(i)).toContainText(state === "satisfied" ? /satisfied|✓/i : /missing|✗/i);
    }
  });

  test("notes panel: add, list, delete and live update to a second viewer", async ({
    browser,
  }) => {
    // Viewer A adds a note on the project Overview; viewer B (a second
    // context) sees it live — the AppSync bridge path — without a reload.
    const contextA = await browser.newContext();
    const contextB = await browser.newContext();
    const pageA = await contextA.newPage();
    const pageB = await contextB.newPage();
    try {
      await signInAndOpen(pageA, `/projects/${PROJECT_ID}`);
      await signInAndOpen(pageB, `/projects/${PROJECT_ID}`);

      const panelA = pageA.getByTestId("notes-panel-project");
      await expect(panelA).toBeVisible();
      const text = `E2E note ${Date.now()}`;
      await pageA.getByTestId("note-composer").fill(text);
      await pageA.getByTestId("note-add-button").click();
      await expect(panelA.getByText(text)).toBeVisible();

      // The live update: viewer B's panel patches without a page reload.
      const panelB = pageB.getByTestId("notes-panel-project");
      await expect(panelB.getByText(text)).toBeVisible({ timeout: 30_000 });

      // Delete via the confirm action (author-or-admin).
      const row = panelA.locator("[data-testid^='note-row-']").filter({ hasText: text });
      await row.locator("[data-testid^='note-delete-']").click();
      await pageA.getByRole("button", { name: /delete|confirm/i }).last().click();
      await expect(panelA.getByText(text)).toBeHidden();
    } finally {
      await contextA.close();
      await contextB.close();
    }
  });

  test("access refused on direct navigation to another customer's document", async ({
    page,
  }) => {
    // A document id the e2e user's customer does NOT own (the deploy stage's
    // smoke records one — GALAXY_E2E_FOREIGN_DOCUMENT_ID).
    const foreignDocumentId = process.env.GALAXY_E2E_FOREIGN_DOCUMENT_ID ?? "";
    test.skip(!foreignDocumentId, "needs GALAXY_E2E_FOREIGN_DOCUMENT_ID (another customer's document id)");
    await signInAndOpen(
      page,
      `/projects/${PROJECT_ID}/documents/${foreignDocumentId}`,
    );
    // The access-refused state — no document metadata or content displayed.
    await expect(page.getByTestId("document-access-refused")).toBeVisible();
    await expect(page.getByTestId("document-metadata")).toBeHidden();
  });
});