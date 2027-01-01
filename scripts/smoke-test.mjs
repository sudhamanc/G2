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
 * Env: SMOKE_POLL_INTERVAL_S (default 2), SMOKE_TIMEOUT_S (default 120).
 *
 * TM-03 URL guard (threat model §3.4 T1): only https:// URLs whose host is an
 * API Gateway endpoint in us-east-2 (*.execute-api.us-east-2.amazonaws.com)
 * are accepted, so the smoke test can never be pointed at an arbitrary host
 * by a corrupted outputs file or a typo. `--allow-url` overrides the guard
 * for local testing only (e.g. a stub server on 127.0.0.1).
 */
import { execFileSync } from 'node:child_process';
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

const POLL_INTERVAL_S = Number(process.env.SMOKE_POLL_INTERVAL_S ?? 2);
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
// Start polling quickly after a deploy (the API can be ready within a few
// hundred ms) and back off to the configured interval, instead of waiting a
// full interval after the first miss.
const POLL_INTERVAL_MS = POLL_INTERVAL_S * 1000;
const INITIAL_POLL_MS = Math.min(250, POLL_INTERVAL_MS);
let pollDelayMs = INITIAL_POLL_MS;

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
  await sleep(Math.min(pollDelayMs, remaining));
  pollDelayMs = Math.min(POLL_INTERVAL_MS, Math.max(INITIAL_POLL_MS, pollDelayMs * 2));
}

if (!healthPassed) {
  console.error(`health endpoint did not become healthy within ${TIMEOUT_S}s`);
  console.error(`last status seen: ${lastStatus}`);
  process.exit(1);
}
console.log(healthMessage);

// --- unauthenticated TMF 401 probes (event-hub, product-catalog, service-catalog) ---
// The health endpoint is unaffected by these probes (it already passed above);
// each probe confirms its API rejects an unauthenticated call with a TMF 401.
// The probes are independent, so run them concurrently instead of serially.
const probes = [];

const hubUrl = resolveHubUrl();
if (hubUrl) {
  assertAllowedUrl(hubUrl);
  probes.push({
    name: 'event-hub',
    probeUrl: `${hubUrl.replace(/\/$/, '')}${HUB_PROBE_PATH}`,
  });
} else {
  console.log(
    'smoke test: skipping event-hub 401 probe (no hub URL resolved — pass --hub-url or deploy Galaxy-dev-EventHub)',
  );
}

const catalogUrl = resolveCatalogUrl();
if (catalogUrl) {
  assertAllowedUrl(catalogUrl);
  probes.push({
    name: 'product-catalog',
    probeUrl: `${catalogUrl.replace(/\/$/, '')}${CATALOG_PROBE_PATH}`,
  });
} else {
  console.log(
    'smoke test: skipping product-catalog 401 probe (no catalog URL resolved — pass --catalog-url or deploy Galaxy-dev-ProductCatalog)',
  );
}

const serviceCatalogUrl = resolveServiceCatalogUrl();
if (serviceCatalogUrl) {
  assertAllowedUrl(serviceCatalogUrl);
  probes.push({
    name: 'service-catalog',
    probeUrl: `${serviceCatalogUrl.replace(/\/$/, '')}${SERVICE_CATALOG_PROBE_PATH}`,
  });
} else {
  console.log(
    'smoke test: skipping service-catalog 401 probe (no service-catalog URL resolved — pass --service-catalog-url or deploy Galaxy-dev-ServiceCatalog)',
  );
}

for (const probe of probes) {
  console.log(`smoke test: probing ${probe.name} unauthenticated 401 at ${probe.probeUrl}`);
}
const probeResults = await Promise.all(
  probes.map(async (probe) => ({ probe, result: await checkTmf401(probe.probeUrl) })),
);
for (const { probe, result } of probeResults) {
  if (!result.ok) {
    console.error(`smoke test: ${probe.name} 401 probe failed: ${result.detail}`);
    process.exit(1);
  }
  console.log(
    `smoke test: ${probe.name} unauthenticated call → TMF 401 (${result.detail}) ✓`,
  );
}

