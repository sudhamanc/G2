import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { ProductOrderingStack } from '../lib/product-ordering-stack';
import { bundledContentHash } from '../lib/cr-trigger';

/**
 * Product-ordering stack tests (add-product-ordering task 7.2; design › §8).
 * The stack is instantiated with the Foundation + Identity + ComponentIdentities
 * + EventHub + ProductCatalog + CpqSimulator outputs it consumes, then asserted
 * via Template.fromStack. Synth stages the Lambda assets (uv local bundling),
 * so the template is synthesized once in `beforeAll` and reused.
 *
 * Coverage (task 7.2's verify clause):
 *  - the explicit stage throttle (T-20) and the deliberately unset authorizer
 *    seam (D1);
 *  - the two Cedar policy texts — `orderIntakeProductOrder` pinning the CPQ
 *    simulator client id and `productOrderingPublishBinding` pinning the
 *    publisher to `sourceComponent == "product-ordering"` (deploy-time tokens,
 *    never literals);
 *  - the consumer env split (TM-PO-01): the queue path drops ONLY the
 *    JWT/Cedar/idempotency vars and RETAINS the M2M/token/hub/catalog vars;
 *  - the scoped cross-stack SQS grant (T-17/AR-1 — SendMessage only from the
 *    imported CPQ simulator role, never a wildcard);
 *  - the least-privilege IAM grant lists per function (design › §8): API
 *    (five idempotency verbs, IsAuthorized, scoped GetSecretValue, DSQL, no
 *    SQS), consumer (SQS consume on queue + DLQ, scoped GetSecretValue, DSQL,
 *    no VP/DynamoDB), migration (DSQL only);
 *  - the queue + DLQ (maxReceiveCount 5), the ESM (batch 10,
 *    ReportBatchItemFailures), the migration custom resource and the outputs.
 */

// Synth once and reuse: the stack bundles three Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const CATALOG_API_ENDPOINT = 'https://catalog-api.example.com';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';
const SIMULATOR_ROLE_ARN =
  'arn:aws:iam::123456789012:role/galaxy-dev-cpqsimulator-apifunctionrole-abc123';
// add-project-hierarchy-model task 7.2 (design › Configuration; ADR-0045
// revision, board m-4084): the component-neutral SSM config seam. The
// product-ordering stack knows only the parameter NAME (static stack
// configuration) — the project-management stack writes the value from its own
// ApiEndpoint output; the ProjectClient resolves it at invocation. No URL is
// wired here.
const PROJECT_MANAGEMENT_BASE_URL_PARAM = '/galaxy/dev/project-management/api-endpoint';
const PROJECT_MANAGEMENT_BASE_URL_PARAM_ARN =
  'arn:aws:ssm:us-east-2:123456789012:parameter/galaxy/dev/project-management/api-endpoint';

function synthProductOrdering(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-product-ordering-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new ProductOrderingStack(app, 'Galaxy-dev-ProductOrdering', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
    idempotencyTableName: 'galaxy-idempotency',
    policyStoreId: 'policy-store-id-1234',
    policyStoreArn:
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
    hubPublishUrl: HUB_PUBLISH_URL,
    catalogApiEndpoint: CATALOG_API_ENDPOINT,
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    // ADR-0004: the dedicated M2M client id is CONSUMED from ComponentIdentities
    // (a deploy-time token in production; a literal here for the template test).
    m2mClientId: 'product-ordering-m2m-id-1234',
    cpqSimulatorClientId: 'cpq-simulator-m2m-id-1234',
    cpqSimulatorApiFunctionRoleArn: SIMULATOR_ROLE_ARN,
    // add-service-ordering task 7.1 (D3/ADR-0015): the service-ordering M2M
    // client id joins the audience (additive) — service-ordering reads product
    // orders with its own dedicated M2M token.
    serviceOrderingM2mClientId: 'service-ordering-m2m-id-9012',
    // add-project-management-core (PM-DEFECT-2 / board m-0913): the
    // project-management M2M client id joins the audience — the PM event-fed
    // consumer reads product orders with its own dedicated M2M token.
    projectManagementM2mClientId: 'project-management-m2m-id-5678',
    orchestrationM2mClientId: 'orchestration-m2m-id-9999',
    // add-notification-service task 8.2: the notifications M2M client id
    // (audience — the product-order read is auth-only, D12).
    notificationsM2mClientId: 'notifications-m2m-id-4321',
    // add-intake-routing-and-agreement task 7.1: the IntegrationHub ApiUrl
    // output (GALAXY_HUB_URL — the agreement client's hub /invoke seam).
    hubApiUrl: 'https://hub-api.example.com',
    // add-installed-base-read-and-adopt task 7.3: the InventorySync ApiEndpoint
    // output (GALAXY_INVENTORY_SYNC_API_URL — the lifecycle-intake
    // installed-base read client's fixed base URL).
    inventorySyncApiUrl: 'https://inventory-sync-api.example.com',
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The three Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthProductOrdering();
}, 300_000);

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthProductOrdering().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = synthProductOrdering().findResources('AWS::Lambda::Function');
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** The inline policy document (as a JSON string) of the execution role whose
 * logical ID contains the given fragment. CDK renders a role's inline
 * policies as an `AWS::IAM::Policy` resource named `<Role>DefaultPolicy<hash>`
 * (the delivered pattern the product-catalog / identity tests assert too). */
