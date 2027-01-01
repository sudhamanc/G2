/**
 * Playwright e2e — wire-walking-skeleton-demo (task 4.1; design › Test design
 * hooks › Playwright e2e; studio spec scenarios S1–S17; threat-model V-7, V-8;
 * project-portal no-live leg).
 *
 * GATED: the Studio suites skip cleanly unless `GALAXY_STUDIO_BASE_URL`,
 * `GALAXY_E2E_USERNAME`, `GALAXY_E2E_PASSWORD` and `GALAXY_E2E_DEAD_LETTER=1`
 * are set (a locally run Studio with the same Cognito env; the sign-in helper
 * follows `studio-order-operations.spec.ts`). The Portal leg skips unless
 * `GALAXY_PORTAL_BASE_URL` + `GALAXY_E2E_PROJECT_ID` (plus the sign-in
 * credentials) are set.
 *
 * The dead-letter view is driven with `page.route('**\/tmf-api/event/v4/deadLetter**', …)`
 * returning the spec fixtures (list `dl-1`/`dl-2`/`dl-3`, detail 200/404, 503
 * with `corr-9`, 403 `Forbidden` with `corr-3`, redrive 200 `RedriveResult` /
 * 404 `NotFound` with `corr-4` / 403 with `corr-5` / network abort) unless
 * `GALAXY_E2E_DEAD_LETTER_LIVE=1`, when the Vite-proxied dev event hub is used
 * instead. The notice cases S16/S17 intercept `/runtime-config.js` so the app
 * runs with no event-hub address (notice, zero requests) and then with the
 * address configured (list or empty state, no notice). S8/S9 (non-role
 * refusal) run only with `GALAXY_E2E_NONROLE_USERNAME`/`_PASSWORD`.
 *
 * Every selector is a `data-testid` from the design's pinned table:
 * `dead-letter-screen`, `dead-letter-row-*`, `dead-letter-consumer-*`,
 * `dead-letter-message-id-*`, `dead-letter-receive-count-*`,
 * `dead-letter-event-type-*`, `dead-letter-open-*`, `dead-letter-redrive-*`,
 * `dead-letter-detail`, `dead-letter-detail-body`, `dead-letter-detail-close`,
 * `dead-letter-not-configured`, `dead-letter-empty`, `dead-letter-not-found`,
 * `dead-letter-footer`, `dead-letter-redrive-dialog-*`,
 * `dead-letter-redrive-confirm-*`, `dead-letter-redrive-dialog-*-cancel`,
 * `dead-letter-redrive-status`, `dead-letter-redrive-error` (+ `-reason`,
 * `-message`, `-correlation-id`), `access-refused` (+ message/reason/
 * correlation id), `error-state`, `error-correlation-id`, `error-retry`,
 * `live-stale-banner`.
 *
 * Run:
 *
 *     GALAXY_STUDIO_BASE_URL=http://localhost:5174 \
 *       GALAXY_E2E_USERNAME=galaxy-admin \
 *       GALAXY_E2E_PASSWORD="$(aws secretsmanager get-secret-value \
 *         --secret-id galaxy/dev/identity/admin-user-password \
 *         --query SecretString --output text --profile aws-toolkit --region us-east-2)" \
 *       GALAXY_E2E_DEAD_LETTER=1 \
 *       npx playwright test tests/e2e/walking-skeleton-demo.spec.ts
 */

import { test, expect, type Page, type Route } from "@playwright/test";

const BASE_URL = process.env.GALAXY_STUDIO_BASE_URL ?? "";
const USERNAME = process.env.GALAXY_E2E_USERNAME ?? "";
const PASSWORD = process.env.GALAXY_E2E_PASSWORD ?? "";
/** Explicit opt-in for the dead-letter e2e (`GALAXY_E2E_DEAD_LETTER=1`). */
const DEAD_LETTER_ENABLED = process.env.GALAXY_E2E_DEAD_LETTER === "1";
/** Use the Vite-proxied dev event hub instead of the mocked API. */
const LIVE_API = process.env.GALAXY_E2E_DEAD_LETTER_LIVE === "1";
const NONROLE_USERNAME = process.env.GALAXY_E2E_NONROLE_USERNAME ?? "";
const NONROLE_PASSWORD = process.env.GALAXY_E2E_NONROLE_PASSWORD ?? "";

