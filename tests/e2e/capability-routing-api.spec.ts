/**
 * Playwright API-level e2e — the add-capability-registry demo story
 * (task 5.3; proposal › Demo story; design §10.5 row 5 / §15.5).
 *
 * There is **no UI screen** for this change: the test drives the deployed dev
 * APIs from ``infra/cdk-outputs.dev.json`` with Playwright's APIRequestContext
 * and asserts every demo-story leg from API responses (plan/job reads, manual
 * task reads, resolution queries, audit records):
 *
 *   1. the integration engineer registers two capabilities (run-suffixed
 *      ``activateService<run>`` / ``provisionDevice<run>``), two adapters
 *      (each bound to a registered system's declared operation) and an
 *      effective-dated routing rule R1 (ACME/US priority 20 -> adapter A);
 *   2. a published fulfillment pattern with two capability-target call steps
 *      (device -> provisionDevice<run>; activate -> activateService<run>,
 *      depending on device) is seeded through the catalog APIs, an order is
 *      placed and decomposed, and the plan is built — the ``activate`` job
 *      resolves by vendor context to adapter A / rule R1 with the same pattern
 *      version, while ``device`` resolves to the manual adapter (capability +
 *      manual + manualTaskId, no adapter ids);
 *   3. order operations sees exactly one open manual task with the order/site
 *      references and no completionData; the task waits and no external system
 *      is called (the manufacturer simulator work-record count is unchanged);
 *   4. the operator completes the task with a serial number — the task is
 *      completed, the job read reports the completionData (only there), the
 *      dependent ``activate`` job advances with the same pattern version, and
 *      a same-key retry returns the original 200 with no second event (audit
 *      record read shows one completed transition); a new key is 409;
 *   5. a new higher-priority rule R2 (ACME/US priority 10 -> adapter B,
 *      effective now) takes effect at its effective instant (resolution at an
 *      instant before R2 -> A; at/after R2 -> B); the in-flight order 1 keeps
 *      adapter A / rule R1 (pinned), while a new order 2 with the same context
 *      resolves to adapter B / rule R2 with the same patternId/patternVersion —
 *      no deploy and no new workflow;
 *   6. a fixed-system pattern (delivered ``system``/``operation``/``completionMode``
 *      target form) builds unchanged: its job reports no capability,
 *      adapterKind, adapterId, routingRuleId, systemId, operation or
 *      manualTaskId;
 *   7. authorization guardrails: a customerProjectManager token gets a 403
 *      TMF-shaped on hub create/read/resolution and on the manual-task routes;
 *      no token gets 401; the orchestration M2M token gets 200 on resolution
 *      and 403 on capability config.
 *
 * **Operator-gated (automatic deployment is OFF).** The suite skips with a
 * recorded reason unless ``infra/cdk-outputs.dev.json`` exists and the demo
 * tokens are provided in the environment (tokens are never hard-coded or
 * logged). The operator runs, after the approved dev deploy::
 *
 *     AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_capability_routing.py --legs 1,2,3,4,5
 *     GALAXY_E2E_IE_TOKEN=... GALAXY_E2E_OPS_TOKEN=... GALAXY_E2E_ADMIN_TOKEN=... \
 *       GALAXY_E2E_PM_TOKEN=... GALAXY_E2E_ORCH_M2M_TOKEN=... \
 *       npx playwright test tests/e2e/capability-routing-api.spec.ts
 *
 * The seeded catalog/registry resources use a run suffix because there is no
 * DELETE route for capabilities/adapters/routes by design (the smoke's
 * convention).
 */

import { test, expect } from "@playwright/test";
import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

const ROOT = resolve(__dirname, "..", "..");
const OUTPUTS_FILE = resolve(ROOT, "infra", "cdk-outputs.dev.json");

const HUB = "Galaxy-dev-IntegrationHub";
const ORCH = "Galaxy-dev-Orchestration";
const SC = "Galaxy-dev-ServiceCatalog";
const PC = "Galaxy-dev-ProductCatalog";
const PO = "Galaxy-dev-ProductOrdering";
const SO = "Galaxy-dev-ServiceOrdering";

interface DevConfig {
  hubBase: string;
  orchBase: string;
  scBase: string;
  pcBase: string;
  poBase: string;
  soBase: string;
  adminToken: string;
  ieToken: string;
  opsToken: string;
  pmToken: string;
  orchM2mToken: string;
  systemA: string;
  systemB: string;
  operationA?: string;
  operationB?: string;
}