function rolePoliciesJson(logicalIdFragment: string): string {
  const policies = synthProductOrdering().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

/** All Cedar policy statements in the stack (as template JSON strings). */
function cedarPolicies(): Array<{ name: string; statementJson: string }> {
  const policies = synthProductOrdering().findResources('AWS::VerifiedPermissions::Policy');
  return Object.values(policies).map((p) => ({
    name: (p.Properties as { Name?: string }).Name ?? '',
    statementJson: JSON.stringify(
      (p.Properties as { Definition?: { Static?: { Statement?: unknown } } }).Definition?.Static
        ?.Statement ?? '',
    ),
  }));
}

/** All IAM policy documents in the stack (as strings). */
function iamPolicyDocuments(): string[] {
  const policies = synthProductOrdering().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

describe('ProductOrderingStack — HTTP API (7.2, D1/T-20)', () => {
  test('stage throttle is set explicitly: rateLimit 100, burstLimit 50', () => {
    synthProductOrdering().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 50,
      },
    });
  });

  test('the authorizer seam is unset (no JWT authorizer on the API)', () => {
    expect(synthProductOrdering().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single proxy route covers ANY /tmf-api/productOrderingManagement/v5/{proxy+}', () => {
    const routes = synthProductOrdering().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /tmf-api/productOrderingManagement/v5/{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthProductOrdering().findResources('AWS::Lambda::Url')).toEqual({});
  });
});