const PORTAL_BASE_URL = process.env.GALAXY_PORTAL_BASE_URL ?? "";
const PROJECT_ID = process.env.GALAXY_E2E_PROJECT_ID ?? "";

const DEAD_LETTER_PATH = "/operations/dead-letter";
const API_GLOB = "**/tmf-api/event/v4/deadLetter**";
const STUDIO_GATE = Boolean(BASE_URL && USERNAME && PASSWORD && DEAD_LETTER_ENABLED);
const PORTAL_GATE = Boolean(PORTAL_BASE_URL && PROJECT_ID && USERNAME && PASSWORD);

// ---------------------------------------------------------------------------
// Spec fixtures (studios spec S1–S15 seeds)
// ---------------------------------------------------------------------------

type DeadLetterMessage = {
  id: string;
  "@type": "DeadLetterMessage";
  consumerId: string;
  messageId: string;
  approximateReceiveCount: number;
  body: Record<string, unknown>;
};

const DL1: DeadLetterMessage = {
  id: "dl-1",
  "@type": "DeadLetterMessage",
  consumerId: "walking-skeleton-demo",
  messageId: "dl-1",
  approximateReceiveCount: 5,
  body: {
    version: "0",
    id: "evt-1",
    "detail-type": "galaxy.product-ordering.ProductOrderStateChangeEvent",
    source: "urn:galaxy:product-ordering",
    detail: {
      specversion: "1.0",
      id: "evt-1",
      source: "urn:galaxy:product-ordering",
      type: "galaxy.product-ordering.ProductOrderStateChangeEvent",
      subject: "po-1",
      datacontenttype: "application/json",
      time: "2027-01-01T11:00:00Z",
      correlationid: "corr-1",
      orderid: "po-1",
      data: {
        eventId: "evt-1",
        eventTime: "2027-01-01T11:00:00Z",
        eventType: "ProductOrderStateChangeEvent",
        correlationId: "corr-1",
        event: { productOrder: { id: "po-1", state: "inProgress" } },
      },
    },
  },
};

const DL2: DeadLetterMessage = {
  id: "dl-2",
  "@type": "DeadLetterMessage",
  consumerId: "project-management",
  messageId: "dl-2",
  approximateReceiveCount: 3,
  body: {
    version: "0",
    id: "evt-2",
    "detail-type": "galaxy.orchestration.PlanItemFalloutEvent",
    source: "urn:galaxy:orchestration",
    detail: {
      specversion: "1.0",
      id: "evt-2",
      source: "urn:galaxy:orchestration",
      type: "galaxy.orchestration.PlanItemFalloutEvent",
      subject: "item-1",
      correlationid: "corr-2",
      orderid: "po-1",
      data: {
        eventId: "evt-2",
        eventTime: "2027-01-01T11:05:00Z",
        eventType: "PlanItemFalloutEvent",
        correlationId: "corr-2",
        event: { planItem: { id: "item-1", state: "fallout" } },
      },
    },
  },
};

const DL3: DeadLetterMessage = {
  id: "dl-3",
  "@type": "DeadLetterMessage",
  consumerId: "walking-skeleton-demo",
  messageId: "dl-3",
  approximateReceiveCount: 2,
  body: { raw: "not-json" },
};

/** Markup-carrying body (S4 / review focus: no markup interpreted, no link derived). */
const DL4_MARKUP: DeadLetterMessage = {
  id: "dl-4",
  "@type": "DeadLetterMessage",
  consumerId: "walking-skeleton-demo",
  messageId: "dl-4",
  approximateReceiveCount: 1,
  body: {
    detail: {
      type: "galaxy.orchestration.PlanItemFalloutEvent",
      note: '<img src=x onerror="alert(1)"> https://evil.example.test/phish',
    },
  },
};

const REDRIVE_RESULT = {
  messageId: "dl-1",
  consumerId: "walking-skeleton-demo",
  eventId: "evt-1",
  redrivenAt: "2027-01-01T12:00:00Z",
};

// ---------------------------------------------------------------------------
// Runtime-config + API mocking
// ---------------------------------------------------------------------------

interface ApiRequest {
  method: string;
  path: string;
  body: string;
  headers: Record<string, string>;
}