/** Resolve the deployed endpoints and tokens; null when dev is unavailable. */
function loadConfig(): DevConfig | null {
  if (!existsSync(OUTPUTS_FILE)) return null;
  try {
    const data = JSON.parse(readFileSync(OUTPUTS_FILE, "utf8")) as Record<
      string,
      Record<string, string> | undefined
    >;
    const hub = data[HUB];
    const orch = data[ORCH];
    const sc = data[SC];
    const pc = data[PC];
    const po = data[PO];
    const so = data[SO];
    if (
      !hub?.ApiUrl ||
      !orch?.ApiEndpoint ||
      !sc?.ApiEndpoint ||
      !pc?.ApiEndpoint ||
      !po?.ApiEndpoint ||
      !so?.ApiEndpoint
    ) {
      return null;
    }
    const adminToken = process.env.GALAXY_E2E_ADMIN_TOKEN;
    const ieToken = process.env.GALAXY_E2E_IE_TOKEN;
    const opsToken = process.env.GALAXY_E2E_OPS_TOKEN;
    const pmToken = process.env.GALAXY_E2E_PM_TOKEN;
    const orchM2mToken = process.env.GALAXY_E2E_ORCH_M2M_TOKEN;
    if (!adminToken || !ieToken || !opsToken || !pmToken || !orchM2mToken) {
      return null;
    }
    return {
      hubBase: `${String(hub.ApiUrl).replace(/\/$/, "")}/tmf-api/integrationHubManagement/v5`,
      orchBase: `${String(orch.ApiEndpoint).replace(/\/$/, "")}/tmf-api/processFlowManagement/v4`,
      scBase: `${String(sc.ApiEndpoint).replace(/\/$/, "")}/tmf-api/serviceCatalogManagement/v5`,
      pcBase: `${String(pc.ApiEndpoint).replace(/\/$/, "")}/tmf-api/productCatalogManagement/v5`,
      poBase: `${String(po.ApiEndpoint).replace(/\/$/, "")}/tmf-api/productOrderingManagement/v5`,
      soBase: `${String(so.ApiEndpoint).replace(/\/$/, "")}/tmf-api/serviceOrderingManagement/v5`,
      adminToken,
      ieToken,
      opsToken,
      pmToken,
      orchM2mToken,
      systemA: process.env.GALAXY_E2E_SYSTEM_A ?? "cosmos",
      systemB: process.env.GALAXY_E2E_SYSTEM_B ?? "oso",
      operationA: process.env.GALAXY_E2E_OPERATION_A,
      operationB: process.env.GALAXY_E2E_OPERATION_B,
    };
  } catch {
    return null;
  }
}

const config = loadConfig();
const skipReason = !config
  ? "dev endpoints or demo tokens are unavailable — infra/cdk-outputs.dev.json " +
    "and GALAXY_E2E_{ADMIN,IE,OPS,PM,ORCH_M2M}_TOKEN are required; automatic " +
    "deployment is OFF (operator-gated smoke/e2e run after the approved dev deploy)"
  : "";

/** The run suffix makes the seeded registry/catalog data identifiable. */
const RUN = `E2E${Date.now().toString(36)}`;

const PATH = {
  capability: "/capability",
  adapter: "/capabilityAdapter",
  route: "/capabilityRoute",
  resolution: "/capabilityResolution",
  manualTask: "/manualTask",
  processFlow: "/processFlow",
  job: "/job",
  trigger: "/planBuildingTrigger",
  auditRecord: "/auditRecord",
};

const RETRY_ONCE = {
  maxAttempts: 1,
  initialInterval: "PT1S",
  backoffCoefficient: 1,
  maxInterval: "PT1S",
};

const CHARACTERISTIC_DEFS = [
  {
    name: "bandwidthMbps",
    valueType: "integer",
    required: true,
    constraints: { minValue: 10, maxValue: 1000 },
  },
  { name: "vendor", valueType: "string", required: false },
  { name: "country", valueType: "string", required: false },
];

function rfc3339(date: Date): string {
  return date.toISOString().replace(/\.\d{3}Z$/, "Z");
}

function newKey(): string {
  return `e2e-${RUN}-${crypto.randomUUID()}`;
}

class Api {
  constructor(
    private readonly request: import("@playwright/test").APIRequestContext,
  ) {}