describe('ProductOrderingStack — Cedar policies (7.2, design §5)', () => {
  test('orderIntakeProductOrder pins the CPQ simulator client (never a blanket permit)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/orderIntakeProductOrder');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('manageProductOrder');
    // The consumed ComponentIdentities SIMULATOR_REGISTRY client id (a
    // deploy-time token; a literal in this template test).
    expect(policy!.statementJson).toContain('cpq-simulator-m2m-id-1234');
    // Cross-kind confusion is default-denied: exactly one client principal.
    expect(policy!.statementJson).not.toContain('principal is Client');
    expect(policy!.statementJson).not.toContain('principal is User');
  });

  test('productOrderingPublishBinding pins the publisher to sourceComponent "product-ordering"', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/productOrderingPublishBinding');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('publishEvent');
    expect(policy!.statementJson).toContain('sourceComponent == \\"product-ordering\\"');
    // ADR-0004: the client id is the CONSUMED ComponentIdentities client id
    // (the m2mClientId prop), interpolated into the statement — resolved by
    // CloudFormation at deploy.
    expect(policy!.statementJson).toContain('product-ordering-m2m-id-1234');
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('catalogManagerManageIntakeRules grants catalogManager, denies everyone else (7.1)', () => {
    // add-intake-routing-and-agreement task 7.1 (design › Security and IAM):
    // the catalogManagerManageProductSpecification pattern — a role-keyed
    // permit for catalogManager; admins traverse the delivered adminFullAccess
    // blanket (a separate policy in the Identity stack). A
    // customer-project-manager gets no permit → implicit deny → 403.
    const policy = cedarPolicies().find((p) => p.name === 'name/catalogManagerManageIntakeRules');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('manageIntakeRules');
    expect(policy!.statementJson).toContain('principal is User');
    expect(policy!.statementJson).toContain('roles.contains(\\"catalogManager\\")');
    // No client principal (rule configuration is a human role action) and no
    // blanket permit.
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('all policy names carry the name/ prefix (the delivered ICA fix)', () => {
    const names = cedarPolicies().map((p) => p.name);
    expect(names).toHaveLength(3);
    for (const name of names) {
      expect(name).toMatch(/^name\//);
    }
  });
});

describe('ProductOrderingStack — consumer env split (7.2, TM-PO-01)', () => {
  test('the consumer RETAINS the M2M/token/hub/catalog vars', () => {
    const env = envOfHandler('product_ordering.consumer.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    // TM-PO-01: the shared accept module reads the M2M secret for catalog
    // validation and post-commit hub publish on the queue path too.
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('product-ordering-m2m-id-1234');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_CATALOG_API_URL).toBe(
      `${CATALOG_API_ENDPOINT}/tmf-api/productCatalogManagement/v5`,
    );
    // add-intake-routing-and-agreement task 7.1 (design › Configuration): the
    // hub /invoke seam base + the agreement registry-entry id (a deploy-time
    // constant; the entry is seeded by scripts/register-agreement-simulator.py).
    expect(env.GALAXY_HUB_URL).toBe('https://hub-api.example.com');
    expect(env.GALAXY_AGREEMENT_SYSTEM_ID).toBe('agreement-system');
    // add-installed-base-read-and-adopt task 7.3 (design › Configuration): the
    // installed-base read client's fixed base URL + the read timeout (the
    // shared accept core runs the lifecycle validation on the queue path too).
    expect(env.GALAXY_INVENTORY_SYNC_API_URL).toBe('https://inventory-sync-api.example.com');
    expect(env.GALAXY_INVENTORY_READ_TIMEOUT_S).toBe('10');
  });

  test('the consumer DROPS only the JWT/Cedar/idempotency vars', () => {
    const env = envOfHandler('product_ordering.consumer.handler');
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    // The client SECRET is never an env var (Secrets Manager only).
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the consumer carries GALAXY_ASYNC_INTAKE_SYSTEM_ID = cpq-sim (add-entity-audit-trail 7.1)', () => {
    // design › Configuration: the JWT-less consumer attributes async `create`
    // entries to the CPQ simulator's registered system identity (a
    // deploy-time constant — never a caller-writable header or message
    // attribute; the handler's fallback when unset is the component id).
    const env = envOfHandler('product_ordering.consumer.handler');
    expect(env.GALAXY_ASYNC_INTAKE_SYSTEM_ID).toBe('cpq-sim');
  });

  test('the API function does NOT carry GALAXY_ASYNC_INTAKE_SYSTEM_ID (consumer only)', () => {
    // The sync path resolves the actor from the verified caller (JWT) — the
    // constant is the async consumer's ONLY (task 7.1: "env constant on the
    // consumer function only").
    const env = envOfHandler('product_ordering.router.handler');
    expect(env.GALAXY_ASYNC_INTAKE_SYSTEM_ID).toBeUndefined();
  });

  test('the API Lambda receives the documented configuration env vars', () => {
    const env = envOfHandler('product_ordering.router.handler');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // Audience: the PKCE web client id + the CPQ simulator M2M client id
    // (design › D12 — the two accepted caller kinds) + the service-ordering
    // M2M client id (add-service-ordering task 7.1; D3/ADR-0015 — additive).
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('web-client-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('cpq-simulator-m2m-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('service-ordering-m2m-id-9012');
    // PM-DEFECT-2 (board m-0913): the project-management M2M client id is in
    // the audience — the PM consumer's order read-back must pass validation.
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('project-management-m2m-id-5678');
    // add-orchestration: orchestration's cross-component order read-back
    // (the plan-build trigger re-read; ADR-0015) must pass validation too.
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('orchestration-m2m-id-9999');
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_CATALOG_API_URL).toBe(
      `${CATALOG_API_ENDPOINT}/tmf-api/productCatalogManagement/v5`,
    );
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('product-ordering-m2m-id-1234');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    // add-intake-routing-and-agreement task 7.1 (design › Configuration): the
    // hub /invoke seam base + the agreement registry-entry id.
    expect(env.GALAXY_HUB_URL).toBe('https://hub-api.example.com');
    expect(env.GALAXY_AGREEMENT_SYSTEM_ID).toBe('agreement-system');
    // add-installed-base-read-and-adopt task 7.3 (design › Configuration): the
    // installed-base read client's fixed base URL + the read timeout (sits
    // below the 30 s API function budget — REV-IS-4).
    expect(env.GALAXY_INVENTORY_SYNC_API_URL).toBe('https://inventory-sync-api.example.com');
    expect(env.GALAXY_INVENTORY_READ_TIMEOUT_S).toBe('10');
    // The client SECRET is never an env var.
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
  });

  test('the migration Lambda connects as the admin DSQL role', () => {
    expect(
      envOfHandler('galaxy_product_ordering_migrations.handler.lambda_handler').GALAXY_DSQL_USER,
    ).toBe('admin');
  });
});

describe('ProductOrderingStack — ProjectClient SSM config seam (add-project-hierarchy-model 7.2)', () => {
  // design › Configuration (SSM parameter / Environment variable / No
  // stack-level PO → PM reference / IAM); ADR-0045 revision (board m-4084);
  // threat-model Galaxy-specific check 1. The product-ordering stack reads the
  // parameter by NAME (static stack configuration) and holds a read-only grant
  // scoped to its deterministic ARN — never an import of the PM stack.
  const RUNTIME_HANDLERS = [
    'product_ordering.router.handler',
    'product_ordering.consumer.handler',
  ];

  test('both functions carry PROJECT_MANAGEMENT_BASE_URL_PARAM = the parameter name (not the URL)', () => {
    for (const handler of RUNTIME_HANDLERS) {
      const env = envOfHandler(handler);
      expect(env.PROJECT_MANAGEMENT_BASE_URL_PARAM).toBe(PROJECT_MANAGEMENT_BASE_URL_PARAM);
      // The seam passes the parameter NAME only — no stack-reference URL env.
      expect(env.PROJECT_MANAGEMENT_BASE_URL).toBeUndefined();
      expect(String(env.PROJECT_MANAGEMENT_BASE_URL_PARAM)).not.toMatch(/^https?:/);
      // The only project-management env var is the parameter name (no flag).
      const keys = Object.keys(env).filter((k) => k.includes('PROJECT_MANAGEMENT'));
      expect(keys).toEqual(['PROJECT_MANAGEMENT_BASE_URL_PARAM']);
    }
  });

  test('both function roles hold a read-only ssm:GetParameter grant scoped to the parameter ARN', () => {
    const roles = [
      'ProductOrderingApiFunctionExecutionRole',
      'ProductOrderingConsumerFunctionExecutionRole',
    ];
    for (const fragment of roles) {
      const doc = JSON.parse(rolePoliciesJson(fragment)) as {
        Statement: Array<Record<string, unknown>>;
      };
      const ssmStmts = doc.Statement.filter((s) =>
        JSON.stringify(s.Action).includes('ssm:'),
      );
      expect(ssmStmts).toHaveLength(1);
      const action = ssmStmts[0].Action;
      expect(Array.isArray(action) ? action : [action]).toEqual(['ssm:GetParameter']);
      const resource = JSON.stringify(ssmStmts[0].Resource);
      expect(resource).toContain(PROJECT_MANAGEMENT_BASE_URL_PARAM_ARN);
      expect(resource).not.toContain('*');
    }
    // Read-only: no write/delete verb anywhere in the stack; exactly the two
    // runtime roles (API + consumer) carry the read grant.
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('ssm:PutParameter');
      expect(doc).not.toContain('ssm:DeleteParameter');
      expect(doc).not.toContain('ssm:*');
    }
    const readers = iamPolicyDocuments().filter((doc) => doc.includes('ssm:GetParameter'));
    expect(readers).toHaveLength(2);
  });

  test('the stack creates NO SSM parameter resource and adds no secret, queue, scheduler or flag', () => {
    // The project-management stack is the SOLE writer of the parameter; the
    // product-ordering stack only reads it. No extra delivered resources.
    const template = synthProductOrdering();
    expect(template.findResources('AWS::SSM::Parameter')).toEqual({});
    expect(template.findResources('AWS::SecretsManager::Secret')).toEqual({});
    expect(template.findResources('AWS::Scheduler::Schedule')).toEqual({});
    expect(Object.keys(template.findResources('AWS::SQS::Queue'))).toHaveLength(2);
  });

  test('no PO -> PM stack reference: the template imports nothing from Galaxy-dev-ProjectManagement', () => {
    const templateJson = JSON.stringify(synthProductOrdering().toJSON());
    expect(templateJson).not.toContain('Galaxy-dev-ProjectManagement:');
  });

  test('source grep: no CDK import of the PM stack, no cdk.Lazy, no importValue/exportValue', () => {
    // Task 7.2 verify clause (d): a grep of the product-ordering stack
    // confirms the stack-level PO → PM reference is gone.
    const src = fs.readFileSync(
      path.join(__dirname, '..', 'lib', 'product-ordering-stack.ts'),
      'utf8',
    );
    expect(src).not.toMatch(/project-management-stack/);
    expect(src).not.toMatch(/cdk\.Lazy/);
    expect(src).not.toMatch(/importValue|exportValue/i);
    expect(src).not.toContain('projectManagementApiUrl');
    expect(src).not.toMatch(/PROJECT_MANAGEMENT_BASE_URL\s*:/);
  });
});

describe('ProductOrderingStack — task 7.4 no-DependencyCycle gate (design › Migration Plan; board m-4084)', () => {
  // Task 7.4 verify: the full-app synth completes with no DependencyCycle. The
  // delivered PM → PO edge is one-way (ProjectManagementStack consumes
  // productOrdering.apiEndpoint as PRODUCT_ORDERING_BASE_URL); the releaseView
  // base URL reaches product-ordering through the SSM parameter NAME only, so
  // bin/galaxy.ts must never pass a project-management endpoint token to
  // ProductOrderingStack (a cdk.Lazy / Fn.importValue workaround would
  // re-close the cycle). `npm run synth --workspace @galaxy/infra` is the
  // primary gate; this pins the wiring so a regression is caught by the unit
  // suite before synth.
  function galaxySource(): string {
    return fs.readFileSync(path.join(__dirname, '..', 'bin', 'galaxy.ts'), 'utf8');
  }

  /** The constructor-call block (`new <Stack>(` … `\n});`) of a stack in galaxy.ts. */
  function stackBlock(src: string, constructorCall: string): string {
    const start = src.indexOf(constructorCall);
    expect(start).toBeGreaterThanOrEqual(0);
    const end = src.indexOf('\n});', start);
    expect(end).toBeGreaterThan(start);
    return src.slice(start, end);
  }

  test('bin/galaxy.ts carries no cdk.Lazy and no Fn.importValue/exportValue workaround', () => {
    const src = galaxySource();
    expect(src).not.toMatch(/cdk\.Lazy/);
    expect(src).not.toMatch(/importValue|exportValue/i);
  });

  test('ProductOrderingStack receives no project-management endpoint token (the reverse edge stays broken)', () => {
    const block = stackBlock(galaxySource(), 'new ProductOrderingStack(');
    expect(block).not.toContain('projectManagement.');
    expect(block).not.toContain('projectManagementApiUrl');
    expect(block).not.toMatch(/Lazy|importValue|exportValue/i);
  });

  test('the delivered one-way PM → PO edge is preserved (ProjectManagementStack consumes productOrdering.apiEndpoint)', () => {
    const block = stackBlock(galaxySource(), 'new ProjectManagementStack(');
    expect(block).toContain('productOrderingApiUrl: productOrdering.apiEndpoint');
    // The product-ordering M2M client id is a ComponentIdentities token, not a
    // ProductOrdering stack reference (no cycle edge).
    expect(block).toContain(
      'productOrderingM2mClientId: componentIdentities.productOrderingClientId',
    );
    expect(block).not.toMatch(/Lazy|importValue|exportValue/i);
  });
});

describe('ProductOrderingStack — IAM grants (7.2, design §8, m-0015 lesson)', () => {
  test('the API role grants ALL FIVE idempotency verbs on the shared table', () => {
    const policies = rolePoliciesJson('ProductOrderingApiFunctionExecutionRole');
    for (const verb of [
      'dynamodb:GetItem',
      'dynamodb:PutItem',
      'dynamodb:UpdateItem',
      'dynamodb:ConditionCheckItem',
      'dynamodb:DeleteItem',
    ]) {
      expect(policies).toContain(verb);
    }
    expect(policies).toContain('arn:aws:dynamodb:us-east-2:123456789012:table/galaxy-idempotency');
  });

  test('the API role grants IsAuthorized on the policy store ARN (never a hand-built string)', () => {
    const policies = rolePoliciesJson('ProductOrderingApiFunctionExecutionRole');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
  });

  test('BOTH the API and the consumer roles grant GetSecretValue scoped to the product-ordering secret path (TM-PO-01)', () => {
    const api = rolePoliciesJson('ProductOrderingApiFunctionExecutionRole');
    const consumer = rolePoliciesJson('ProductOrderingConsumerFunctionExecutionRole');
    for (const policies of [api, consumer]) {
      expect(policies).toContain('secretsmanager:GetSecretValue');
      expect(policies).toContain(
        'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/product-ordering/m2m-client-secret',
      );
      // No other secret path is granted.
      expect(policies).not.toContain('galaxy/dev/identity/');
      expect(policies).not.toContain('galaxy/dev/cpq-simulator/');
    }
    // Exactly two roles carry the scoped secret grant (API + consumer —
    // TM-PO-01); the migration role carries none (asserted below).
    const policies = synthProductOrdering().findResources('AWS::IAM::Policy');
    const secretPolicies = Object.entries(policies).filter(([, p]) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {}).includes(
        'secretsmanager:GetSecretValue',
      ),
    );
    expect(secretPolicies).toHaveLength(2);
  });

  test('the API role grants DSQL connect and NO SQS (design §8)', () => {
    const policies = rolePoliciesJson('ProductOrderingApiFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    expect(policies).not.toContain('sqs:');
  });

  test('the consumer role grants SQS consume on queue + DLQ, DSQL and the scoped secret — no VP, no DynamoDB', () => {
    const policies = rolePoliciesJson('ProductOrderingConsumerFunctionExecutionRole');
    expect(policies).toContain('sqs:ReceiveMessage');
    expect(policies).toContain('sqs:DeleteMessage');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    // No JWT/Cedar/idempotency grants on the queue path (TM-PO-01 keeps the
    // secret grant; VP/DynamoDB stay absent).
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('events:PutEvents');
  });

  test('the migration role grants DSQL connect ONLY (design §8)', () => {
    const policies = rolePoliciesJson('MigrationFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).not.toContain('secretsmanager:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('verifiedpermissions:');
  });

  test('NO events:PutEvents grant anywhere — publication goes through the hub boundary (ADR-0001)', () => {
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('events:PutEvents');
    }
  });
});

describe('ProductOrderingStack — intake queue + DLQ + ESM (7.2, §6)', () => {
  test('the intake queue and DLQ exist with maxReceiveCount 5', () => {
    const queues = synthProductOrdering().findResources('AWS::SQS::Queue');
    const intake = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-dev-product-ordering-intake',
    );
    expect(intake).toBeDefined();
    // RedrivePolicy renders as an object in the template (the delivered stub
    // test reads it the same way).
    const redrive = (intake!.Properties as { RedrivePolicy?: { maxReceiveCount: number } })
      .RedrivePolicy;
    expect(redrive).toBeDefined();
    expect(redrive!.maxReceiveCount).toBe(5);
    const dlq = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-dev-product-ordering-intake-dlq',
    );
    expect(dlq).toBeDefined();
  });

  test('the intake queue enforces SSL-only (AwsSolutions-SQS4 remediated)', () => {
    // The queue's resource policy renders as an AWS::SQS::QueuePolicy (the
    // event-hub delivery-queue precedent).
    const queuePolicies = synthProductOrdering().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(queuePolicies).map((p) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    expect(docs.some((d) => d.includes('"Deny"') && d.includes('aws:SecureTransport'))).toBe(true);
  });

  test('the ESM consumes the intake queue with batch 10 and ReportBatchItemFailures', () => {
    const esms = synthProductOrdering().findResources('AWS::Lambda::EventSourceMapping');
    const esm = Object.values(esms)[0].Properties as {
      EventSourceArn?: unknown;
      BatchSize?: number;
      FunctionResponseTypes?: string[];
    };
    expect(esm.BatchSize).toBe(10);
    expect(esm.FunctionResponseTypes).toContain('ReportBatchItemFailures');
    // The ESM targets the intake queue (Fn::GetAtt to the queue resource).
    expect(JSON.stringify(esm.EventSourceArn)).toContain('Fn::GetAtt');
  });

  test('the simulator role is granted sqs:SendMessage on the intake queue ONLY (T-17/AR-1)', () => {
    // The cross-stack grant creates an IAM policy (in this stack) attached to
    // the imported simulator role, scoped to the intake queue's ARN (via
    // Fn::GetAtt to the queue resource) — never a wildcard.
    const queues = synthProductOrdering().findResources('AWS::SQS::Queue');
    const [queueId] = Object.entries(queues).find(
      ([, q]) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-dev-product-ordering-intake',
    )!;

    const policies = synthProductOrdering().findResources('AWS::IAM::Policy');
    const grant = Object.values(policies).find((p) => {
      const doc = JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument);
      return doc.includes('sqs:SendMessage');
    });
    expect(grant).toBeDefined();

    const props = grant!.Properties as {
      PolicyDocument: { Statement: Array<{ Action: unknown; Resource: unknown }> };
      Roles?: unknown;
    };
    const doc = JSON.stringify(props.PolicyDocument);

    // The grant targets the intake queue's ARN (Fn::GetAtt to the queue), not
    // a wildcard.
    expect(doc).toContain(`"${queueId}"`);
    expect(doc).toContain('Fn::GetAtt');
    expect(doc).not.toContain('"*"');

    // The grant is attached to the simulator's (imported) role — the role name
    // from the passed ARN appears in the policy's Roles.
    const roleName = SIMULATOR_ROLE_ARN.split('/').pop();
    expect(JSON.stringify(props.Roles)).toContain(roleName);
  });
});