// --- add-intake-routing-and-agreement checks (task 10.1) ---
// The four deploy-smoke checks the change's design › Migration Plan requires:
//
//  1. the `kind=agreement` filter returns the agreement-system registry entry
//     (the registration script seeded it — scripts/register-agreement-simulator.py);
//  2. a MIS-ROUTED submission (tpl-misrouted-12site — 12 sites, no agreement
//     reference) is REJECTED with the TMF 400 IntakeRoutingRejected naming the
//     fired site-count rule (recorded by the simulator, never retried);
//  3. an AGREEMENT-PATH submission (tpl-agreement-5site — carries
//     agreementReference → agr-1, quantity within the contracted value) is
//     ACCEPTED (the order records intakePath=agreement + the reference);
//  4. the hub `/invoke` seam performs the path-parameter substitution: a
//     getAgreement invoke with payload {agreementId} resolves the {id}
//     placeholder and returns the TMF651 agreement (completion sync).
//
// The checks authenticate as the admin user (Cognito USER_PASSWORD_AUTH, the
// demo-script pattern) and, for the seam invoke, as the product-ordering M2M
// client (client credentials; the secret is read from Secrets Manager at run
// time — never hard-coded, TM-06). The simulator's targetUrl is pointed at
// ProductOrdering for the two submission checks and restored to the
// OrderIntakeStub afterwards (config-only seam, no deploy). Every URL passes
// the TM-03 guard. Skipped (with a note) when the required stack outputs are
// absent — the script stays usable on a partial dev environment.

const CPQ_STACK = 'Galaxy-dev-CpqSimulator';
const PRODUCT_ORDERING_STACK = 'Galaxy-dev-ProductOrdering';
const STUB_STACK_AGREEMENT = 'Galaxy-dev-OrderIntakeStub';
const INTEGRATION_HUB_STACK = 'Galaxy-dev-IntegrationHub';
const COMPONENT_IDENTITIES_STACK = 'Galaxy-dev-ComponentIdentities';
const ADMIN_USERNAME = 'galaxy-admin';
const ADMIN_PASSWORD_SECRET = 'galaxy/dev/identity/admin-user-password';
const PO_M2M_SECRET = 'galaxy/dev/product-ordering/m2m-client-secret';
const HUB_MGMT_BASE = '/tmf-api/integrationHubManagement/v5';
const SIM_CONTROL_BASE = '/_sim/cpq';
const AGREEMENT_SYSTEM_ID = 'agreement-system';

const AWS_PROFILE = process.env.AWS_PROFILE ?? 'aws-toolkit';
const AWS_REGION = process.env.AWS_REGION ?? 'us-east-2';

/** Run a read-only aws CLI call (the secrets + Cognito sign-in only). */
function awsCli(args) {
  return execFileSync('aws', [...args, '--profile', AWS_PROFILE, '--region', AWS_REGION], {
    encoding: 'utf8',
    maxBuffer: 4 * 1024 * 1024,
  }).trim();
}

function tmfDetail(body) {
  if (body && typeof body === 'object') {
    return `code=${body.code ?? '?'} reason=${body.reason ?? '?'} message=${String(body.message ?? '').slice(0, 160)}`;
  }
  return JSON.stringify(body)?.slice(0, 200) ?? '<none>';
}

