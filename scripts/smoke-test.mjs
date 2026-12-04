#!/usr/bin/env node
/**
 * Galaxy post-deploy smoke test (add-platform-baseline tasks 4.2 and 4.3).
 *
 * Plain Node ESM + fetch, no dependencies. Resolves the health endpoint URL
 * from the first CLI argument or from infra/cdk-outputs.dev.json
 * (["Galaxy-dev-Baseline"]["HealthEndpointUrl"]), then polls GET until the
 * contract is satisfied or the timeout elapses.
 *
 * Success = HTTP 200 AND body.status === "ok" AND body.version is the opaque
 * build identifier (add-identity-access task 6.2): a 16-hex-char sha256
 * truncation of `git describe`, or the literal `0.0.0-dev` fallback — and
 * never a git SHA or `git describe` string (the TM-01 fingerprint finding the
 * opaque version closes). The request is made **without any token**: the
 * health probe must stay reachable unauthenticated (identity-access spec:
 * "Every platform API requires a valid access token — health-probe scenario").
 * This validates the contract in contracts/openapi/health.yaml, not just
 * reachability.
 *
 * Exit codes:
 *   0 — endpoint healthy per the contract
 *   1 — timeout: "health endpoint did not become healthy within <timeout>s"
 *       plus the last status seen
 *   2 — usage/config errors (missing outputs file or keys, invalid URL)
 *
 * Env: SMOKE_POLL_INTERVAL_S (default 5), SMOKE_TIMEOUT_S (default 120).
 *
 * TM-03 URL guard (threat model §3.4 T1): only https:// URLs whose host is an
 * API Gateway endpoint in us-east-2 (*.execute-api.us-east-2.amazonaws.com)
 * are accepted, so the smoke test can never be pointed at an arbitrary host
 * by a corrupted outputs file or a typo. `--allow-url` overrides the guard
 * for local testing only (e.g. a stub server on 127.0.0.1).
 */
import { readFileSync, existsSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const OUTPUTS_FILE = path.join(ROOT, 'infra', 'cdk-outputs.dev.json');
const STACK = 'Galaxy-dev-Baseline';
const OUTPUT_KEY = 'HealthEndpointUrl';
const REQUEST_TIMEOUT_MS = 10_000;

const POLL_INTERVAL_S = Number(process.env.SMOKE_POLL_INTERVAL_S ?? 5);
const TIMEOUT_S = Number(process.env.SMOKE_TIMEOUT_S ?? 120);

/**
 * The opaque build identifier (add-identity-access task 6.2, closes the
 * baseline TM-01 fingerprint finding): either the 16-hex-char sha256
 * truncation of `git describe` (infra/lib/build-version.ts) or the literal
 * `0.0.0-dev` fallback. A git SHA (40 hex chars) or a `git describe` string
 * (e.g. `v1.0.0-5-g1a2b3c4`) is a fingerprint leak and fails the smoke test.
 */
const OPAQUE_VERSION_PATTERN = /^(?:[0-9a-f]{16}|0\.0\.0-dev)$/;
const GIT_FINGERPRINT_PATTERN = /(?:\bg[0-9a-f]{7,}\b|\b[0-9a-f]{40}\b|^v\d+\.\d+\.\d+)/i;

function usageError(message) {
  console.error(`smoke test: ${message}`);
  process.exit(2);
}

const args = process.argv.slice(2);
const ALLOW_URL_FLAG = '--allow-url';
const allowUrl = args.includes(ALLOW_URL_FLAG);
const urlArg = args.find((a) => !a.startsWith('--'));

/** TM-03 URL guard (threat model §3.4 T1): only us-east-2 API Gateway endpoints. */
const ALLOWED_HOST_PATTERN = /^([a-z0-9][a-z0-9-]*\.)*execute-api\.us-east-2\.amazonaws\.com$/i;

function assertAllowedUrl(url) {
  if (allowUrl) {
    console.log(`smoke test: URL guard bypassed via ${ALLOW_URL_FLAG} (local testing only)`);
    return;
  }
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    usageError(`TM-03 URL guard: '${url}' is not a parseable URL`);
  }
  if (parsed.protocol !== 'https:') {
    usageError(
      `TM-03 URL guard: only https:// URLs are accepted, got '${url}'. ` +
        `Pass ${ALLOW_URL_FLAG} to override (local testing only).`,
    );
  }
  if (!ALLOWED_HOST_PATTERN.test(parsed.hostname)) {
    usageError(
      `TM-03 URL guard: host '${parsed.hostname}' is not an API Gateway endpoint in ` +
        `us-east-2 (*.execute-api.us-east-2.amazonaws.com). Pass ${ALLOW_URL_FLAG} to ` +
        `override (local testing only).`,
    );
  }
}

