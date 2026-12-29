/**
 * Playwright e2e — Galaxy Studio order-operations critical flow
 * (add-vertical-slice-ui task 4.2; design › Test design hooks › Playwright e2e;
 * studio spec requirements: plan graph and order status from projections,
 * access gating, fallout queue actions, live/no-live updates).
 *
 * The suite is GATED like `reference-data.spec.ts`: it skips unless
 * `GALAXY_STUDIO_BASE_URL` points at a running Studio (local `npm run dev` or
 * the dev deploy), `GALAXY_E2E_USERNAME` / `GALAXY_E2E_PASSWORD` name an
 * `orderOperations` (or `admin`) caller, and `GALAXY_E2E_ORDER_ID` names an
 * order that the plan projection lists. The optional access-refused leg uses
 * `GALAXY_E2E_NONROLE_USERNAME` / `GALAXY_E2E_NONROLE_PASSWORD` (a
 * `customerProjectManager` such as `galaxy-pm`) and skips when they are unset.
 *
 * The no-live leg is the spec-defined dev/demo path (ADR-0047 / m-2843): with
 * `VITE_APPSYNC_EVENTS_URL` unset no socket opens, `live-stale-banner` renders
 * from first load with `data-reason="not-configured"`, and projections are
 * re-read at most every 30 s. The live leg (asserting a plan-item completion
 * and a confirmed fallout retry with its `Idempotency-Key`) runs only when
 * `VITE_APPSYNC_EVENTS_URL` is configured for the build under test; it injects
 * the event through the AppSync Events Event API WebSocket frame protocol and
 * patches the plan projection re-read so the assertion is deterministic.
 *
 * The `data-testid`s are the design's pinned tables and the delivered screens.
 * The Cognito hosted-UI form field names follow the identity-signin spec's
 * managed-login conventions and must be re-verified against the deployed app.
 *
 * Run:
 *
 *     GALAXY_STUDIO_BASE_URL=http://localhost:5174 \
 *       GALAXY_E2E_USERNAME=galaxy-admin \
 *       GALAXY_E2E_PASSWORD="$(aws secretsmanager get-secret-value \
 *         --secret-id galaxy/dev/identity/admin-user-password \
 *         --query SecretString --output text --profile aws-toolkit --region us-east-2)" \
 *       GALAXY_E2E_ORDER_ID=<order id from the plan list> \
 *       npx playwright test tests/e2e/studio-order-operations.spec.ts
 */

import { test, expect, type Page } from "@playwright/test";

const BASE_URL = process.env.GALAXY_STUDIO_BASE_URL;
const USERNAME = process.env.GALAXY_E2E_USERNAME;
const PASSWORD = process.env.GALAXY_E2E_PASSWORD;
const ORDER_ID = process.env.GALAXY_E2E_ORDER_ID ?? "";

/** Set when the Studio build under test carries a live AppSync Events endpoint. */
const LIVE_URL = process.env.VITE_APPSYNC_EVENTS_URL ?? "";

/** Optional non-role credentials for the access-refused leg (e.g. galaxy-pm). */
const NONROLE_USERNAME = process.env.GALAXY_E2E_NONROLE_USERNAME ?? "";
const NONROLE_PASSWORD = process.env.GALAXY_E2E_NONROLE_PASSWORD ?? "";

const ORDERS_PATH = "/operations/orders";
const FALLOUT_PATH = "/operations/fallout";

/** Skip the whole suite unless a running Studio + credentials + an order id are provided. */
test.skip(
  !BASE_URL || !USERNAME || !PASSWORD || !ORDER_ID,
  "Studio order-operations e2e needs GALAXY_STUDIO_BASE_URL + " +
    "GALAXY_E2E_USERNAME + GALAXY_E2E_PASSWORD + GALAXY_E2E_ORDER_ID",
);

/**
 * Sign in through the app's Cognito PKCE login redirect. The hosted-UI field
 * names follow the Cognito managed login page (the identity-signin spec's
 * convention) — re-verify against the deployed app.
 */
async function signIn(page: Page, username = USERNAME!, password = PASSWORD!) {
  await page.goto(`${BASE_URL}/`);
  // The session gate redirects unauthenticated visits to the Cognito hosted
  // UI, or shows the sign-in screen first — click through it.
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
  await expect(page.getByTestId("studio-shell")).toBeVisible({ timeout: 30_000 });
}

/** Open the orders screen and wait for the plan-projection list. */
async function openOrders(page: Page) {
  await page.goto(`${BASE_URL}${ORDERS_PATH}`);
  await expect(page.getByTestId("order-operations-screen")).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId("order-plans-list")).toBeVisible({ timeout: 30_000 });
}

/** Assert the live chrome of the no-live leg (no endpoint configured). */
async function expectNoLiveChrome(page: Page) {
  const banner = page.getByTestId("live-stale-banner");
  await expect(banner).toBeVisible({ timeout: 30_000 });
  await expect(banner).toHaveAttribute("data-reason", "not-configured");
  await expect(banner).toContainText(/30 seconds/i);
  await expect(page.getByTestId("live-indicator")).toHaveAttribute("data-state", "disconnected");
}