async function runAgreementChecks() {
  const cpqUrl = outputs?.[CPQ_STACK]?.ApiEndpoint;
  const poUrl = outputs?.[PRODUCT_ORDERING_STACK]?.ApiEndpoint;
  const hubUrl = outputs?.[INTEGRATION_HUB_STACK]?.ApiUrl;
  const webClientId = outputs?.['Galaxy-dev-Identity']?.UserPoolClientId;
  const publisherIdsRaw = outputs?.[COMPONENT_IDENTITIES_STACK]?.PublisherClientIds;
  const missing = [
    ['Galaxy-dev-CpqSimulator/ApiEndpoint', cpqUrl],
    ['Galaxy-dev-ProductOrdering/ApiEndpoint', poUrl],
    ['Galaxy-dev-IntegrationHub/ApiUrl', hubUrl],
    ['Galaxy-dev-Identity/UserPoolClientId', webClientId],
    ['Galaxy-dev-ComponentIdentities/PublisherClientIds', publisherIdsRaw],
  ].filter(([, value]) => typeof value !== 'string' || value === '');
  if (missing.length > 0) {
    console.log(
      `smoke test: skipping agreement-path checks (missing outputs: ${missing.map(([name]) => name).join(', ')})`,
    );
    return;
  }
  for (const [name, value] of [
    ['CpqSimulator', cpqUrl],
    ['ProductOrdering', poUrl],
    ['IntegrationHub', hubUrl],
  ]) {
    assertAllowedUrl(value);
  }
  console.log('smoke test: running the add-intake-routing-and-agreement checks (task 10.1)');

  // --- the admin token (USER_PASSWORD_AUTH — the demo-script pattern) ---
  const adminPassword = awsCli([
    'secretsmanager',
    'get-secret-value',
    '--secret-id',
    ADMIN_PASSWORD_SECRET,
    '--query',
    'SecretString',
    '--output',
    'text',
  ]);
  const authOut = JSON.parse(
    awsCli([
      'cognito-idp',
      'initiate-auth',
      '--auth-flow',
      'USER_PASSWORD_AUTH',
      '--client-id',
      webClientId,
      '--auth-parameters',
      `USERNAME=${ADMIN_USERNAME},PASSWORD=${adminPassword}`,
    ]),
  );
  const adminToken = authOut?.AuthenticationResult?.AccessToken;
  if (typeof adminToken !== 'string' || adminToken === '') {
    console.error('smoke test: admin sign-in returned no AccessToken');
    process.exit(1);
  }

  const cpqBase = cpqUrl.replace(/\/$/, '');
  const hubBase = hubUrl.replace(/\/$/, '');

  /** One admin-authenticated control-API call → { status, body }. */
  async function cpqCall(method, apiPath, body, idempotencyKey) {
    const headers = { Accept: 'application/json', 'X-Correlation-Id': crypto.randomUUID() };
    if (adminToken) headers.Authorization = `Bearer ${adminToken}`;
    if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const response = await fetch(`${cpqBase}${apiPath}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const raw = await response.text();
    let parsed = null;
    try {
      parsed = raw === '' ? null : JSON.parse(raw);
    } catch {
      parsed = raw;
    }
    return { status: response.status, body: parsed };
  }

  /** Submit one template through the simulator and await the terminal record. */
  async function submitTemplate(templateId) {
    const idem = `smoke-${templateId}-${crypto.randomUUID()}`;
    const created = await cpqCall(
      'POST',
      `${SIM_CONTROL_BASE}/submissions`,
      { channel: 'sync', templateId },
      idem,
    );
    if (created.status !== 201 || typeof created.body !== 'object') {
      return { ok: false, detail: `submission create returned HTTP ${created.status}: ${tmfDetail(created.body)}` };
    }
    // Sync submissions are processed inline: the 201 record already carries
    // the terminal state. Poll briefly anyway (an accepted-but-pending record
    // must not be misread).
    let record = created.body;
    const deadline = Date.now() + 60_000;
    while (
      typeof record?.status === 'string' &&
      !['completed', 'failed', 'rejected'].includes(record.status) &&
      Date.now() < deadline
    ) {
      await sleep(2_000);
      const fetched = await cpqCall('GET', `${SIM_CONTROL_BASE}/submissions/${record.id}`);
      if (fetched.status === 200 && typeof fetched.body === 'object') record = fetched.body;
    }
    return { ok: true, record };
  }

  let agreementFailures = 0;

  // --- check 1: the kind=agreement filter returns agreement-system ---
  {
    const query = new URLSearchParams({ kind: 'agreement', limit: '100' });
    const response = await fetch(`${hubBase}${HUB_MGMT_BASE}/integrationSystem?${query}`, {
      headers: { Accept: 'application/json', Authorization: `Bearer ${adminToken}` },
    });
    const body = await response.json().catch(() => null);
    const entries = Array.isArray(body?.integrationSystem) ? body.integrationSystem : [];
    const ids = entries.map((entry) => entry?.id);
    if (response.status === 200 && ids.includes(AGREEMENT_SYSTEM_ID)) {
      console.log(
        `smoke test: kind=agreement filter returns '${AGREEMENT_SYSTEM_ID}' (${entries.length} entries) ✓`,
      );
    } else {
      agreementFailures += 1;
      console.error(
        `smoke test: kind=agreement filter check failed: HTTP ${response.status}, ids=${JSON.stringify(ids).slice(0, 200)} (run scripts/register-agreement-simulator.py?)`,
      );
    }
  }

  // --- point the simulator at ProductOrdering (config-only seam) ---
  const repointed = await cpqCall('PUT', `${SIM_CONTROL_BASE}/config`, { targetUrl: poUrl });
  if (repointed.status !== 200) {
    agreementFailures += 1;
    console.error(
      `smoke test: PUT /config targetUrl returned HTTP ${repointed.status}: ${tmfDetail(repointed.body)}`,
    );
  } else {
    console.log(`smoke test: simulator targetUrl pointed at ProductOrdering ✓`);
  }

  // --- seed the demo agreements (idempotent; creates agr-1/2/3) ---
  const seeded = await cpqCall('POST', `${SIM_CONTROL_BASE}/seed`, {}, `smoke-seed-${crypto.randomUUID()}`);
  if (seeded.status >= 300) {
    agreementFailures += 1;
    console.error(`smoke test: POST /seed returned HTTP ${seeded.status}: ${tmfDetail(seeded.body)}`);
  } else {
    console.log('smoke test: demo agreements seeded (agr-1 active, agr-2 suspended, agr-3 cust-1) ✓');
  }

  // --- check 2: mis-routed submission is REJECTED (site-count rule) ---
  {
    const result = await submitTemplate('tpl-misrouted-12site');
    if (!result.ok) {
      agreementFailures += 1;
      console.error(`smoke test: mis-routed submission failed: ${result.detail}`);
    } else {
      const record = result.record;
      const body = record.responseBody;
      const rejected =
        record.status === 'rejected' &&
        record.responseStatus === 400 &&
        body?.reason === 'IntakeRoutingRejected';
      if (rejected) {
        console.log(
          `smoke test: mis-routed 12-site submission → recorded rejected (400 IntakeRoutingRejected: ${String(body?.message ?? '').slice(0, 120)}) ✓`,
        );
      } else {
        agreementFailures += 1;
        console.error(
          `smoke test: mis-routed submission expected recorded 400 IntakeRoutingRejected, got status=${record.status} responseStatus=${record.responseStatus} body=${tmfDetail(body)}`,
        );
      }
    }
  }

  // --- check 3: agreement-path submission is ACCEPTED ---
  {
    const result = await submitTemplate('tpl-agreement-5site');
    if (!result.ok) {
      agreementFailures += 1;
      console.error(`smoke test: agreement-path submission failed: ${result.detail}`);
    } else {
      const record = result.record;
      const body = record.responseBody;
      const accepted =
        record.status === 'completed' &&
        typeof record.orderId === 'string' &&
        record.orderId !== '' &&
        body?.intakePath === 'agreement' &&
        body?.agreementReference?.id === 'agr-1';
      if (accepted) {
        console.log(
          `smoke test: agreement-path submission → completed, order ${record.orderId} recorded intakePath=agreement + agreementReference agr-1 ✓`,
        );
      } else {
        agreementFailures += 1;
        console.error(
          `smoke test: agreement-path submission expected completed order with intakePath=agreement + agr-1, got status=${record.status} orderId=${record.orderId} responseStatus=${record.responseStatus} body=${tmfDetail(body)}`,
        );
      }
    }
  }

  // --- restore the simulator target to the stub (leave the env as found) ---
  const stubUrl = outputs?.[STUB_STACK_AGREEMENT]?.ApiEndpoint;
  if (typeof stubUrl === 'string' && stubUrl !== '') {
    const restored = await cpqCall('PUT', `${SIM_CONTROL_BASE}/config`, { targetUrl: stubUrl });
    if (restored.status === 200) {
      console.log('smoke test: simulator targetUrl restored to the OrderIntakeStub ✓');
    } else {
      console.error(
        `smoke test: WARNING — restoring the simulator targetUrl failed (HTTP ${restored.status}); the simulator still points at ProductOrdering`,
      );
    }
  }

  // --- check 4: the hub /invoke seam substitutes the path parameter ---
  // (independent of the simulator target, so it runs even when the restore
  // failed — but it needs the product-ordering M2M identity.)
  {
    try {
      const publisherIds = JSON.parse(publisherIdsRaw);
      const poClientId = publisherIds?.['product-ordering'];
      if (typeof poClientId !== 'string' || poClientId === '') {
        throw new Error('PublisherClientIds has no product-ordering entry');
      }
      const poSecret = awsCli([
        'secretsmanager',
        'get-secret-value',
        '--secret-id',
        PO_M2M_SECRET,
        '--query',
        'SecretString',
        '--output',
        'text',
      ]);
      const tokenResponse = await fetch(
        `https://${outputs['Galaxy-dev-Identity'].UserPoolDomain}.auth.${AWS_REGION}.amazoncognito.com/oauth2/token`,
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/x-www-form-urlencoded',
            Authorization: `Basic ${Buffer.from(`${poClientId}:${poSecret}`).toString('base64')}`,
          },
          body: 'grant_type=client_credentials',
        },
      );
      const tokenBody = await tokenResponse.json().catch(() => ({}));
      if (tokenResponse.status !== 200 || typeof tokenBody.access_token !== 'string') {
        throw new Error(`M2M token exchange failed: HTTP ${tokenResponse.status}`);
      }
      const invokeResponse = await fetch(`${hubBase}/invoke`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json',
          Authorization: `Bearer ${tokenBody.access_token}`,
          'X-Correlation-Id': crypto.randomUUID(),
        },
        body: JSON.stringify({
          systemId: AGREEMENT_SYSTEM_ID,
          operation: 'getAgreement',
          payload: { agreementId: 'agr-1' },
          idempotencyKey: `smoke-invoke-${crypto.randomUUID()}`,
          correlationId: crypto.randomUUID(),
        }),
      });
      const invokeBody = await invokeResponse.json().catch(() => null);
      const completed =
        invokeResponse.status === 200 &&
        invokeBody?.status === 'completed' &&
        invokeBody?.data?.id === 'agr-1';
      if (completed) {
        console.log(
          `smoke test: hub /invoke getAgreement(agreementId=agr-1) → completed with the TMF651 agreement (path-parameter substitution) ✓`,
        );
      } else {
        agreementFailures += 1;
        console.error(
          `smoke test: hub /invoke check failed: HTTP ${invokeResponse.status} body=${JSON.stringify(invokeBody)?.slice(0, 300)}`,
        );
      }
    } catch (err) {
      agreementFailures += 1;
      console.error(`smoke test: hub /invoke check failed: ${describeError(err)}`);
    }
  }

  if (agreementFailures > 0) {
    console.error(
      `smoke test: ${agreementFailures} agreement-path check(s) failed (task 10.1)`,
    );
    process.exit(1);
  }
  console.log('smoke test: all add-intake-routing-and-agreement checks passed ✓');
}