describe('ProductOrderingStack — custom resources and outputs (7.2)', () => {
  test('the migrations custom resource is created (Custom::GalaxyProductOrderingMigrations)', () => {
    synthProductOrdering().hasResourceProperties('Custom::GalaxyProductOrderingMigrations', {});
  });

  test('the migrations CR carries a contentHash trigger (board m-2078)', () => {
    // The content trigger re-invokes the idempotent migration CR when the
    // bundled migration set changes — CFN only re-invokes a custom resource on a
    // PROPERTY change, never on a Lambda-code-only update. The value is the
    // 16-hex SHA-256 of the bundled `src/` (see lib/cr-trigger.ts); the exact
    // digest is content-derived, so only its shape is asserted here (the
    // change-detection behaviour is unit-tested in cr-trigger.test.ts).
    const crs = synthProductOrdering().findResources('Custom::GalaxyProductOrderingMigrations');
    const keys = Object.keys(crs);
    expect(keys).toHaveLength(1);
    const props = crs[keys[0]].Properties as { contentHash?: string };
    expect(props.contentHash).toMatch(/^[0-9a-f]{16}$/);
  });

  test('the default-rule ContentSeed CR is wired to its provider (7.1)', () => {
    // add-intake-routing-and-agreement task 7.1 (design › Data model — D8):
    // the shipped default rule set seeds through the service-catalog
    // ContentSeed pattern — `product_ordering.seed.lambda_handler`.
    const seeds = synthProductOrdering().findResources(
      'Custom::GalaxyProductOrderingContentSeed',
    );
    expect(Object.keys(seeds)).toHaveLength(1);
    expect(functionIdsByHandler(['product_ordering.seed.lambda_handler'])).toHaveLength(1);
  });

  test('the hub_caller seed CR is wired to the integration-hub-seed asset (7.2)', () => {
    // add-intake-routing-and-agreement task 7.2 (board m-1333 — the
    // billing-bridge pattern): the product-ordering `hub_caller` row, mode
    // http with a NULL callback (the agreement read is synchronous).
    const seeds = synthProductOrdering().findResources(
      'Custom::GalaxyProductOrderingHubCallerSeed',
    );
    expect(Object.keys(seeds)).toHaveLength(1);
    const env = envOfHandler('galaxy_integration_hub_seed.handler.lambda_handler');
    expect(env.GALAXY_HUB_CALLER_COMPONENT).toBe('product-ordering');
    expect(env.GALAXY_HUB_CALLER_CLIENT_ID).toBe('product-ordering-m2m-id-1234');
    expect(env.GALAXY_HUB_CALLER_MODE).toBe('http');
    expect(env.GALAXY_HUB_CALLER_SYNC_READ).toBe('true');
    // The synchronous read carries NO callback delivery target.
    expect(env.GALAXY_HUB_CALLER_CALLBACK_URL).toBeUndefined();
    expect(env.GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN).toBeUndefined();
  });

  test('the seed roles grant DSQL connect ONLY (no secrets, no SQS, no VP)', () => {
    for (const fragment of ['ContentSeedFunctionExecutionRole', 'HubCallerSeedFunctionExecutionRole']) {
      const policies = rolePoliciesJson(fragment);
      expect(policies).toContain('dsql:DbConnect');
      expect(policies).toContain('dsql:DbConnectAdmin');
      expect(policies).not.toContain('secretsmanager:');
      expect(policies).not.toContain('sqs:');
      expect(policies).not.toContain('verifiedpermissions:');
      expect(policies).not.toContain('dynamodb:');
    }
  });

  test('the outputs are ApiEndpoint, IntakeQueueUrl and IntakeQueueArn', () => {
    const template = synthProductOrdering().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toHaveLength(3);
    expect(keys).toContain('ApiEndpoint');
    expect(keys).toContain('IntakeQueueUrl');
    expect(keys).toContain('IntakeQueueArn');
  });
});