interface MockState {
  messages: DeadLetterMessage[];
  /** Force the list response to an error (status + TMF body + correlation id header). */
  listError?: { status: number; body: Record<string, unknown>; correlationId?: string };
  /** Force the detail response to an error. */
  detailError?: { status: number; body: Record<string, unknown>; correlationId?: string };
  /** Force the redrive response: a status + body, or a network abort. */
  redriveError?: { status?: number; body?: Record<string, unknown>; correlationId?: string; abort?: boolean };
  /** Remove the redriven message from the list after a successful redrive. */
  removeAfterRedrive?: boolean;
  /** Remove the redriven message from the list after a refused redrive (already gone). */
  removeAfterRefusedRedrive?: boolean;
  /** Extra total count header (footer case). */
  totalCount?: number;
  requests: ApiRequest[];
}

function newMockState(messages: DeadLetterMessage[]): MockState {
  return { messages, requests: [] };
}

/** Intercept `/runtime-config.js` so the app runs with the given runtime config. */
async function configureRuntimeConfig(page: Page, config: Record<string, string>): Promise<void> {
  await page.route("**/runtime-config.js", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/javascript",
      body: `window.__GALAXY_CONFIG__ = ${JSON.stringify(config)};`,
    }),
  );
}

/** Mock the event-hub dead-letter API (`page.route`) and record every request. */
async function installDeadLetterMock(page: Page, state: MockState): Promise<void> {
  await page.route(API_GLOB, async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();
    const path = url.pathname;
    const body = request.postData() ?? "";
    state.requests.push({ method, path, body, headers: request.headers() });

    const json = (status: number, payload: unknown, correlationId?: string) =>
      route.fulfill({
        status,
        contentType: "application/json",
        headers: correlationId ? { "x-correlation-id": correlationId } : {},
        body: JSON.stringify(payload),
      });

    if (method === "GET" && path.endsWith("/deadLetter")) {
      if (state.listError) {
        await json(state.listError.status, state.listError.body, state.listError.correlationId);
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { "x-total-count": String(state.totalCount ?? state.messages.length) },
        body: JSON.stringify(state.messages),
      });
      return;
    }
    if (method === "GET" && /\/deadLetter\/[^/]+$/.test(path)) {
      const id = decodeURIComponent(path.split("/").pop() ?? "");
      if (state.detailError) {
        await json(state.detailError.status, state.detailError.body, state.detailError.correlationId);
        return;
      }
      const found = state.messages.find((message) => message.messageId === id);
      if (found) {
        await json(200, found);
        return;
      }
      await json(404, { code: "404", reason: "NotFound", message: "Dead-lettered message not found" });
      return;
    }
    if (method === "POST" && /\/deadLetter\/[^/]+\/redrive$/.test(path)) {
      const id = decodeURIComponent(path.split("/").slice(-2)[0] ?? "");
      if (state.redriveError?.abort) {
        await route.abort("failed");
        return;
      }
      if (state.redriveError && state.redriveError.status && state.redriveError.status !== 200) {
        if (state.removeAfterRefusedRedrive) {
          state.messages = state.messages.filter((message) => message.messageId !== id);
        }
        await json(state.redriveError.status, state.redriveError.body ?? {}, state.redriveError.correlationId);
        return;
      }
      if (state.removeAfterRedrive) {
        state.messages = state.messages.filter((message) => message.messageId !== id);
      }
      await json(200, REDRIVE_RESULT);
      return;
    }
    await route.fulfill({ status: 404, contentType: "application/json", body: "{}" });
  });
}

// ---------------------------------------------------------------------------
// Sign-in helper (same Cognito hosted-UI flow as studio-order-operations)
// ---------------------------------------------------------------------------

async function signIn(
  page: Page,
  baseUrl: string,
  username = USERNAME,
  password = PASSWORD,
  shellTestIds: string[] = ["studio-shell"],
): Promise<void> {
  await page.goto(`${baseUrl}/`);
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
  const shell = shellTestIds.map((id) => page.getByTestId(id)).reduce((a, b) => a.or(b));
  await expect(shell).toBeVisible({ timeout: 30_000 });
}

