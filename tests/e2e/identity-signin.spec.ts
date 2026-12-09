/**
 * Playwright e2e — hosted-UI PKCE sign-in against the deployed pool
 * (add-identity-access task 7.3).
 *
 * This is the **browser-dependent path** of the sign-in requirement
 * ("Users sign in through the authorization-code and PKCE flow — Successful
 * sign-in issues tokens"). It drives the real Cognito hosted UI in a browser:
 *
 *   1. build an authorization-code + PKCE (S256) request for the public
 *      `galaxy-dev-web` client;
 *   2. sign in as the seeded PM user (`galaxy-pm`) in the hosted UI;
 *   3. capture the authorization code from the redirect;
 *   4. exchange it for tokens (S256 verifier);
 *   5. assert the issued **access token identifies the user** (`sub`) and
 *      **lists the user's roles** (`cognito:groups` contains
 *      `customerProjectManager`).
 *
 * It runs **after the deploy stage** (task 9.2) against the deployed pool, so
 * it is skipped unless the identity stack is deployed and the PM password is
 * provided. The password is read from **Secrets Manager at run time** by the
 * runner and passed in as `GALAXY_DEMO_PM_PASSWORD` — it is never hard-coded
 * (threat model TM-06).
 *
 * Run (after `npx playwright install` and a deploy):
 *
 *     GALAXY_DEMO_PM_PASSWORD="$(aws secretsmanager get-secret-value \
 *       --secret-id galaxy/dev/identity/pm-user-password --query SecretString \
 *       --output text --profile aws-toolkit)" \
 *       npx playwright test tests/e2e/identity-signin.spec.ts
 *
 * The hosted-UI form field names below match the Cognito managed login page
 * for a username-based pool; adjust the selectors here if the pool's sign-in
 * alias differs (recorded as a deploy-stage verification item).
 */

import { test, expect } from "@playwright/test";
import { readFileSync, existsSync } from "node:fs";
import { resolve } from "node:path";
import { createHash, randomBytes } from "node:crypto";

const ROOT = resolve(__dirname, "..", "..");
const OUTPUTS_FILE = resolve(ROOT, "infra", "cdk-outputs.dev.json");
const STACK = "Galaxy-dev-Identity";

/** The PKCE client's demo redirect (infra/lib/identity-stack.ts DEMO_CALLBACK_URL). */
const CALLBACK_URL = "https://galaxy-dev.example.com/oauth2/idpresponse";
/** OAuth scopes the PKCE client is allowed (stack: openid, email, profile). */
const SCOPES = "openid email profile";
/** The seeded PM user (infra/lambda/seed PM_USERNAME). */
const PM_USERNAME = "galaxy-pm";
/** The role the PM user is seeded with (Cognito group). */
const PM_ROLE = "customerProjectManager";

interface IdentityConfig {
  domain: string;
  clientId: string;
}

/** Resolve the deployed pool config from the CDK outputs; null if not deployed. */
function loadConfig(): IdentityConfig | null {
  if (!existsSync(OUTPUTS_FILE)) return null;
  try {
    const data = JSON.parse(readFileSync(OUTPUTS_FILE, "utf8"));
    const stack = data?.[STACK];
    if (!stack?.UserPoolDomain || !stack?.UserPoolClientId) return null;
    // The UserPoolDomain output is the domain *prefix*; the hosted UI lives at
    // "<prefix>.auth.<region>.amazoncognito.com" (as scripts/demo-identity-access.py).
    const region = process.env.AWS_DEFAULT_REGION || "us-east-2";
    let domain = String(stack.UserPoolDomain);
    if (!domain.includes(".amazoncognito.com")) {
      domain = `${domain}.auth.${region}.amazoncognito.com`;
    }
    return { domain, clientId: String(stack.UserPoolClientId) };
  } catch {
    return null;
  }
}

/** base64url-encode a buffer (no padding), per RFC 7636. */
function b64url(buf: Buffer): string {
  return buf.toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** Decode a JWT's payload claims (no verification — the API verifies; the test
 * only reads the claims to assert identity and roles). */
function decodeJwtClaims(token: string): Record<string, unknown> {
  const [, payload] = token.split(".");
  const padded = payload.replace(/-/g, "+").replace(/_/g, "/");
  return JSON.parse(Buffer.from(padded, "base64").toString("utf8"));
}

// Resolved at collection time so the suite skips **without launching a
// browser** when the pool is not deployed or the password is not provided
// (a describe-level test.skip is decided before the page/request fixtures).
const config = loadConfig();
const password = process.env.GALAXY_DEMO_PM_PASSWORD;
const skipReason = !config
  ? "Galaxy-dev-Identity is not deployed — run after task 9.2"
  : !password
    ? "GALAXY_DEMO_PM_PASSWORD is not set — read it from Secrets Manager " +
      "(galaxy/dev/identity/pm-user-password) at run time and export it"
    : "";

test.describe("hosted-UI PKCE sign-in (deployed pool)", () => {
  test.skip(Boolean(skipReason), skipReason);

  test("successful sign-in issues a token that identifies the user and lists roles", async ({
    page,
    request,
  }) => {
    // The describe-level skip guarantees config and password are set.
    const cfg = config as IdentityConfig;
    const pmPassword = password as string;

    // --- PKCE (S256) ------------------------------------------------------
    const verifier = b64url(randomBytes(32));
    const challenge = b64url(createHash("sha256").update(verifier).digest());
    const state = b64url(randomBytes(8));

    const authorizeUrl =
      `https://${cfg.domain}/login?` +
      new URLSearchParams({
        response_type: "code",
        client_id: cfg.clientId,
        redirect_uri: CALLBACK_URL,
        scope: SCOPES,
        code_challenge: challenge,
        code_challenge_method: "S256",
        state,
      }).toString();

    // --- sign in through the hosted UI ------------------------------------
    await page.goto(authorizeUrl);
    await page.fill('input[name="username"]', PM_USERNAME);
    await page.fill('input[name="password"]', pmPassword);
    await page.click('input[name="signInSubmitButton"], button[type="submit"]');

    // The browser lands on the (dead) demo callback page carrying ?code=...
    await page.waitForURL((url) => url.href.startsWith(CALLBACK_URL), {
      timeout: 30_000,
    });
    const code = new URL(page.url()).searchParams.get("code");
    expect(code, "the redirect carried no authorization code").toBeTruthy();

    // --- exchange the code for tokens (S256 verifier) ---------------------
    const tokenResponse = await request.post(
      `https://${cfg.domain}/oauth2/token`,
      {
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        form: {
          grant_type: "authorization_code",
          client_id: cfg.clientId,
          code: code as string,
          redirect_uri: CALLBACK_URL,
          code_verifier: verifier,
        },
      },
    );
    expect(tokenResponse.ok(), `token exchange failed: ${tokenResponse.status()}`).toBeTruthy();
    const tokens = (await tokenResponse.json()) as {
      access_token?: string;
      refresh_token?: string;
    };
    expect(tokens.access_token, "no access_token issued").toBeTruthy();
    expect(tokens.refresh_token, "no refresh_token issued").toBeTruthy();

    // --- the access token identifies the user and lists the roles ---------
    const claims = decodeJwtClaims(tokens.access_token as string);
    expect(claims.sub, "the access token does not identify a user").toBeTruthy();
    expect(claims.token_use).toBe("access");
    const groups = claims["cognito:groups"];
    expect(
      Array.isArray(groups) && groups.includes(PM_ROLE),
      `the access token does not list the ${PM_ROLE} role (groups: ${JSON.stringify(groups)})`,
    ).toBeTruthy();
  });
});