  async call(
    method: "GET" | "POST" | "PATCH" | "PUT",
    url: string,
    token: string | null,
    options: {
      body?: unknown;
      idempotencyKey?: string;
      contentType?: string;
    } = {},
  ): Promise<{ status: number; body: unknown; headers: Record<string, string> }> {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (token) headers.Authorization = `Bearer ${token}`;
    if (options.idempotencyKey) headers["Idempotency-Key"] = options.idempotencyKey;
    if (options.body !== undefined) {
      headers["Content-Type"] = options.contentType ?? "application/json";
    }
    const response = await this.request.fetch(url, {
      method,
      headers,
      data: options.body,
      failOnStatusCode: false,
    });
    let parsed: unknown = null;
    const text = await response.text();
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        parsed = text;
      }
    }
    return { status: response.status(), body: parsed, headers: response.headers() };
  }

  async expectStatus(
    method: "GET" | "POST" | "PATCH" | "PUT",
    url: string,
    token: string | null,
    status: number,
    options: { body?: unknown; idempotencyKey?: string; contentType?: string } = {},
  ): Promise<unknown> {
    const result = await this.call(method, url, token, options);
    expect(result.status, `${method} ${url} body=${JSON.stringify(result.body)}`).toBe(
      status,
    );
    return result.body;
  }
}

type Json = Record<string, unknown>;

function asObject(value: unknown, label: string): Json {
  expect(typeof value, `${label} must be an object`).toBe("object");
  expect(value, `${label} must not be null`).toBeTruthy();
  return value as Json;
}

function asArray(value: unknown, label: string): Json[] {
  expect(Array.isArray(value), `${label} must be an array`).toBe(true);
  return value as Json[];
}

/** Resolve a registered system's declared operation (like the smoke). */
async function resolveSystem(
  api: Api,
  hubBase: string,
  adminToken: string,
  systemId: string,
  operationOverride?: string,
): Promise<{ systemId: string; operation: string; completion: string }> {
  const body = asObject(
    await api.expectStatus("GET", `${hubBase}/integrationSystem/${systemId}`, adminToken, 200),
    `integrationSystem ${systemId}`,
  );
  const operations = asArray(body.operations ?? [], "system.operations");
  const names = operations
    .map((op) => String(op.name ?? ""))
    .filter((name) => name.length > 0);
  expect(names.length, `system ${systemId} declares no operation`).toBeGreaterThan(0);
  const operation = operationOverride ?? names[0];
  expect(names.includes(operation), `system ${systemId} does not declare ${operation}`).toBe(
    true,
  );
  const declared = operations.find((op) => op.name === operation) ?? {};
  return {
    systemId,
    operation,
    completion: String(declared.completion ?? "sync"),
  };
}

function capabilityStep(
  id: string,
  capability: string,
  dependsOn: string[],
): Json {
  return {
    id,
    kind: "callSystem",
    capability,
    dependsOn,
    retryPolicy: RETRY_ONCE,
    timeout: "P1D",
    ponr: false,
  };
}

function fixedSystemStep(
  id: string,
  systemId: string,
  operation: string,
  completionMode: string,
  dependsOn: string[],
): Json {
  const step: Json = {
    id,
    kind: "callSystem",
    system: systemId,
    operation,
    completionMode,
    dependsOn,
    retryPolicy: RETRY_ONCE,
    timeout: "P1D",
    ponr: false,
  };
  if (completionMode === "poll") step.pollInterval = "PT60S";
  return step;
}

interface PatternSeed {
  productSpecificationId: string;
  serviceSpecificationId: string;
  patternId: string;
}

