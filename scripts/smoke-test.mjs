#!/usr/bin/env node
/**
 * Galaxy post-deploy smoke test (add-platform-baseline tasks 4.2 and 4.3;
 * event-hub probe added by add-event-hub task 6.5).
 *
 * Plain Node ESM + fetch, no dependencies. Resolves the health endpoint URL
 * from the first CLI argument or from infra/cdk-outputs.dev.json
 * (["Galaxy-dev-Baseline"]["HealthEndpointUrl"]), then polls GET until the
 * contract is satisfied or the timeout elapses.
 *
 * Event-hub 401 probe (task 6.5): once the health endpoint is healthy, the
 * script probes the event-hub API with an UNAUTHENTICATED GET on the hub
 * collection and requires a TMF-shaped 401 (non-empty `code` and `reason`) —
 * the hub is authenticated from day one (event-hub spec: "missing token is
 * rejected"). The health endpoint is unaffected by this probe. The hub URL is
 * resolved from `--hub-url`, else (only when the health URL came from the
 * outputs file) the EventHub stack's `EventHubApiUrl` output; when neither is
 * available the probe is skipped (a baseline-only deploy or a local run that
 * passed the health URL as an argument must never reach a real endpoint).
 *
 * Product-catalog 401 probe (add-product-catalog task 6.3): the same TMF-shaped
 * 401 probe against the product-catalog API's collection
 * (`GET /tmf-api/productCatalogManagement/v5/productSpecification`, no token —
 * product-catalog spec: "A caller without a token is unauthorized"). The
 * catalog URL is resolved from `--catalog-url`, else (only when the health URL
 * came from the outputs file) the ProductCatalog stack's `ApiEndpoint` output;
 * when neither is available the probe is skipped.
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
 *   0 — endpoint healthy per the contract (and the event-hub + product-catalog
 *       401 probes passed or were skipped)
 *   1 — health timeout ("health endpoint did not become healthy within
 *       <timeout>s" + the last status seen) OR a 401 probe failed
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
// add-event-hub (task 6.5): the event-hub stack + its API endpoint output, and
// the deployed base path the unauthenticated 401 probe targets.
const EVENT_HUB_STACK = 'Galaxy-dev-EventHub';
const EVENT_HUB_OUTPUT_KEY = 'EventHubApiUrl';
const HUB_PROBE_PATH = '/tmf-api/event/v4/hub';
// add-product-catalog (task 6.3): the product-catalog stack + its API endpoint
// output, and the deployed collection path the unauthenticated 401 probe
// targets (contract › servers: /tmf-api/productCatalogManagement/v5).
const PRODUCT_CATALOG_STACK = 'Galaxy-dev-ProductCatalog';
const PRODUCT_CATALOG_OUTPUT_KEY = 'ApiEndpoint';
const CATALOG_PROBE_PATH = '/tmf-api/productCatalogManagement/v5/productSpecification';
// add-service-catalog (task 6.4): the service-catalog stack + its API endpoint
// output, and the collection path the unauthenticated 401 probe targets
// (contract › servers: /tmf-api/serviceCatalogManagement/v5).
const SERVICE_CATALOG_STACK = 'Galaxy-dev-ServiceCatalog';
const SERVICE_CATALOG_OUTPUT_KEY = 'ApiEndpoint';
const SERVICE_CATALOG_PROBE_PATH = '/tmf-api/serviceCatalogManagement/v5/serviceSpecification';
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
const HUB_URL_FLAG = '--hub-url';
const CATALOG_URL_FLAG = '--catalog-url';
const SERVICE_CATALOG_URL_FLAG = '--service-catalog-url';
const allowUrl = args.includes(ALLOW_URL_FLAG);

/** Read a `--flag <value>` or `--flag=<value>` pair; null when absent. */
function getFlagValue(name) {
  const idx = args.indexOf(name);
  if (idx !== -1 && args[idx + 1] && !args[idx + 1].startsWith('--')) {
    return args[idx + 1];
  }
  const eq = args.find((a) => a.startsWith(`${name}=`));
  if (eq) return eq.slice(name.length + 1);
  return null;
}

const hubUrlArg = getFlagValue(HUB_URL_FLAG);
const catalogUrlArg = getFlagValue(CATALOG_URL_FLAG);
const serviceCatalogUrlArg = getFlagValue(SERVICE_CATALOG_URL_FLAG);