test.describe("Studio order-operations (order-operations user)", () => {
  test("selects an order from the plan list and shows its plan graph and rolled-up order status", async ({
    page,
  }) => {
    test.skip(
      Boolean(LIVE_URL),
      "VITE_APPSYNC_EVENTS_URL is configured — the no-live assertions do not apply",
    );

    await signIn(page);
    await openOrders(page);

    // The no-live leg: the stale banner is present from the first load.
    await expectNoLiveChrome(page);

    // Select the order from the plan list through its pinned open link.
    await page.getByTestId(`order-plan-open-${ORDER_ID}`).click();
    await expect(page.getByTestId("order-detail-screen")).toBeVisible({ timeout: 30_000 });

    // The identifier arrives as the router param (never a hand-built URL string).
    expect(new URL(page.url()).pathname).toBe(`${ORDERS_PATH}/${ORDER_ID}`);
    await expect(page.getByTestId("order-detail-order-id")).toHaveText(ORDER_ID);

    // Rolled-up order status, verbatim from the orderStatus projection.
    await expect(page.getByTestId("order-status-panel")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("order-status-state")).toBeVisible();

    // The plan graph from retrieveProcessFlow's job[]: header + item cards.
    await expect(page.getByTestId("plan-graph")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("plan-generation")).toBeVisible();
    await expect(page.getByTestId("plan-state")).toBeVisible();
    await expect(page.locator('[data-testid^="plan-item-"]').first()).toBeVisible();
  });

  test("the open-by-identifier form rejects a hostile identifier without navigating", async ({
    page,
  }) => {
    await signIn(page);
    await openOrders(page);

    const input = page.getByTestId("order-open-input");
    await input.fill("..");
    await page.getByTestId("order-open-submit").click();

    const error = page.getByTestId("order-open-error");
    await expect(error).toBeVisible();
    await expect(error).toHaveAttribute("role", "alert");
    expect(new URL(page.url()).pathname).toBe(ORDERS_PATH);
    await expect(page.getByTestId("order-detail-screen")).toHaveCount(0);
  });
});

test.describe("Studio order-operations access-refused leg", () => {
  test("a non-role user sees access-refused with no order, plan or fallout data", async ({
    page,
  }) => {
    test.skip(
      !NONROLE_USERNAME || !NONROLE_PASSWORD,
      "non-role credentials not provided (GALAXY_E2E_NONROLE_USERNAME / GALAXY_E2E_NONROLE_PASSWORD)",
    );

    await signIn(page, NONROLE_USERNAME, NONROLE_PASSWORD);

    // The orders list renders the shared access-refused alert and no rows.
    await page.goto(`${BASE_URL}${ORDERS_PATH}`);
    await expect(page.getByTestId("access-refused")).toBeVisible({ timeout: 30_000 });
    await expect(page.locator('[data-testid^="order-plan-row-"]')).toHaveCount(0);
    await expect(page.getByTestId("order-plans-list")).toHaveCount(0);

    // The order detail route is refused too, with no graph, status or fallout.
    await page.goto(`${BASE_URL}${ORDERS_PATH}/${ORDER_ID}`);
    await expect(page.getByTestId("access-refused")).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("plan-graph")).toHaveCount(0);
    await expect(page.getByTestId("order-status-panel")).toHaveCount(0);
    await expect(page.getByTestId("order-fallout-panel")).toHaveCount(0);

    // The global fallout queue is refused too.
    await page.goto(`${BASE_URL}${FALLOUT_PATH}`);
    await expect(page.getByTestId("access-refused")).toBeVisible({ timeout: 30_000 });
    await expect(page.locator('[data-testid^="fallout-row-"]')).toHaveCount(0);
  });
});