async function seedPattern(
  api: Api,
  cfg: DevConfig,
  label: string,
  steps: Json[],
): Promise<PatternSeed> {
  const suffix = `${RUN}${label}`;
  // Product specification + lifecycle test → active.
  const productSpec = asObject(
    await api.expectStatus("POST", `${cfg.pcBase}/productSpecification`, cfg.adminToken, 201, {
      idempotencyKey: newKey(),
      body: {
        name: `Capability Routing E2E ${label} ${suffix}`,
        description: "add-capability-registry API e2e seed.",
        familyName: `cap-routing-e2e-${suffix}`,
        characteristics: CHARACTERISTIC_DEFS,
      },
    }),
    "productSpecification",
  );
  const productSpecificationId = String(productSpec.id);
  for (const target of ["test", "active"]) {
    await api.expectStatus(
      "PATCH",
      `${cfg.pcBase}/productSpecification/${productSpecificationId}`,
      cfg.adminToken,
      200,
      {
        contentType: "application/merge-patch+json",
        body: { lifecycleStatus: target },
      },
    );
  }

  // Service specification (CFS) + lifecycle test → active.
  const serviceSpec = asObject(
    await api.expectStatus("POST", `${cfg.scBase}/serviceSpecification`, cfg.adminToken, 201, {
      idempotencyKey: newKey(),
      body: {
        name: `Capability Routing E2E CFS ${label} ${suffix}`,
        description: "add-capability-registry API e2e seed.",
        serviceRole: "CFS",
        characteristics: CHARACTERISTIC_DEFS,
      },
    }),
    "serviceSpecification",
  );
  const serviceSpecificationId = String(serviceSpec.id);
  for (const target of ["test", "active"]) {
    await api.expectStatus(
      "PATCH",
      `${cfg.scBase}/serviceSpecification/${serviceSpecificationId}`,
      cfg.adminToken,
      200,
      {
        contentType: "application/merge-patch+json",
        body: { lifecycleStatus: target },
      },
    );
  }

  // Fulfillment pattern: create (draft) → test → dryRun → publish → attach.
  const pattern = asObject(
    await api.expectStatus("POST", `${cfg.scBase}/fulfillmentPattern`, cfg.adminToken, 201, {
      idempotencyKey: newKey(),
      body: {
        name: `cap-routing-e2e ${label} ${suffix}`,
        serviceSpecification: { id: serviceSpecificationId },
        dslVersion: "1.0",
        steps,
      },
    }),
    "fulfillmentPattern",
  );
  const patternId = String(pattern.id);
  await api.expectStatus(
    "PATCH",
    `${cfg.scBase}/fulfillmentPattern/${patternId}`,
    cfg.adminToken,
    200,
    {
      contentType: "application/merge-patch+json",
      body: { lifecycleStatus: "test" },
    },
  );
  await api.expectStatus(
    "POST",
    `${cfg.scBase}/fulfillmentPattern/${patternId}/dryRun`,
    cfg.adminToken,
    200,
    {
      body: {
        sampleOrderItem: {
          productSpecificationVersionId: crypto.randomUUID(),
          characteristics: { bandwidthMbps: 500, vendor: "ACME", country: "US" },
          sites: [{ id: "site-a" }],
        },
      },
    },
  );
  await api.expectStatus(
    "PATCH",
    `${cfg.scBase}/fulfillmentPattern/${patternId}`,
    cfg.adminToken,
    200,
    {
      contentType: "application/merge-patch+json",
      body: { lifecycleStatus: "published" },
    },
  );
  const attach = asObject(
    await api.expectStatus(
      "PUT",
      `${cfg.scBase}/serviceSpecification/${serviceSpecificationId}/fulfillmentPatternRef`,
      cfg.adminToken,
      200,
      { body: { id: patternId } },
    ),
    "fulfillmentPatternRef",
  );
  expect(attach.fulfillable, "CFS is not fulfillable after pattern attach").toBe(true);

  // Decomposition rule: bandwidthMbps/bandwidthMbps/vendor/country → the CFS.
  const rule = asObject(
    await api.expectStatus("POST", `${cfg.scBase}/decompositionRule`, cfg.adminToken, 201, {
      idempotencyKey: newKey(),
      body: {
        productSpecificationVersionId: productSpecificationId,
        condition: [
          { characteristic: "bandwidthMbps", op: "between", value: { min: 100, max: 1000 } },
        ],
        targets: [
          {
            serviceSpecificationId,
            serviceRole: "CFS",
            multiplicity: "perSite",
            characteristicMappings: [
              { from: "bandwidthMbps", to: "bandwidthMbps" },
              { from: "vendor", to: "vendor" },
              { from: "country", to: "country" },
            ],
          },
        ],
      },
    }),
    "decompositionRule",
  );
  const ruleId = String(rule.id);
  await api.expectStatus(
    "PATCH",
    `${cfg.scBase}/decompositionRule/${ruleId}`,
    cfg.adminToken,
    200,
    {
      contentType: "application/merge-patch+json",
      body: { lifecycleStatus: "active" },
    },
  );
  return { productSpecificationId, serviceSpecificationId, patternId };
}

async function createOrderAndPlan(
  api: Api,
  cfg: DevConfig,
  seed: PatternSeed,
  label: string,
): Promise<{ productOrderId: string; serviceOrderId: string; plan: Json }> {
  const productOrder = asObject(
    await api.expectStatus("POST", `${cfg.poBase}/productOrder`, cfg.adminToken, 201, {
      idempotencyKey: newKey(),
      body: {
        productOrderItem: [
          {
            id: "1",
            action: "add",
            product: {
              "@type": "Product",
              productSpecification: {
                "@type": "ProductSpecificationRef",
                id: seed.productSpecificationId,
                version: "1",
              },
              productCharacteristic: [
                { name: "bandwidthMbps", valueType: "integer", value: 500 },
                { name: "vendor", valueType: "string", value: "ACME" },
                { name: "country", valueType: "string", value: "US" },
              ],
            },
          },
        ],
        place: [{ "@type": "GeographicSite", name: "Site site-beta", code: "site-beta" }],
        relatedParty: [
          {
            role: "customer",
            "@type": "RelatedPartyRefOrPartyRoleRef",
            id: "customer-b",
            partyOrPartyRole: { id: "customer-b" },
          },
        ],
      },
    }),
    `productOrder ${label}`,
  );
  const productOrderId = String(productOrder.id);

  const serviceOrder = asObject(
    await api.expectStatus("POST", `${cfg.soBase}/decomposition`, cfg.adminToken, 201, {
      idempotencyKey: newKey(),
      body: { productOrderId },
    }),
    `decomposition ${label}`,
  );
  const serviceOrderId = String(serviceOrder.id);

  const plan = asObject(
    await api.expectStatus("POST", `${cfg.orchBase}${PATH.trigger}`, cfg.adminToken, 200, {
      idempotencyKey: newKey(),
      body: { serviceOrderId },
    }),
    `planBuildingTrigger ${label}`,
  );
  const planId = String(plan.id);
  const fullPlan = asObject(
    await api.expectStatus("GET", `${cfg.orchBase}${PATH.processFlow}/${planId}`, cfg.adminToken, 200),
    `processFlow ${planId}`,
  );
  return { productOrderId, serviceOrderId, plan: fullPlan };
}