describe('ProductOrderingStack — read-scoping wiring confirmation (task 5.2, design › Security and IAM › Infrastructure confirmation)', () => {
  // Confirms and pins the delivered wiring for scope-order-reads-to-assigned-customers:
  // no env, IAM, audience or resource change is needed in this stack. The new read
  // permits live in identity-stack.ts only; the new migration SQL arrives through the
  // bundled copy under infra/lambda/product-ordering-migrations (task 5.4), which the
  // existing contentHash trigger picks up.

  const API_HANDLER = 'product_ordering.router.handler';
  const CONSUMER_HANDLER = 'product_ordering.consumer.handler';
  const MIGRATION_ENTRY = path.join(
    __dirname,
    '..',
    'lambda',
    'product-ordering-migrations',
  );
  const POLICY_STORE_ARN =
    'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234';
  const DSQL_CLUSTER_ARN = 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123';

  /** Every Lambda function's environment variables in the synthesized template. */
  function allLambdaEnvs(): Array<Record<string, unknown>> {
    const functions = synthProductOrdering().findResources('AWS::Lambda::Function');
    return Object.values(functions).map(
      (f) =>
        (f.Properties as { Environment?: { Variables?: Record<string, unknown> } }).Environment
          ?.Variables ?? {},
    );
  }

  test('the API environment carries GALAXY_VP_POLICY_STORE_ID and the exact unchanged six-client GALAXY_AUTH_AUDIENCE', () => {
    const env = envOfHandler(API_HANDLER);
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    // Unchanged audience (design › Infrastructure confirmation line 493): web client +
    // CPQ simulator + service-ordering, project-management, orchestration and notifications M2M clients.
    expect(env.GALAXY_AUTH_AUDIENCE).toBe(
      [
        'web-client-id-1234',
        'cpq-simulator-m2m-id-1234',
        'service-ordering-m2m-id-9012',
        'project-management-m2m-id-5678',
        'orchestration-m2m-id-9999',
        'notifications-m2m-id-4321',
      ].join(','),
    );
  });

  test('the API and consumer environment key sets are unchanged (no new env var)', () => {
    // Exhaustive key pinning: any added/removed env var must be a deliberate edit.
    expect(Object.keys(envOfHandler(API_HANDLER)).sort()).toEqual(
      [
        'POWERTOOLS_METRICS_NAMESPACE',
        'GALAXY_DSQL_HOST',
        'GALAXY_DSQL_REGION',
        'GALAXY_DSQL_USER',
        'GALAXY_VP_POLICY_STORE_ID',
        'GALAXY_AUTH_ISSUER',
        'GALAXY_AUTH_JWKS_URL',
        'GALAXY_AUTH_AUDIENCE',
        'IDEMPOTENCY_TABLE_NAME',
        'GALAXY_HUB_PUBLISH_URL',
        'GALAXY_CATALOG_API_URL',
        'GALAXY_M2M_CLIENT_ID',
        'GALAXY_AUTH_TOKEN_ENDPOINT',
        'GALAXY_HUB_URL',
        'GALAXY_AGREEMENT_SYSTEM_ID',
        'GALAXY_INVENTORY_SYNC_API_URL',
        'GALAXY_INVENTORY_READ_TIMEOUT_S',
        'PROJECT_MANAGEMENT_BASE_URL_PARAM',
      ].sort(),
    );
    expect(Object.keys(envOfHandler(CONSUMER_HANDLER)).sort()).toEqual(
      [
        'POWERTOOLS_METRICS_NAMESPACE',
        'GALAXY_DSQL_HOST',
        'GALAXY_DSQL_REGION',
        'GALAXY_DSQL_USER',
        'GALAXY_HUB_PUBLISH_URL',
        'GALAXY_CATALOG_API_URL',
        'GALAXY_M2M_CLIENT_ID',
        'GALAXY_AUTH_TOKEN_ENDPOINT',
        'GALAXY_HUB_URL',
        'GALAXY_AGREEMENT_SYSTEM_ID',
        'GALAXY_ASYNC_INTAKE_SYSTEM_ID',
        'GALAXY_INVENTORY_SYNC_API_URL',
        'GALAXY_INVENTORY_READ_TIMEOUT_S',
        'PROJECT_MANAGEMENT_BASE_URL_PARAM',
      ].sort(),
    );
    // The queue path keeps its TM-PO-01 split: no VP store id and no audience on the consumer
    // (the async entry has no JWT/Cedar step; the queue policy is the boundary).
    const consumer = envOfHandler(CONSUMER_HANDLER);
    expect(consumer.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(consumer.GALAXY_AUTH_AUDIENCE).toBeUndefined();
  });

  test('GALAXY_POLICY_FORCE_FAIL is set in no Lambda environment', () => {
    for (const env of allLambdaEnvs()) {
      expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
    }
    expect(JSON.stringify(synthProductOrdering().toJSON())).not.toContain(
      'GALAXY_POLICY_FORCE_FAIL',
    );
  });

  test('only the API role grants verifiedpermissions:IsAuthorized, exactly on the policyStoreArn (no wildcard)', () => {
    const policies = synthProductOrdering().findResources('AWS::IAM::Policy');
    const vpPolicies = Object.entries(policies).filter(([, p]) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {}).includes(
        'verifiedpermissions:',
      ),
    );
    expect(vpPolicies).toHaveLength(1);
    expect(vpPolicies[0][0]).toContain('ProductOrderingApiFunctionExecutionRole');
    const doc = JSON.stringify(
      (vpPolicies[0][1].Properties as { PolicyDocument?: unknown }).PolicyDocument,
    );
    expect(doc).toContain('verifiedpermissions:IsAuthorized');
    expect(doc).toContain(POLICY_STORE_ARN);
    expect(doc).not.toContain('"*"');
    expect(doc).not.toContain('verifiedpermissions:IsAuthorizedWithToken');
    expect(doc).not.toContain('verifiedpermissions:CreatePolicy');
  });

  test('DSQL DbConnect/DbConnectAdmin on the shared cluster stay unchanged for the five DB functions', () => {
    const policies = synthProductOrdering().findResources('AWS::IAM::Policy');
    const dsqlPolicies = Object.entries(policies).filter(([, p]) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {}).includes(
        'dsql:',
      ),
    );
    // API, consumer, migrations CR, ContentSeed CR, HubCallerSeed CR — no new DB role.
    expect(dsqlPolicies).toHaveLength(5);
    for (const [, p] of dsqlPolicies) {
      const doc = JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument);
      expect(doc).toContain('dsql:DbConnect');
      expect(doc).toContain('dsql:DbConnectAdmin');
      expect(doc).toContain(DSQL_CLUSTER_ARN);
      expect(doc).not.toContain('dsql:*');
      expect(doc).not.toContain('"*"');
    }
  });

  test('the component stack keeps exactly its three Cedar policies and adds no order-read permit', () => {
    const policies = cedarPolicies();
    expect(policies.map((p) => p.name).sort()).toEqual([
      'name/catalogManagerManageIntakeRules',
      'name/orderIntakeProductOrder',
      'name/productOrderingPublishBinding',
    ]);
    const statements = policies.map((p) => p.statementJson).join('\n');
    // The five read-scoping permits live in identity-stack.ts, never here.
    expect(statements).not.toContain('readProductOrderData');
    expect(statements).not.toContain('readServiceOrderData');
    expect(statements).not.toContain('orderReadUnrestricted');
    expect(statements).not.toContain('orderReadClient');
    // All three additive policies stay in the existing policy store.
    const vpPolicies = synthProductOrdering().findResources('AWS::VerifiedPermissions::Policy');
    for (const p of Object.values(vpPolicies)) {
      expect((p.Properties as { PolicyStoreId?: string }).PolicyStoreId).toBe(
        'policy-store-id-1234',
      );
    }
  });

  test('the migrations CR contentHash is the bundledContentHash of the shipped entry and re-triggers on bundled sql changes', () => {
    const crs = synthProductOrdering().findResources('Custom::GalaxyProductOrderingMigrations');
    const crKey = Object.keys(crs)[0];
    const hash = (crs[crKey].Properties as { contentHash?: string }).contentHash;
    expect(hash).toMatch(/^[0-9a-f]{16}$/);
    // The property is the deterministic hash of the bundled entry (handler + sql/), not a literal.
    expect(hash).toBe(bundledContentHash(MIGRATION_ENTRY));
    const sqlDir = path.join(
      MIGRATION_ENTRY,
      'src',
      'galaxy_product_ordering_migrations',
      'sql',
    );
    expect(fs.existsSync(sqlDir)).toBe(true);
    expect(fs.readdirSync(sqlDir).some((f) => f.endsWith('.sql'))).toBe(true);
    // Adding a migration to the bundled sql/ changes the trigger hash, so CFN re-invokes the CR.
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-po-migrations-hash-'));
    try {
      fs.cpSync(path.join(MIGRATION_ENTRY, 'src'), path.join(tmp, 'src'), { recursive: true });
      const before = bundledContentHash(tmp);
      expect(before).toBe(hash);
      fs.writeFileSync(
        path.join(tmp, 'src', 'galaxy_product_ordering_migrations', 'sql', '9999_probe.sql'),
        'SELECT 1;',
      );
      expect(bundledContentHash(tmp)).not.toBe(before);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  test('no new resource appears: same Lambda, SQS, role, policy, log group and CR inventory', () => {
    const template = synthProductOrdering();
    // Absent resource families: no secret, table, schedule, SSM parameter, function URL,
    // IAM user, event rule/bus or state machine.
    for (const type of [
      'AWS::SecretsManager::Secret',
      'AWS::DynamoDB::Table',
      'AWS::Scheduler::Schedule',
      'AWS::SSM::Parameter',
      'AWS::Lambda::Url',
      'AWS::IAM::User',
      'AWS::Events::Rule',
      'AWS::Events::EventBus',
      'AWS::StepFunctions::StateMachine',
    ]) {
      expect(template.findResources(type)).toEqual({});
    }
    // Pinned counts of the delivered resources.
    expect(Object.keys(template.findResources('AWS::SQS::Queue'))).toHaveLength(2);
    expect(Object.keys(template.findResources('AWS::VerifiedPermissions::Policy'))).toHaveLength(3);
    expect(Object.keys(template.findResources('AWS::IAM::Role'))).toHaveLength(8);
    expect(Object.keys(template.findResources('AWS::Lambda::Function'))).toHaveLength(8);
    expect(Object.keys(template.findResources('AWS::Logs::LogGroup'))).toHaveLength(6);
    expect(Object.keys(template.findResources('Custom::GalaxyProductOrderingMigrations'))).toHaveLength(1);
    expect(Object.keys(template.findResources('Custom::GalaxyProductOrderingContentSeed'))).toHaveLength(1);
    expect(Object.keys(template.findResources('Custom::GalaxyProductOrderingHubCallerSeed'))).toHaveLength(1);
    // Exactly the five Galaxy handlers plus the three CDK Provider framework Lambdas.
    const handlers = Object.values(template.findResources('AWS::Lambda::Function'))
      .map((f) => (f.Properties as { Handler?: string }).Handler ?? '')
      .sort();
    expect(handlers).toEqual([
      'framework.onEvent',
      'framework.onEvent',
      'framework.onEvent',
      'galaxy_integration_hub_seed.handler.lambda_handler',
      'galaxy_product_ordering_migrations.handler.lambda_handler',
      'product_ordering.consumer.handler',
      'product_ordering.router.handler',
      'product_ordering.seed.lambda_handler',
    ]);
  });
});