async function openDeadLetter(page: Page): Promise<void> {
  await page.goto(`${BASE_URL}${DEAD_LETTER_PATH}`);
  await expect(page.getByTestId("dead-letter-screen")).toBeVisible({ timeout: 30_000 });
}

async function openRedriveDialog(page: Page, id: string): Promise<void> {
  await page.getByTestId(`dead-letter-redrive-${id}`).click();
  await expect(page.getByTestId(`dead-letter-redrive-dialog-${id}`)).toBeVisible({ timeout: 10_000 });
}

function listRequests(state: MockState): ApiRequest[] {
  return state.requests.filter((r) => r.method === "GET" && r.path.endsWith("/deadLetter"));
}

function redriveRequests(state: MockState): ApiRequest[] {
  return state.requests.filter((r) => r.method === "POST" && r.path.endsWith("/redrive"));
}

// ---------------------------------------------------------------------------
// Mocked API suites (S1–S7, S10–S13, S15)
// ---------------------------------------------------------------------------

test.describe("Studio dead-letter view — mocked event hub", () => {
  test.skip(
    !STUDIO_GATE || LIVE_API,
    "needs GALAXY_STUDIO_BASE_URL + GALAXY_E2E_USERNAME + GALAXY_E2E_PASSWORD + " +
      "GALAXY_E2E_DEAD_LETTER=1 (and GALAXY_E2E_DEAD_LETTER_LIVE unset)",
  );

  test("S1 — lists dl-1 and dl-2 with consumer, message id, receive count and event type from body.detail.type", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1, DL2]);
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await expect(page.getByTestId("dead-letter-row-dl-1")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-row-dl-2")).toBeVisible();
    await expect(page.getByTestId("dead-letter-consumer-dl-1")).toHaveText("walking-skeleton-demo");
    await expect(page.getByTestId("dead-letter-consumer-dl-2")).toHaveText("project-management");
    await expect(page.getByTestId("dead-letter-message-id-dl-1")).toHaveText("dl-1");
    await expect(page.getByTestId("dead-letter-message-id-dl-2")).toHaveText("dl-2");
    await expect(page.getByTestId("dead-letter-receive-count-dl-1")).toHaveText("5");
    await expect(page.getByTestId("dead-letter-receive-count-dl-2")).toHaveText("3");
    await expect(page.getByTestId("dead-letter-event-type-dl-1")).toHaveText(
      "galaxy.product-ordering.ProductOrderStateChangeEvent",
    );
    await expect(page.getByTestId("dead-letter-event-type-dl-2")).toHaveText(
      "galaxy.orchestration.PlanItemFalloutEvent",
    );
    await expect(page.locator('[data-testid^="dead-letter-row-"]')).toHaveCount(2);
    await expect(page.getByTestId("dead-letter-footer")).toHaveCount(0);
    // One list request for the load; the data comes from the interface.
    expect(listRequests(state)).toHaveLength(1);
    expect(listRequests(state)[0].path).toBe("/tmf-api/event/v4/deadLetter");
    expect(listRequests(state)[0].path).toContain("limit=100");
  });

  test("S2 — a message whose body is not a parseable envelope shows Unknown event type", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL3]);
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await expect(page.getByTestId("dead-letter-row-dl-3")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-consumer-dl-3")).toHaveText("walking-skeleton-demo");
    await expect(page.getByTestId("dead-letter-message-id-dl-3")).toHaveText("dl-3");
    await expect(page.getByTestId("dead-letter-receive-count-dl-3")).toHaveText("2");
    await expect(page.getByTestId("dead-letter-event-type-dl-3")).toHaveText("Unknown event type");
    // The request still succeeded: no error state, no refused state.
    await expect(page.getByTestId("error-state")).toHaveCount(0);
    await expect(page.getByTestId("access-refused")).toHaveCount(0);
    expect(listRequests(state)).toHaveLength(1);
  });

  test("S3 — an empty dead-letter queue shows the empty state and no row", async ({ page }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([]);
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await expect(page.getByTestId("dead-letter-empty")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-empty")).toContainText("No dead-lettered messages");
    await expect(page.locator('[data-testid^="dead-letter-row-"]')).toHaveCount(0);
    expect(listRequests(state)).toHaveLength(1);
  });

  test("S4 — inspecting dl-1 shows consumer, id, receive count and the body as text", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1, DL2]);
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await page.getByTestId("dead-letter-open-dl-1").click();
    await expect(page.getByTestId("dead-letter-detail")).toBeVisible({ timeout: 30_000 });
    expect(new URL(page.url()).searchParams.get("messageId")).toBe("dl-1");
    await expect(page.getByTestId("dead-letter-detail-consumer")).toHaveText("walking-skeleton-demo");
    await expect(page.getByTestId("dead-letter-detail-message-id")).toHaveText("dl-1");
    await expect(page.getByTestId("dead-letter-detail-receive-count")).toHaveText("5");
    await expect(page.getByTestId("dead-letter-detail-event-type")).toHaveText(
      "galaxy.product-ordering.ProductOrderStateChangeEvent",
    );
    const body = page.getByTestId("dead-letter-detail-body");
    await expect(body).toBeVisible({ timeout: 30_000 });
    // The body is the interface's body rendered as text, exactly as returned (2-space JSON).
    await expect(body).toContainText('"type": "galaxy.product-ordering.ProductOrderStateChangeEvent"');
    await expect(body).toContainText('"id": "po-1"');
    // No detail query was issued for any other id.
    const detailCalls = state.requests.filter(
      (r) => r.method === "GET" && /\/deadLetter\/[^/]+$/.test(r.path),
    );
    expect(detailCalls.map((r) => r.path)).toEqual(["/tmf-api/event/v4/deadLetter/dl-1"]);
    await page.getByTestId("dead-letter-detail-close").click();
    await expect(page.getByTestId("dead-letter-detail")).toHaveCount(0);
  });

  test("S4 (markup) — HTML/script markup in the body renders as plain text with no element and no link", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL4_MARKUP]);
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await page.goto(`${BASE_URL}${DEAD_LETTER_PATH}?messageId=dl-4`);
    await expect(page.getByTestId("dead-letter-detail")).toBeVisible({ timeout: 30_000 });
    const body = page.getByTestId("dead-letter-detail-body");
    await expect(body).toBeVisible({ timeout: 30_000 });
    await expect(body).toContainText('<img src=x onerror="alert(1)">');
    await expect(body).toContainText("https://evil.example.test/phish");
    // No markup interpreted and no link derived from the body.
    await expect(body.locator("img")).toHaveCount(0);
    await expect(body.locator("a[href]")).toHaveCount(0);
    await expect(page.getByTestId("dead-letter-detail").locator("a[href]")).toHaveCount(0);
  });

  test("S5 — a listing failure with 503 shows the correlation id and Retry re-reads the list", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1]);
    state.listError = {
      status: 503,
      body: { code: "503", reason: "ServiceUnavailable", message: "Policy service unavailable" },
      correlationId: "corr-9",
    };
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await expect(page.getByTestId("error-state")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("error-correlation-id")).toContainText("corr-9");
    await expect(page.locator('[data-testid^="dead-letter-row-"]')).toHaveCount(0);
    expect(listRequests(state)).toHaveLength(1);

    // Confirm Retry re-reads the dead-letter interface (now healthy).
    state.listError = undefined;
    await page.getByTestId("error-retry").click();
    await expect(page.getByTestId("dead-letter-row-dl-1")).toBeVisible({ timeout: 30_000 });
    expect(listRequests(state).length).toBeGreaterThanOrEqual(2);
  });

  test("S6 — a 403 Forbidden renders access-refused with reason and correlation id and no data", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1, DL2]);
    state.listError = {
      status: 403,
      body: { code: "403", reason: "Forbidden", message: "Not authorized" },
      correlationId: "corr-3",
    };
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await expect(page.getByTestId("access-refused")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("access-refused-reason")).toContainText("Forbidden");
    await expect(page.getByTestId("access-refused-correlation-id")).toContainText("corr-3");
    await expect(page.locator('[data-testid^="dead-letter-row-"]')).toHaveCount(0);
    await expect(page.getByTestId("error-state")).toHaveCount(0);
  });

  test("S7 — an unknown dead-letter id renders dead-letter-not-found naming the id and no body", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1, DL2]);
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await page.goto(`${BASE_URL}${DEAD_LETTER_PATH}?messageId=dl-missing`);
    await expect(page.getByTestId("dead-letter-not-found")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-not-found")).toContainText("dl-missing");
    await expect(page.getByTestId("dead-letter-detail-body")).toHaveCount(0);
    await expect(page.getByTestId("dead-letter-detail")).toHaveCount(0);
  });

  test("S10 — confirmed redrive posts once with an Idempotency-Key and no body, reports and refreshes", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1, DL2]);
    state.removeAfterRedrive = true;
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await openRedriveDialog(page, "dl-1");
    await expect(page.getByTestId("dead-letter-redrive-dialog-dl-1")).toContainText(
      'Redrive dead-lettered message "dl-1"?',
    );
    await page.getByTestId("dead-letter-redrive-confirm-dl-1").click();

    await expect(page.getByTestId("dead-letter-redrive-status")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-redrive-status")).toContainText(
      "Redriven message dl-1 to walking-skeleton-demo (event evt-1)",
    );
    const redrives = redriveRequests(state);
    expect(redrives).toHaveLength(1);
    expect(redrives[0].headers["idempotency-key"]).toBeTruthy();
    expect(redrives[0].body).toBe("");
    // The list is refreshed and dl-1 leaves it (no optimistic removal).
    await expect(page.getByTestId("dead-letter-row-dl-1")).toHaveCount(0, { timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-row-dl-2")).toBeVisible();
    expect(listRequests(state).length).toBeGreaterThanOrEqual(2);
  });

  test("S11 — dismissing the confirmation sends no redrive and dl-1 stays listed", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1, DL2]);
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await openRedriveDialog(page, "dl-1");
    await page.getByTestId("dead-letter-redrive-dialog-dl-1-cancel").click();
    await expect(page.getByTestId("dead-letter-redrive-dialog-dl-1")).toHaveCount(0, { timeout: 10_000 });
    expect(redriveRequests(state)).toHaveLength(0);
    await expect(page.getByTestId("dead-letter-row-dl-1")).toBeVisible();
    await expect(page.getByTestId("dead-letter-redrive-status")).toHaveCount(0);
  });

  test("S12 — redrive 404 NotFound renders the refusal banner (not the detail not-found) and refreshes", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1, DL2]);
    state.redriveError = {
      status: 404,
      body: { code: "404", reason: "NotFound", message: "Dead-lettered message not found" },
      correlationId: "corr-4",
    };
    state.removeAfterRefusedRedrive = true;
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await openRedriveDialog(page, "dl-1");
    await page.getByTestId("dead-letter-redrive-confirm-dl-1").click();

    await expect(page.getByTestId("dead-letter-redrive-error")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-redrive-error")).toHaveAttribute("role", "alert");
    await expect(page.getByTestId("dead-letter-redrive-error-reason")).toHaveText("NotFound");
    await expect(page.getByTestId("dead-letter-redrive-error-message")).toContainText(
      "Dead-lettered message not found",
    );
    await expect(page.getByTestId("dead-letter-redrive-error-correlation-id")).toContainText("corr-4");
    // The refusal banner is NOT the detail not-found state.
    await expect(page.getByTestId("dead-letter-not-found")).toHaveCount(0);
    await expect(page.getByTestId("dead-letter-redrive-status")).toHaveCount(0);
    // The list is refreshed and dl-1 is no longer listed as dead-lettered.
    await expect(page.getByTestId("dead-letter-row-dl-1")).toHaveCount(0, { timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-row-dl-2")).toBeVisible();
    expect(redriveRequests(state)).toHaveLength(1);
    expect(listRequests(state).length).toBeGreaterThanOrEqual(2);
  });

  test("S13 — a forbidden redrive shows Forbidden and corr-5 and dl-1 remains listed", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1, DL2]);
    state.redriveError = {
      status: 403,
      body: { code: "403", reason: "Forbidden", message: "Not authorized" },
      correlationId: "corr-5",
    };
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await openRedriveDialog(page, "dl-1");
    await page.getByTestId("dead-letter-redrive-confirm-dl-1").click();

    await expect(page.getByTestId("dead-letter-redrive-error")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-redrive-error-reason")).toHaveText("Forbidden");
    await expect(page.getByTestId("dead-letter-redrive-error-correlation-id")).toContainText("corr-5");
    // The refresh still lists dl-1 (no optimistic removal).
    await expect(page.getByTestId("dead-letter-row-dl-1")).toBeVisible({ timeout: 30_000 });
    expect(redriveRequests(state)).toHaveLength(1);
    expect(listRequests(state).length).toBeGreaterThanOrEqual(2);
  });

  test("S15 — a network failure shows Could not reach the API. with no correlation id and refreshes", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1, DL2]);
    state.redriveError = { abort: true };
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await openRedriveDialog(page, "dl-1");
    await page.getByTestId("dead-letter-redrive-confirm-dl-1").click();

    await expect(page.getByTestId("dead-letter-redrive-error")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-redrive-error-message")).toContainText(
      "Could not reach the API.",
    );
    await expect(page.getByTestId("dead-letter-redrive-error-correlation-id")).toHaveCount(0);
    await expect(page.getByTestId("dead-letter-redrive-error-reason")).toHaveCount(0);
    // The list is refreshed and still shows dl-1.
    await expect(page.getByTestId("dead-letter-row-dl-1")).toBeVisible({ timeout: 30_000 });
    expect(redriveRequests(state)).toHaveLength(1);
    expect(listRequests(state).length).toBeGreaterThanOrEqual(2);
  });
});