function jobsOf(plan: Json): Json[] {
  return asArray(plan.job ?? [], "plan.job");
}

function jobByStep(plan: Json, stepId: string): Json {
  const job = jobsOf(plan).find((candidate) => candidate.stepId === stepId);
  expect(job, `plan has no job for step ${stepId}`).toBeTruthy();
  return job as Json;
}

/** Resolve a capability at an instant through the side-effect-free query. */
async function resolveCapability(
  api: Api,
  cfg: DevConfig,
  capability: string,
  instant: string,
): Promise<Json> {
  const query = new URLSearchParams({
    capability,
    vendor: "ACME",
    region: "US",
    customerId: "customer-b",
    instant,
  });
  return asObject(
    await api.expectStatus(
      "GET",
      `${cfg.hubBase}${PATH.resolution}?${query.toString()}`,
      cfg.ieToken,
      200,
    ),
    `resolution ${capability}`,
  );
}

/** Poll the manual-task collection until `count` matching tasks appear. */
async function waitForManualTasks(
  api: Api,
  cfg: DevConfig,
  productOrderId: string,
  capability: string,
  state: string,
  timeoutMs = 240_000,
): Promise<Json[]> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const query = new URLSearchParams({
      orderId: productOrderId,
      state,
      capability,
    });
    const body = await api.expectStatus(
      "GET",
      `${cfg.orchBase}${PATH.manualTask}?${query.toString()}`,
      cfg.opsToken,
      200,
    );
    const tasks = asArray(body, "manualTask list");
    if (tasks.length > 0) return tasks;
    await new Promise((resolve) => setTimeout(resolve, 3_000));
  }
  throw new Error(
    `no ${state} manual task for capability ${capability} appeared within ${timeoutMs}ms`,
  );
}

/** Poll a plan read until `predicate` holds (execution is asynchronous). */
async function waitForPlan(
  api: Api,
  cfg: DevConfig,
  planId: string,
  predicate: (plan: Json) => boolean,
  timeoutMs = 240_000,
): Promise<Json> {
  const deadline = Date.now() + timeoutMs;
  let last: unknown;
  while (Date.now() < deadline) {
    last = await api.expectStatus(
      "GET",
      `${cfg.orchBase}${PATH.processFlow}/${planId}`,
      cfg.adminToken,
      200,
    );
    if (predicate(asObject(last, "plan"))) return asObject(last, "plan");
    await new Promise((resolve) => setTimeout(resolve, 3_000));
  }
  throw new Error(`plan ${planId} did not reach the expected state; last=${JSON.stringify(last)}`);
}