// The positional health URL: the first non-flag argument that is not the value
// of --hub-url or --catalog-url (so `--hub-url <value> --catalog-url <value>
// <health-url>` resolves all three correctly).
const urlArg = args.find(
  (a, i) =>
    !a.startsWith('--') &&
    args[i - 1] !== HUB_URL_FLAG &&
    args[i - 1] !== CATALOG_URL_FLAG &&
    args[i - 1] !== SERVICE_CATALOG_URL_FLAG,
);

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

// Load the outputs file once (when present); it feeds both the health URL and
// the event-hub URL resolution. A malformed file is a usage error.
let outputs = null;
if (existsSync(OUTPUTS_FILE)) {
  try {
    outputs = JSON.parse(readFileSync(OUTPUTS_FILE, 'utf8'));
  } catch (err) {
    usageError(`could not parse ${OUTPUTS_FILE}: ${err.message}`);
  }
}

function resolveHealthUrl() {
  if (urlArg !== undefined) return urlArg;

  if (!existsSync(OUTPUTS_FILE)) {
    usageError(
      `outputs file not found: ${OUTPUTS_FILE}\n` +
        `Deploy first (npx cdk deploy Galaxy-dev-Baseline --outputs-file infra/cdk-outputs.dev.json) ` +
        `or pass the health URL as the first argument.`,
    );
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

/**
 * The event-hub API URL for the unauthenticated 401 probe (task 6.5):
 *   --hub-url flag → use it;
 *   else, when the health URL came from the outputs file (no positional arg),
 *   the EventHub stack's EventHubApiUrl output;
 *   else null (the probe is skipped — e.g. a baseline-only deploy or a local
 *   run that passed the health URL as an argument, which must never reach a
 *   real endpoint).
 */
function resolveHubUrl() {
  if (hubUrlArg) return hubUrlArg;
  if (urlArg !== undefined) return null;
  const url = outputs?.[EVENT_HUB_STACK]?.[EVENT_HUB_OUTPUT_KEY];
  return typeof url === 'string' && url !== '' ? url : null;
}

/**
 * The product-catalog API URL for the unauthenticated 401 probe
 * (add-product-catalog task 6.3):
 *   --catalog-url flag → use it;
 *   else, when the health URL came from the outputs file (no positional arg),
 *   the ProductCatalog stack's ApiEndpoint output;
 *   else null (the probe is skipped — e.g. a deploy without the
 *   product-catalog stack, or a local run that passed the health URL as an
 *   argument, which must never reach a real endpoint).
 */
function resolveCatalogUrl() {
  if (catalogUrlArg) return catalogUrlArg;
  if (urlArg !== undefined) return null;
  const url = outputs?.[PRODUCT_CATALOG_STACK]?.[PRODUCT_CATALOG_OUTPUT_KEY];
  return typeof url === 'string' && url !== '' ? url : null;
}

/**
 * The service-catalog API URL for the unauthenticated 401 probe
 * (add-service-catalog task 6.4): same resolution rules as the product-catalog
 * probe (`--service-catalog-url`, else the ServiceCatalog stack's `ApiEndpoint`
 * output when the health URL came from the outputs file, else skipped).
 */
function resolveServiceCatalogUrl() {
  if (serviceCatalogUrlArg) return serviceCatalogUrlArg;
  if (urlArg !== undefined) return null;
  const url = outputs?.[SERVICE_CATALOG_STACK]?.[SERVICE_CATALOG_OUTPUT_KEY];
  return typeof url === 'string' && url !== '' ? url : null;
}

const url = resolveHealthUrl();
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

/**
 * The unauthenticated TMF-shaped 401 probe (add-event-hub task 6.5;
 * add-product-catalog task 6.3): GET the given URL with NO token; the
 * handler-side auth must reject it with a TMF-shaped 401 (non-empty `code`
 * and `reason`). Returns { ok, detail }.
 */
async function checkTmf401(probeUrl) {
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
    let response;
    try {
      response = await fetch(probeUrl, {
        signal: controller.signal,
        headers: { Accept: 'application/json' },
      });
    } finally {
      clearTimeout(timer);
    }
    if (response.status !== 401) {
      return { ok: false, detail: `expected HTTP 401, got ${response.status}` };
    }
    let body = null;
    try {
      body = await response.json();
    } catch {
      body = null;
    }
    if (
      body === null ||
      typeof body !== 'object' ||
      typeof body.code !== 'string' ||
      body.code === '' ||
      typeof body.reason !== 'string' ||
      body.reason === ''
    ) {
      const preview = JSON.stringify(body)?.slice(0, 200) ?? '<unparseable>';
      return {
        ok: false,
        detail: `401 body is not TMF-shaped (non-empty code/reason): ${preview}`,
      };
    }
    return { ok: true, detail: `code=${body.code} reason=${body.reason}` };
  } catch (err) {
    return { ok: false, detail: `request failed: ${describeError(err)}` };
  }
}

const deadline = Date.now() + TIMEOUT_S * 1000;
let lastStatus = 'no request completed yet';
let healthPassed = false;
let healthMessage = '';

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
          healthMessage =
            `smoke test passed: HTTP 200, status "ok", opaque version "${body.version}"`;
          healthPassed = true;
          break;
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

if (!healthPassed) {
  console.error(`health endpoint did not become healthy within ${TIMEOUT_S}s`);
  console.error(`last status seen: ${lastStatus}`);
  process.exit(1);
}
console.log(healthMessage);

// --- event-hub unauthenticated 401 probe (add-event-hub task 6.5) ---
// The health endpoint is unaffected by this probe (it already passed above);
// the probe confirms the hub rejects an unauthenticated call with a TMF 401.
const hubUrl = resolveHubUrl();
if (hubUrl) {
  assertAllowedUrl(hubUrl);
  const probeUrl = `${hubUrl.replace(/\/$/, '')}${HUB_PROBE_PATH}`;
  console.log(`smoke test: probing event-hub unauthenticated 401 at ${probeUrl}`);
  const result = await checkTmf401(probeUrl);
  if (!result.ok) {
    console.error(`smoke test: event-hub 401 probe failed: ${result.detail}`);
    process.exit(1);
  }
  console.log(`smoke test: event-hub unauthenticated call → TMF 401 (${result.detail}) ✓`);
} else {
  console.log(
    'smoke test: skipping event-hub 401 probe (no hub URL resolved — pass --hub-url or deploy Galaxy-dev-EventHub)',
  );
}

// --- product-catalog unauthenticated 401 probe (add-product-catalog task 6.3) ---
// Same pattern as the hub probe: an unauthenticated GET on the product-
// specification collection must return a TMF-shaped 401 (product-catalog spec:
// "A caller without a token is unauthorized").
const catalogUrl = resolveCatalogUrl();
if (catalogUrl) {
  assertAllowedUrl(catalogUrl);
  const probeUrl = `${catalogUrl.replace(/\/$/, '')}${CATALOG_PROBE_PATH}`;
  console.log(`smoke test: probing product-catalog unauthenticated 401 at ${probeUrl}`);
  const result = await checkTmf401(probeUrl);
  if (!result.ok) {
    console.error(`smoke test: product-catalog 401 probe failed: ${result.detail}`);
    process.exit(1);
  }
  console.log(
    `smoke test: product-catalog unauthenticated call → TMF 401 (${result.detail}) ✓`,
  );
} else {
  console.log(
    'smoke test: skipping product-catalog 401 probe (no catalog URL resolved — pass --catalog-url or deploy Galaxy-dev-ProductCatalog)',
  );
}

// --- service-catalog unauthenticated 401 probe (add-service-catalog task 6.4) ---
// An unauthenticated GET on the service-specification collection must return a
// TMF-shaped 401 (service-catalog spec: "Unauthenticated caller").
const serviceCatalogUrl = resolveServiceCatalogUrl();
if (serviceCatalogUrl) {
  assertAllowedUrl(serviceCatalogUrl);
  const probeUrl = `${serviceCatalogUrl.replace(/\/$/, '')}${SERVICE_CATALOG_PROBE_PATH}`;
  console.log(`smoke test: probing service-catalog unauthenticated 401 at ${probeUrl}`);
  const result = await checkTmf401(probeUrl);
  if (!result.ok) {
    console.error(`smoke test: service-catalog 401 probe failed: ${result.detail}`);
    process.exit(1);
  }
  console.log(
    `smoke test: service-catalog unauthenticated call → TMF 401 (${result.detail}) ✓`,
  );
} else {
  console.log(
    'smoke test: skipping service-catalog 401 probe (no service-catalog URL resolved — pass --service-catalog-url or deploy Galaxy-dev-ServiceCatalog)',
  );
}
process.exit(0);