// ---------------------------------------------------------------------------
// Notice cases S16 / S17 (runtime-config override)
// ---------------------------------------------------------------------------

test.describe("Studio dead-letter view — not configured notice (no event-hub address)", () => {
  test.skip(
    !STUDIO_GATE,
    "needs GALAXY_STUDIO_BASE_URL + GALAXY_E2E_USERNAME + GALAXY_E2E_PASSWORD + GALAXY_E2E_DEAD_LETTER=1",
  );

  test("S16 — no event-hub address shows the notice, no empty list, no row and zero dead-letter requests", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "" });
    const state = newMockState([DL1]);
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await expect(page.getByTestId("dead-letter-not-configured")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-not-configured")).toContainText(
      "The dead-letter view is not configured — set VITE_EVENT_HUB_API_BASE_URL for this app.",
    );
    await expect(page.getByTestId("dead-letter-not-configured")).toHaveAttribute("role", "status");
    await expect(page.getByTestId("dead-letter-empty")).toHaveCount(0);
    await expect(page.locator('[data-testid^="dead-letter-row-"]')).toHaveCount(0);
    await expect(page.getByTestId("dead-letter-loading")).toHaveCount(0);
    expect(state.requests).toHaveLength(0);
  });

  test("S17 — configuring the address replaces the notice with the list (no notice shown)", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1]);
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await expect(page.getByTestId("dead-letter-row-dl-1")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-not-configured")).toHaveCount(0);
    expect(listRequests(state)).toHaveLength(1);
  });

  test("S17 (empty) — a configured empty queue shows the empty state and no notice", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([]);
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await expect(page.getByTestId("dead-letter-empty")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("dead-letter-not-configured")).toHaveCount(0);
    expect(listRequests(state)).toHaveLength(1);
  });
});