test.describe("capability routing API demo story (deployed dev, operator-gated)", () => {
  test.skip(Boolean(skipReason), skipReason);

  test("demo story: capability resolution, manual fallback, completion, pinning and vendor swap", async ({
    request,
  }) => {
    const cfg = config as DevConfig;
    const api = new Api(request);

    // --- 1. Register capabilities, adapters and the effective-dated rule ----
    const activateCap = `activateService${RUN}`;
    const provisionCap = `provisionDevice${RUN}`;

    const capA = asObject(
      await api.expectStatus("POST", `${cfg.hubBase}${PATH.capability}`, cfg.ieToken, 201, {
        idempotencyKey: newKey(),
        body: { name: activateCap, description: "API e2e activation capability" },
      }),
      "capability activateService",
    );
    expect(capA["@type"]).toBe("Capability");
    expect(capA.name).toBe(activateCap);

    const capP = asObject(
      await api.expectStatus("POST", `${cfg.hubBase}${PATH.capability}`, cfg.ieToken, 201, {
        idempotencyKey: newKey(),
        body: { name: provisionCap, description: "API e2e manual-fallback capability" },
      }),
      "capability provisionDevice",
    );
    expect(capP["@type"]).toBe("Capability");

    const sysA = await resolveSystem(api, cfg.hubBase, cfg.adminToken, cfg.systemA, cfg.operationA);
    const sysB = await resolveSystem(api, cfg.hubBase, cfg.adminToken, cfg.systemB, cfg.operationB);

    const adapterA = asObject(
      await api.expectStatus("POST", `${cfg.hubBase}${PATH.adapter}`, cfg.ieToken, 201, {
        idempotencyKey: newKey(),
        body: { capability: activateCap, systemId: sysA.systemId, operation: sysA.operation },
      }),
      "adapter A",
    );
    const adapterB = asObject(
      await api.expectStatus("POST", `${cfg.hubBase}${PATH.adapter}`, cfg.ieToken, 201, {
        idempotencyKey: newKey(),
        body: { capability: activateCap, systemId: sysB.systemId, operation: sysB.operation },
      }),
      "adapter B",
    );
    expect(adapterA.id).not.toBe(adapterB.id);

    const routeR1 = asObject(
      await api.expectStatus("POST", `${cfg.hubBase}${PATH.route}`, cfg.ieToken, 201, {
        idempotencyKey: newKey(),
        body: {
          capability: activateCap,
          conditions: { vendor: "ACME", region: "US" },
          priority: 20,
          adapterId: adapterA.id,
          effectiveFrom: rfc3339(new Date(Date.now() - 60 * 60 * 1000)),
        },
      }),
      "route R1",
    );
    expect(routeR1.version).toBe(1);

    // --- 2. Seed the catalog pattern and build order 1's plan --------------
    const demoSeed = await seedPattern(api, cfg, "demo", [
      capabilityStep("device", provisionCap, []),
      capabilityStep("activate", activateCap, ["device"]),
    ]);

    const order1 = await createOrderAndPlan(api, cfg, demoSeed, "demo-1");
    const plan1Id = String(order1.plan.id);
    const activate1 = jobByStep(order1.plan, "activate");
    const device1 = jobByStep(order1.plan, "device");

    expect(activate1.capability, "activate job capability").toBe(activateCap);
    expect(activate1.adapterKind, "activate job adapterKind").toBe("automated");
    expect(activate1.adapterId, "activate job adapterId").toBe(adapterA.id);
    expect(activate1.routingRuleId, "activate job routingRuleId").toBe(routeR1.id);
    expect(activate1.systemId, "activate job systemId").toBe(sysA.systemId);
    expect(activate1.operation, "activate job operation").toBe(sysA.operation);
    // The dependencies and pattern version are the published pattern's.
    expect(device1.capability, "device job capability").toBe(provisionCap);
    expect(device1.adapterKind, "device job adapterKind").toBe("manual");
    expect(device1.adapterId, "device job must not report adapterId").toBeUndefined();
    expect(device1.routingRuleId, "device job must not report routingRuleId").toBeUndefined();
    expect(device1.systemId, "device job must not report systemId").toBeUndefined();
    expect(device1.operation, "device job must not report operation").toBeUndefined();
    expect(device1.manualTaskId, "device job manualTaskId").toBeTruthy();
    expect(device1.patternVersion).toBe(activate1.patternVersion);

    // --- 3. Manual task: one open task, no external call -------------------
    const tasks1 = await waitForManualTasks(
      api,
      cfg,
      order1.productOrderId,
      provisionCap,
      "open",
    );
    expect(tasks1.length, "exactly one open manual task").toBe(1);
    const task1 = tasks1[0];
    const task1Id = String(task1.id);
    expect(task1.state).toBe("open");
    expect(task1.capability).toBe(provisionCap);
    expect(task1.productOrderId).toBe(order1.productOrderId);
    expect(task1.siteId).toBe("site-beta");
    expect(task1.completionData, "ManualTask must not carry completionData").toBeUndefined();
    expect(task1.planItemId).toBe(device1.id);

    const taskRead = asObject(
      await api.expectStatus("GET", `${cfg.orchBase}${PATH.manualTask}/${task1Id}`, cfg.opsToken, 200),
      "manualTask read",
    );
    expect(taskRead.state).toBe("open");
    expect(taskRead.completionData).toBeUndefined();

    // The manual fallback called no external system: the plan's device job
    // stayed manual and the activate job has not started before completion.
    const planBeforeCompletion = asObject(
      await api.expectStatus("GET", `${cfg.orchBase}${PATH.processFlow}/${plan1Id}`, cfg.adminToken, 200),
      "plan before completion",
    );
    expect(jobByStep(planBeforeCompletion, "activate").state).not.toMatch(
      /^(running|waiting|completed)$/,
    );

    // --- 4. Complete with a serial number and assert dependent start -------
    const serial = `SN-DEMO-${RUN}`;
    const completionKey = newKey();
    const completed = asObject(
      await api.expectStatus(
        "POST",
        `${cfg.orchBase}${PATH.manualTask}/${task1Id}/completion`,
        cfg.opsToken,
        200,
        {
          idempotencyKey: completionKey,
          body: { completionData: { serialNumber: serial } },
        },
      ),
      "manualTask completion",
    );
    expect(completed.state).toBe("completed");
    expect(completed.completedBy).toBeTruthy();
    expect(completed.completionData, "completion response must not carry data").toBeUndefined();

    // Same-key replay returns the original 200 (no second event/start); a new
    // key on the completed task is a TMF 409.
    const replayed = asObject(
      await api.expectStatus(
        "POST",
        `${cfg.orchBase}${PATH.manualTask}/${task1Id}/completion`,
        cfg.opsToken,
        200,
        {
          idempotencyKey: completionKey,
          body: { completionData: { serialNumber: serial } },
        },
      ),
      "manualTask completion replay",
    );
    expect(replayed.id).toBe(completed.id);
    const conflict = await api.call(
      "POST",
      `${cfg.orchBase}${PATH.manualTask}/${task1Id}/completion`,
      cfg.opsToken,
      {
        idempotencyKey: newKey(),
        body: { completionData: { serialNumber: serial } },
      },
    );
    expect(conflict.status, "new key on a completed task").toBe(409);
    const conflictBody = asObject(conflict.body, "409 TMF error");
    expect(conflictBody.code).toBeTruthy();
    expect(conflictBody.reason).toBeTruthy();

    // The completed event advanced the dependent activate item (same pattern
    // version, still pinned to adapter A / rule R1).
    const planAfterCompletion = await waitForPlan(
      api,
      cfg,
      plan1Id,
      (plan) => {
        const activate = jobByStep(plan, "activate");
        return ["running", "waiting", "completed"].includes(String(activate.state));
      },
    );
    const deviceAfter = jobByStep(planAfterCompletion, "device");
    const activateAfter = jobByStep(planAfterCompletion, "activate");
    expect(deviceAfter.state).toBe("completed");
    expect(activateAfter.patternVersion).toBe(activate1.patternVersion);
    expect(activateAfter.adapterId).toBe(adapterA.id);
    expect(activateAfter.routingRuleId).toBe(routeR1.id);

    // Completion data is returned only by the authorized job read, and the
    // audit record read shows the manual-task completion transition.
    const deviceJob = asObject(
      await api.expectStatus("GET", `${cfg.orchBase}${PATH.job}/${device1.id}`, cfg.opsToken, 200),
      "device job read",
    );
    expect(deviceJob.capability).toBe(provisionCap);
    expect(deviceJob.adapterKind).toBe("manual");
    expect(deviceJob.manualTaskId).toBe(task1Id);
    const completionData = asObject(deviceJob.completionData as unknown, "completionData");
    expect(completionData.serialNumber).toBe(serial);

    const audit = asArray(
      await api.expectStatus(
        "GET",
        `${cfg.orchBase}${PATH.auditRecord}?entityId=${task1Id}`,
        cfg.opsToken,
        200,
      ),
      "audit record read",
    );
    expect(
      audit.some((entry) => entry.action === "stateChange"),
      "manual-task completion audit entry",
    ).toBe(true);

    // --- 5. Effective-dated vendor swap: in-flight keeps routing, next picks up ---
    const swapEffectiveFrom = new Date(Date.now() - 60 * 1000);
    const routeR2 = asObject(
      await api.expectStatus("POST", `${cfg.hubBase}${PATH.route}`, cfg.ieToken, 201, {
        idempotencyKey: newKey(),
        body: {
          capability: activateCap,
          conditions: { vendor: "ACME", region: "US" },
          priority: 10,
          adapterId: adapterB.id,
          effectiveFrom: rfc3339(swapEffectiveFrom),
        },
      }),
      "route R2",
    );
    expect(routeR2.version).toBe(1);

    // Resolution window: an instant before R2 -> A; at/after R2 -> B.
    const before = await resolveCapability(
      api,
      cfg,
      activateCap,
      rfc3339(new Date(Date.now() - 2 * 60 * 60 * 1000)),
    );
    expect(before.adapterKind).toBe("automated");
    expect(before.adapterId).toBe(adapterA.id);
    expect(before.routingRuleId).toBe(routeR1.id);
    expect(before.instant).toBe(before.resolvedAt);

    const after = await resolveCapability(api, cfg, activateCap, rfc3339(new Date()));
    expect(after.adapterKind).toBe("automated");
    expect(after.adapterId).toBe(adapterB.id);
    expect(after.routingRuleId).toBe(routeR2.id);

    // The in-flight order 1 keeps its pinned routing (adapter A / rule R1).
    const pinnedPlan = asObject(
      await api.expectStatus("GET", `${cfg.orchBase}${PATH.processFlow}/${plan1Id}`, cfg.adminToken, 200),
      "order 1 plan after R2",
    );
    expect(jobByStep(pinnedPlan, "activate").adapterId).toBe(adapterA.id);
    expect(jobByStep(pinnedPlan, "activate").routingRuleId).toBe(routeR1.id);

    // The next order with the same context resolves to adapter B / rule R2
    // with the same patternId and patternVersion (no deploy, no new workflow).
    const order2 = await createOrderAndPlan(api, cfg, demoSeed, "demo-2");
    const activate2 = jobByStep(order2.plan, "activate");
    expect(activate2.capability).toBe(activateCap);
    expect(activate2.adapterKind).toBe("automated");
    expect(activate2.adapterId).toBe(adapterB.id);
    expect(activate2.routingRuleId).toBe(routeR2.id);
    expect(activate2.systemId).toBe(sysB.systemId);
    expect(activate2.operation).toBe(sysB.operation);
    expect(activate2.patternId).toBe(activate1.patternId);
    expect(activate2.patternVersion).toBe(activate1.patternVersion);

    // --- 6. Fixed-system pattern unchanged -------------------------------
    const fixedSeed = await seedPattern(api, cfg, "fixed", [
      fixedSystemStep(
        "fixed-step",
        sysA.systemId,
        sysA.operation,
        sysA.completion === "poll" ? "poll" : sysA.completion,
        [],
      ),
    ]);
    const order3 = await createOrderAndPlan(api, cfg, fixedSeed, "demo-fixed");
    const fixedJob = jobByStep(order3.plan, "fixed-step");
    for (const field of [
      "capability",
      "adapterKind",
      "adapterId",
      "routingRuleId",
      "systemId",
      "operation",
      "manualTaskId",
    ]) {
      expect(fixedJob[field], `fixed-system job must not report ${field}`).toBeUndefined();
    }
    expect(fixedJob.patternVersion).toBe(1);
  });

  test("authorization guardrails: CPM 403, no token 401, orchestration M2M resolve-only", async ({
    request,
  }) => {
    const cfg = config as DevConfig;
    const api = new Api(request);
    const cap = `guardCap${RUN}`;

    // No token → 401 on the new hub routes and the manual-task reads.
    for (const [method, url] of [
      ["GET", `${cfg.hubBase}${PATH.capability}`],
      ["GET", `${cfg.hubBase}${PATH.resolution}?capability=activateService`],
      ["GET", `${cfg.orchBase}${PATH.manualTask}`],
    ] as const) {
      const res = await api.call(method, url, null);
      expect(res.status, `${method} ${url} without token`).toBe(401);
      const body = asObject(res.body, "TMF error");
      expect(body.code).toBeTruthy();
      expect(body.reason).toBeTruthy();
    }

    // Customer project manager → 403 TMF-shaped on hub create/read/resolve and
    // the manual-task routes.
    const pmCreate = await api.call("POST", `${cfg.hubBase}${PATH.capability}`, cfg.pmToken, {
      idempotencyKey: newKey(),
      body: { name: cap },
    });
    expect(pmCreate.status).toBe(403);
    const pmRead = await api.call("GET", `${cfg.hubBase}${PATH.capability}`, cfg.pmToken);
    expect(pmRead.status).toBe(403);
    const pmResolve = await api.call(
      "GET",
      `${cfg.hubBase}${PATH.resolution}?capability=activateService`,
      cfg.pmToken,
    );
    expect(pmResolve.status).toBe(403);
    const pmManual = await api.call("GET", `${cfg.orchBase}${PATH.manualTask}`, cfg.pmToken);
    expect(pmManual.status).toBe(403);

    // Orchestration M2M: 200 on resolution (named-Client policy) and 403 on
    // capability configuration (least privilege).
    const m2mResolve = await api.call(
      "GET",
      `${cfg.hubBase}${PATH.resolution}?capability=activateService`,
      cfg.orchM2mToken,
    );
    expect(m2mResolve.status).toBe(200);
    const m2mCreate = await api.call("POST", `${cfg.hubBase}${PATH.capability}`, cfg.orchM2mToken, {
      idempotencyKey: newKey(),
      body: { name: cap },
    });
    expect(m2mCreate.status).toBe(403);
    const m2mRead = await api.call("GET", `${cfg.hubBase}${PATH.capability}`, cfg.orchM2mToken);
    expect(m2mRead.status).toBe(403);
  });
});
