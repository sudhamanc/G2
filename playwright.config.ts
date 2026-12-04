import { defineConfig, devices } from "@playwright/test";

/**
 * Playwright configuration for the Galaxy e2e tests (tests/e2e/).
 *
 * The identity-access e2e (task 7.3) drives the **deployed** Cognito hosted
 * UI, so there is no local dev server to start — the test navigates straight
 * to the pool's authorize URL (resolved from infra/cdk-outputs.dev.json at
 * run time). The suite is skipped gracefully when the stack is not deployed
 * or the demo password is not provided (see the spec).
 *
 * Run after `npx playwright install` and a deploy (task 9.2):
 *
 *     npx playwright test
 */
export default defineConfig({
  testDir: "./tests/e2e",
  fullyParallel: true,
  retries: 0,
  reporter: [["list"]],
  use: {
    trace: "retain-on-failure",
    ...devices["Desktop Chrome"],
  },
});