// ---------------------------------------------------------------------------
// S8 / S9 — non-role refusal (optional non-role credentials)
// ---------------------------------------------------------------------------

const ROLE_REFUSED_TEXT = "This screen requires one of these roles: eventOperator, admin.";

test.describe("Studio dead-letter view — non-role refusal", () => {
  test.skip(
    !STUDIO_GATE || !NONROLE_USERNAME || !NONROLE_PASSWORD,
    "needs the Studio gate plus GALAXY_E2E_NONROLE_USERNAME / GALAXY_E2E_NONROLE_PASSWORD " +
      "(an orderOperations or other non-eventOperator user)",
  );

  test("S8/S9 — a user without eventOperator or admin is refused, named roles, zero reads", async ({
    page,
  }) => {
    await configureRuntimeConfig(page, { VITE_EVENT_HUB_API_BASE_URL: "/" });
    const state = newMockState([DL1]);
    await installDeadLetterMock(page, state);
    await signIn(page, BASE_URL, NONROLE_USERNAME, NONROLE_PASSWORD);
    await openDeadLetter(page);

    await expect(page.getByTestId("access-refused")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("access-refused")).toContainText("eventOperator, admin");
    await expect(page.locator('[data-testid^="dead-letter-row-"]')).toHaveCount(0);
    await expect(page.getByTestId("dead-letter-detail")).toHaveCount(0);
    await expect(page.getByTestId("dead-letter-empty")).toHaveCount(0);
    await expect(page.getByTestId("dead-letter-not-configured")).toHaveCount(0);
    // Zero dead-letter requests on a gate miss.
    expect(state.requests).toHaveLength(0);
    // The nav link is hidden for this user (the route gate is the enforcement).
    await expect(page.getByRole("link", { name: "Dead letter" })).toHaveCount(0);
  });
});