test.describe("Studio order-operations live leg", () => {
  test("a delivered plan-item event updates the graph and a confirmed retry posts one Idempotency-Key", async ({
    page,
  }) => {
    test.skip(
      !LIVE_URL,
      "VITE_APPSYNC_EVENTS_URL is not configured — the live leg is skipped (the no-live leg is asserted above)",
    );

    /**
     * Injected live leg: intercept the AppSync Events Event API WebSocket with
     * a deterministic frame driver and patch the plan-projection re-read so the
     * event's invalidation converges on the completed item. This exercises the
     * delivered codec, provider, invalidation map and projection re-read end to
     * end without depending on a live producer.
     */
    const state: {
      target: { id: string; planId: string } | null;
      eventArmed: boolean;
    } = { target: null, eventArmed: false };
    let resolveTarget: ((value: { id: string; planId: string }) => void) | null = null;
    const targetReady = new Promise<{ id: string; planId: string }>((resolve) => {
      resolveTarget = resolve;
    });
    const orderChannel = `/orders/${ORDER_ID}`;

    await page.routeWebSocket(/\/event\/realtime/, (ws) => {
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
        if (frame.type === "subscribe" && frame.id) {
          ws.send(JSON.stringify({ type: "subscribe_success", id: frame.id }));
          if (frame.channel === orderChannel) {
            void targetReady.then((target) => {
              if (state.eventArmed) return;
              state.eventArmed = true;
              const envelope = {
                id: "evt-playwright-live-1",
                type: "galaxy.orchestration.PlanItemStateChangeEvent",
                subject: target.id,
                time: new Date().toISOString(),
                data: {
                  event: {
                    planItem: { id: target.id, planId: target.planId, state: "completed" },
                  },
                },
                correlationid: "corr-e2e-live",
                orderid: ORDER_ID,
              };
              ws.send(
                JSON.stringify({
                  type: "data",
                  id: frame.id,
                  event: [JSON.stringify(envelope)],
                }),
              );
            });
          }
          return;
        }
        if (frame.type === "unsubscribe") {
          ws.send(JSON.stringify({ type: "unsubscribe_success", id: frame.id }));
        }
      });
    });

    await page.route(
      /\/tmf-api\/processFlowManagement\/v4\/processFlow\/[^/?]+(?:\?.*)?$/,
      async (route) => {
        if (route.request().method() !== "GET") return route.continue();
        const response = await route.fetch();
        const body = (await response.json()) as {
          id?: string;
          job?: Array<{ id?: string; state?: string }>;
        };
        const planId = typeof body.id === "string" ? body.id : "";
        const jobs = Array.isArray(body.job) ? body.job : [];
        const candidate =
          jobs.find(
            (job) =>
              typeof job.id === "string" &&
              (job.state === "waiting" || job.state === "pending" || job.state === "running"),
          ) ?? jobs.find((job) => typeof job.id === "string");
        if (!state.target && planId && candidate?.id) {
          state.target = { id: candidate.id, planId };
          resolveTarget?.(state.target);
        }
        if (state.eventArmed && state.target && Array.isArray(body.job)) {
          for (const job of body.job) {
            if (job.id === state.target.id) job.state = "completed";
          }
        }
        await route.fulfill({ response, json: body });
      },
    );

    await signIn(page);
    await openOrders(page);
    await page.getByTestId(`order-plan-open-${ORDER_ID}`).click();
    await expect(page.getByTestId("order-detail-screen")).toBeVisible({ timeout: 30_000 });

    // The live session is connected (the indicator shows Live and the stale
    // banner is hidden) and the order channel is subscribed.
    await expect(page.getByTestId("live-indicator")).toHaveAttribute(
      "data-state",
      "connected",
      { timeout: 30_000 },
    );
    await expect(page.getByTestId("live-stale-banner")).toHaveCount(0);

    await expect.poll(() => state.target, { timeout: 30_000 }).not.toBeNull();
    const target = state.target;
    if (!target) throw new Error("the plan projection did not expose a job to complete");

    // The delivered PlanItemStateChangeEvent invalidates the plan/status keys
    // and the projection re-read shows the item completed without a reload.
    await expect(page.getByTestId(`plan-item-state-${target.id}`)).toHaveText(
      /completed/i,
      { timeout: 20_000 },
    );

    // Confirmed fallout retry: dialog testids + one Idempotency-Key per
    // confirmation, body {action} only.
    await page.goto(`${BASE_URL}${FALLOUT_PATH}`);
    await expect(page.getByTestId("fallout-queue-screen")).toBeVisible({ timeout: 30_000 });
    const rows = page.locator('[data-testid^="fallout-row-"]');
    const rowCount = await rows.count();
    test.skip(
      rowCount === 0,
      "no open fallout task is seeded in the environment — the confirmed retry leg needs one",
    );
    const rowTestId = (await rows.first().getAttribute("data-testid")) ?? "";
    const taskId = rowTestId.replace(/^fallout-row-/, "");
    await page.getByTestId(`fallout-action-retry-${taskId}`).click();
    await expect(page.getByTestId(`fallout-action-dialog-retry-${taskId}`)).toBeVisible();

    const requestPromise = page.waitForRequest(
      (req) => req.method() === "POST" && req.url().includes(`/falloutTask/${taskId}/actions`),
    );
    await page.getByTestId(`fallout-action-confirm-retry-${taskId}`).click();
    const request = await requestPromise;
    expect(
      request.headers()["idempotency-key"],
      "the confirmed action must carry an Idempotency-Key header",
    ).toBeTruthy();
    expect(request.postDataJSON()).toEqual({ action: "retry" });

    // The server accepts (status banner) or refuses (409/403 error banner);
    // either way the dialog closes and the projection refresh is triggered.
    await expect(
      page.getByTestId("fallout-action-status").or(page.getByTestId("fallout-action-error")),
    ).toBeVisible({ timeout: 20_000 });
    await expect(page.getByTestId(`fallout-action-dialog-retry-${taskId}`)).toHaveCount(0);
  });
});