function resolveUrl() {
  if (urlArg !== undefined) return urlArg;

  if (!existsSync(OUTPUTS_FILE)) {
    usageError(
      `outputs file not found: ${OUTPUTS_FILE}\n` +
        `Deploy first (npx cdk deploy Galaxy-dev-Baseline --outputs-file infra/cdk-outputs.dev.json) ` +
        `or pass the health URL as the first argument.`,
    );
  }
  let outputs;
  try {
    outputs = JSON.parse(readFileSync(OUTPUTS_FILE, 'utf8'));
  } catch (err) {
    usageError(`could not parse ${OUTPUTS_FILE}: ${err.message}`);
  }
  const url = outputs?.[STACK]?.[OUTPUT_KEY];
  if (typeof url !== 'string' || url === '') {
    usageError(
      `'${OUTPUT_KEY}' not found for stack '${STACK}' in ${OUTPUTS_FILE} — ` +
        `the stack may not have been deployed.`,
    );
  }
  return url;
}

const url = resolveUrl();
assertAllowedUrl(url);
console.log(`smoke test: polling ${url} (interval ${POLL_INTERVAL_S}s, timeout ${TIMEOUT_S}s)`);

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Walk the fetch error chain for the most specific detail (e.g. ECONNREFUSED). */
function describeError(err) {
  let detail = null;
  for (let e = err; e; e = e.cause) {
    if (typeof e.code === 'string' && e.code !== '') return e.code;
    if (typeof e.message === 'string' && e.message !== '' && e.message !== 'fetch failed') {
      detail = e.message;
    }
  }
  return detail ?? err?.message ?? 'unknown error';
}

const deadline = Date.now() + TIMEOUT_S * 1000;
let lastStatus = 'no request completed yet';

while (Date.now() < deadline) {
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
    let response;
    try {
      response = await fetch(url, { signal: controller.signal });
    } finally {
      clearTimeout(timer);
    }

    if (response.status === 200) {
      let body = null;
      try {
        body = await response.json();
      } catch {
        body = null;
      }
      if (
        body !== null &&
        typeof body === 'object' &&
        body.status === 'ok' &&
        typeof body.version === 'string' &&
        body.version.length > 0
      ) {
        // Task 6.2: the version must be the opaque build identifier, never a
        // git SHA or `git describe` string (TM-01 fingerprint guard).
        if (!OPAQUE_VERSION_PATTERN.test(body.version)) {
          const leak = GIT_FINGERPRINT_PATTERN.test(body.version)
            ? ' (looks like a git SHA / git describe — fingerprint leak)'
            : '';
          lastStatus =
            `HTTP 200 but version "${body.version}" is not an opaque build ` +
            `identifier (expected 16 hex chars or "0.0.0-dev")${leak}`;
        } else {
          console.log(
            `smoke test passed: HTTP 200, status "ok", opaque version "${body.version}"`,
          );
          process.exit(0);
        }
      } else {
        lastStatus = `HTTP 200 but body failed contract validation: ${JSON.stringify(body)?.slice(0, 200) ?? '<unparseable>'}`;
      }
    } else {
      lastStatus = `HTTP ${response.status}`;
    }
  } catch (err) {
    lastStatus = `request failed: ${describeError(err)}`;
  }

  const remaining = deadline - Date.now();
  if (remaining <= 0) break;
  await sleep(Math.min(POLL_INTERVAL_S * 1000, remaining));
}

console.error(`health endpoint did not become healthy within ${TIMEOUT_S}s`);
console.error(`last status seen: ${lastStatus}`);
process.exit(1);