// ---------------------------------------------------------------------------
// Live Vite-proxied event hub leg (GALAXY_E2E_DEAD_LETTER_LIVE=1)
// ---------------------------------------------------------------------------

test.describe("Studio dead-letter view — live Vite-proxied event hub", () => {
  test.skip(
    !STUDIO_GATE || !LIVE_API,
    "needs the Studio gate plus GALAXY_E2E_DEAD_LETTER_LIVE=1 (a Studio run with " +
      "VITE_EVENT_HUB_API_BASE_URL=/ and GALAXY_EVENT_HUB_PROXY_TARGET set)",
  );

  test("the view reads the proxied event hub and shows the list or its empty state with no notice", async ({
    page,
  }) => {
    await signIn(page, BASE_URL);
    await openDeadLetter(page);

    await expect(page.getByTestId("dead-letter-not-configured")).toHaveCount(0);
    const empty = page.getByTestId("dead-letter-empty");
    const rows = page.locator('[data-testid^="dead-letter-row-"]');
    await expect(empty.or(rows.first())).toBeVisible({ timeout: 30_000 });
    if ((await rows.count()) > 0) {
      const firstRow = rows.first();
      const firstId = (await firstRow.getAttribute("data-testid"))?.replace("dead-letter-row-", "");
      expect(firstId).toBeTruthy();
      await page.getByTestId(`dead-letter-open-${firstId}`).click();
      await expect(page.getByTestId("dead-letter-detail")).toBeVisible({ timeout: 30_000 });
      await expect(page.getByTestId("dead-letter-detail-body")).toBeVisible();
      await page.getByTestId("dead-letter-detail-close").click();
    }
  });
});