// These drive the deployed simulator, so a local stub run must not start them.
// The agreement and web-hosting checks touch different endpoints and run
// concurrently to shorten the post-deploy check.
if (!allowUrl) await Promise.all([runAgreementChecks(), runWebHostingChecks()]);

/**
 * The hosted web apps (add-web-hosting): each serves its page, its own settings
 * and its API paths, and the constants the sign-in client uses still match.
 */
async function runWebHostingChecks() {
  const hosting = outputs?.['Galaxy-dev-WebHosting'];
  if (!hosting) return console.log('smoke test: skipping the web apps (Galaxy-dev-WebHosting is not deployed)');
  const constants = readFileSync(path.join(ROOT, 'infra', 'lib', 'web-origins.ts'), 'utf8');
  const get = (url) => fetch(url, { signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) });
  const apps = [
    ['Studio', hosting.StudioUrl, 'STUDIO_ORIGIN', '/operations/orders', '/tmf-api/processFlowManagement/v4/processFlow'],
    ['Portal', hosting.PortalUrl, 'PORTAL_ORIGIN', '/projects/demo', '/tmf-api/projectManagement/v5/customerProject'],
  ];
  const failures = [];
  await Promise.all(
    apps.map(async ([name, url, constant, deepLink, api]) => {
      const check = (ok, what) => {
        if (!ok) failures.push(`${name}: ${what}`);
        else console.log(`smoke test: ${name} ${what} ✓`);
      };
      const page = await get(url + deepLink);
      const html = await page.text();
      check(page.status === 200 && html.includes('<div id="root">'), 'serves the app at a deep link');
      check(/frame-ancestors 'none'/.test(page.headers.get('content-security-policy') ?? ''), 'sends its security headers');
      const script = /src="(\/assets\/[^"]+)"/.exec(html)?.[1];
      // The remaining checks are independent of each other — issue them in
      // parallel instead of serially per app.
      const [scriptResponse, config, denied] = await Promise.all([
        script ? get(url + script) : Promise.resolve({ status: 0 }),
        get(`${url}/runtime-config.js`).then((r) => r.text()),
        get(url + api),
      ]);
      check(script && scriptResponse.status === 200, 'serves its script');
      check(config.includes(outputs['Galaxy-dev-Identity'].UserPoolClientId), 'has its sign-in settings');
      check(denied.status === 401, `passes API calls through (HTTP ${denied.status} without a token)`);
      check(constants.includes(`${constant}: string | null = '${url}'`), `address matches ${constant} in infra/lib/web-origins.ts`);
    }),
  );
  if (failures.length) {
    for (const f of failures) console.error(`smoke test: FAILED ${f}`);
    process.exit(1);
  }
}

process.exit(0);