// ---------------------------------------------------------------------------
// Project Portal no-live leg (delivered projections, stale banner)
// ---------------------------------------------------------------------------

test.describe("Project Portal project status — no-live leg", () => {
  test.skip(
    !PORTAL_GATE,
    "needs GALAXY_PORTAL_BASE_URL + GALAXY_E2E_PROJECT_ID + GALAXY_E2E_USERNAME + GALAXY_E2E_PASSWORD",
  );

  test("shows the not-configured stale banner from first load and the milestone state/jeopardy from the projection", async ({
    page,
  }) => {
    await signIn(page, PORTAL_BASE_URL, USERNAME, PASSWORD, ["portal-shell", "readonly-mode"]);
    await page.goto(`${PORTAL_BASE_URL}/projects/${PROJECT_ID}/status`);
    await expect(page.getByTestId("project-status-view")).toBeVisible({ timeout: 30_000 });

    // No-live path: the stale banner renders from the first load with the not-configured reason.
    const banner = page.getByTestId("live-stale-banner");
    await expect(banner).toBeVisible({ timeout: 30_000 });
    await expect(banner).toHaveAttribute("data-reason", "not-configured");
    await expect(banner).toContainText(/30 seconds/i);
    await expect(page.getByTestId("live-indicator")).toHaveAttribute("data-state", "disconnected");
    await expect(page.getByTestId("project-status-view")).toContainText(/re-read|refreshes|30 seconds/i);

    // Sites, services and milestones come from the delivered project-management projection.
    await expect(page.getByTestId("project-sites-section")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("project-milestones-section")).toBeVisible();
    const milestoneRows = page.locator('[data-testid^="project-milestone-row-"]');
    await expect(milestoneRows.first()).toBeVisible({ timeout: 30_000 });
    // The milestone state and jeopardy are shown (state text + jeopardy marker).
    await expect(milestoneRows.first()).toContainText(/achieved|inProgress|pending|planned/i);
    await expect(page.locator('[data-testid^="project-milestone-jeopardy-"]').first()).toBeVisible();
  });
});
