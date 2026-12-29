import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { ServiceCatalogStack } from '../lib/service-catalog-stack';

/**
 * Service-catalog stack tests (add-service-catalog tasks 6.2 + 6.3).
 * Mirrors product-catalog-stack.test.ts: one synth in `beforeAll`, then asserts
 * the throttle/authorizer seam, env, the IAM grant lists (least privilege),
 * the Cedar policy texts (with client-id interpolation), the group + role seed,
 * the outputs and migration-bundle byte parity.
 */

let cachedTemplate: Template | undefined;
let cachedOutdir = '';

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const PRODUCT_CATALOG_ENDPOINT = 'https://pc-api.example.com';

function synth(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  cachedOutdir = fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-service-catalog-test-'));
  const app = new cdk.App({ outdir: cachedOutdir });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new ServiceCatalogStack(app, 'Galaxy-dev-ServiceCatalog', {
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
    m2mClientId: 'service-m2m-id-5678',
    productCatalogApiEndpoint: PRODUCT_CATALOG_ENDPOINT,
    // add-service-ordering task 7.1 (D4/ADR-0015): the service-ordering M2M
    // client id joins the audience (additive).
    serviceOrderingM2mClientId: 'service-ordering-m2m-id-9012',
    orchestrationM2mClientId: 'orchestration-m2m-id-9999',
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

beforeAll(() => {
  synth();
}, 300_000);

function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synth().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

function propsOfHandler(handler: string): {
  MemorySize?: number;
  Timeout?: number;
  Environment?: { Variables?: Record<string, unknown> };
} {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  return synth().findResources('AWS::Lambda::Function')[ids[0]].Properties as never;
}

function envOfHandler(handler: string): Record<string, unknown> {
  return propsOfHandler(handler).Environment?.Variables ?? {};
}

function cedarPolicies(): Array<{ name: string; statementJson: string }> {
  const policies = synth().findResources('AWS::VerifiedPermissions::Policy');
  return Object.values(policies).map((p) => ({
    name: (p.Properties as { Name?: string }).Name ?? '',
    statementJson: JSON.stringify(
      (p.Properties as { Definition?: { Static?: { Statement?: unknown } } }).Definition?.Static
        ?.Statement ?? '',
    ),
  }));
}

function iamPolicyDocs(): Array<{ doc: string; statements: Array<{ Action: unknown; Resource: unknown }> }> {
  const policies = synth().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) => {
    const document = (p.Properties as { PolicyDocument: { Statement: never[] } }).PolicyDocument;
    return { doc: JSON.stringify(document), statements: document.Statement };
  });
}

const API_HANDLER = 'service_catalog.router.handler';
const MIGRATION_HANDLER = 'galaxy_service_catalog_migrations.handler.lambda_handler';
const ROLE_SEED_HANDLER = 'galaxy_service_catalog_seed.handler.lambda_handler';
const CONTENT_SEED_HANDLER = 'service_catalog.seed.lambda_handler';

describe('ServiceCatalogStack — HTTP API (6.2)', () => {
  test('API is named galaxy-dev-service-catalog', () => {
    synth().hasResourceProperties('AWS::ApiGatewayV2::Api', { Name: 'galaxy-dev-service-catalog' });
  });

  test('stage throttle is explicit: rateLimit 100, burstLimit 50', () => {
    synth().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: { ThrottlingRateLimit: 100, ThrottlingBurstLimit: 50 },
    });
  });

  test('authorizer seam unset and no function URLs', () => {
    expect(synth().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
    expect(synth().findResources('AWS::Lambda::Url')).toEqual({});
  });

  test('one proxy route ANY /tmf-api/serviceCatalogManagement/v5/{proxy+}', () => {
    const routes = Object.values(synth().findResources('AWS::ApiGatewayV2::Route')).map(
      (r) => (r.Properties as { RouteKey?: string }).RouteKey,
    );
    expect(routes).toEqual(['ANY /tmf-api/serviceCatalogManagement/v5/{proxy+}']);
  });
});

describe('ServiceCatalogStack — Lambda configuration (6.2)', () => {
  test('router Lambda is 512 MB / 30 s on python3.13 arm64', () => {
    const props = propsOfHandler(API_HANDLER) as { MemorySize?: number; Timeout?: number };
    expect(props.MemorySize).toBe(512);
    expect(props.Timeout).toBe(30);
    const fn = Object.values(synth().findResources('AWS::Lambda::Function')).find(
      (f) => (f.Properties as { Handler?: string }).Handler === API_HANDLER,
    )!.Properties as { Runtime?: string; Architectures?: string[] };
    expect(fn.Runtime).toBe('python3.13');
    expect(fn.Architectures).toEqual(['arm64']);
  });

  test('router env per the design Configuration table; FORCE_FAIL never set; no secrets', () => {
    const env = envOfHandler(API_HANDLER);
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // add-service-ordering task 7.1 (D4/ADR-0015): the service-ordering M2M
    // client id joins the audience (additive) — service-ordering reads/
    // evaluates the catalog with its own dedicated M2M token. add-orchestration:
    // the orchestration M2M client id also joins (additive) — orchestration reads
    // the published pattern / service spec at plan-build time (board m-1252).
    expect(env.GALAXY_AUTH_AUDIENCE).toBe(
      'web-client-id-1234,service-m2m-id-5678,service-ordering-m2m-id-9012,orchestration-m2m-id-9999',
    );
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('service-m2m-id-5678');
    expect(String(env.GALAXY_AUTH_TOKEN_ENDPOINT)).toContain('amazoncognito.com/oauth2/token');
    expect(env.GALAXY_PRODUCT_CATALOG_URL).toBe(
      `${PRODUCT_CATALOG_ENDPOINT}/tmf-api/productCatalogManagement/v5`,
    );
    // The client's timeouts are code constants (connect 1 s / read 3 s); no env var.
    expect(env.GALAXY_PRODUCT_CATALOG_TIMEOUT_SECONDS).toBeUndefined();
    expect(env.POWERTOOLS_METRICS_NAMESPACE).toBe('Galaxy');
    // add-orchestration deploy dry-run (board m-1251): the hub registry id
    // joins the known-systems vocabulary so a pattern's call-system step can name
    // the integration-hub stub (the hub-completed durable wait correlates on
    // <systemId>#<externalRef> and the stub calls back to /callbacks/<systemId>).
    expect(env.GALAXY_KNOWN_SYSTEMS).toBe('cosmos,oso,nrm,cpq,integration-hub-stub');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
  });

  test('migration and seed Lambdas connect as the admin DSQL role', () => {
    for (const handler of [MIGRATION_HANDLER, ROLE_SEED_HANDLER, CONTENT_SEED_HANDLER]) {
      expect(envOfHandler(handler).GALAXY_DSQL_USER).toBe('admin');
    }
  });

  test('log groups retain 14 days', () => {
    const groups = Object.values(synth().findResources('AWS::Logs::LogGroup'));
    expect(groups.length).toBeGreaterThanOrEqual(4);
    for (const g of groups) {
      expect((g.Properties as { RetentionInDays?: number }).RetentionInDays).toBe(14);
    }
  });
});

describe('ServiceCatalogStack — bundled code (follow-up m-0130)', () => {
  test('router and content-seed share an asset that bundles the DSL lib and the DSQL connector', () => {
    const fns = synth().findResources('AWS::Lambda::Function');
    const assetDirs = new Set<string>();
    for (const handler of [API_HANDLER, CONTENT_SEED_HANDLER]) {
      const id = functionIdsByHandler([handler])[0];
      const key = JSON.stringify(
        (fns[id].Properties as { Code: { S3Key: unknown } }).Code.S3Key,
      );
      const hash = /([0-9a-f]{64})\.zip/.exec(key)?.[1];
      expect(hash).toBeDefined();
      assetDirs.add(`asset.${hash}`);
    }
    expect(assetDirs.size).toBe(1);
    const dir = path.join(cachedOutdir, [...assetDirs][0]);
    for (const mod of [
      'service_catalog',
      'galaxy_fulfillment_dsl',
      'galaxy_common',
      'aurora_dsql_psycopg',
      'psycopg',
      'pydantic',
    ]) {
      expect(fs.existsSync(path.join(dir, mod))).toBe(true);
    }
    expect(fs.existsSync(path.join(dir, 'service_catalog', 'seed.py'))).toBe(true);
  });
});

describe('ServiceCatalogStack — IAM grants (6.2, least privilege)', () => {
  test('API role grants ALL FIVE idempotency verbs on the shared table', () => {
    const idem = iamPolicyDocs().find(({ doc }) => doc.includes('dynamodb:GetItem'));
    expect(idem).toBeDefined();
    expect(idem!.doc).toContain('table/galaxy-idempotency');
    for (const verb of ['GetItem', 'PutItem', 'UpdateItem', 'ConditionCheckItem', 'DeleteItem']) {
      expect(idem!.doc).toContain(`dynamodb:${verb}`);
    }
  });

  test('IsAuthorized on the policy-store ARN', () => {
    const vp = iamPolicyDocs().find(({ doc }) => doc.includes('verifiedpermissions:IsAuthorized'));
    expect(vp).toBeDefined();
    expect(vp!.doc).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
  });

  test('GetSecretValue only on the service-catalog secret path', () => {
    const matches = iamPolicyDocs().filter(({ doc }) => doc.includes('secretsmanager:'));
    // 2: the API role + the expiry-sweep role (task 9.2) — both confined to
    // the service-catalog secret path.
    expect(matches).toHaveLength(2);
    for (const m of matches) {
      expect(m.doc).toContain('secret:galaxy/dev/service-catalog/m2m-client-secret*');
      expect(m.doc).not.toContain('product-catalog');
      expect(m.doc).toContain('secretsmanager:GetSecretValue');
      expect(m.doc).not.toContain('secretsmanager:Create');
    }
  });

  test('DSQL connect + admin on the cluster ARN', () => {
    const dsql = iamPolicyDocs().filter(({ doc }) => doc.includes('dsql:DbConnectAdmin'));
    // router + migration + role seed + content seed + expiry sweep (9.2)
    expect(dsql).toHaveLength(5);
    for (const d of dsql) {
      expect(d.doc).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    }
  });

  test('no SQS / PutEvents / blanket wildcard grants in any stack-owned role', () => {
    for (const { doc, statements } of iamPolicyDocs()) {
      expect(doc).not.toContain('sqs:');
      expect(doc).not.toContain('events:PutEvents');
      expect(doc).not.toContain('"*"');
      for (const s of statements) {
        const resources = JSON.stringify(s.Resource);
        // The only trailing wildcard allowed is the Secrets Manager path suffix
        // and the Provider framework's invoke grant (`:*` on a Lambda ARN).
        if (resources.includes('*') && !resources.includes('secret:galaxy/dev/service-catalog')) {
          expect(JSON.stringify(s.Action)).toContain('lambda:InvokeFunction');
        }
      }
    }
  });

  test('seed/migration roles carry DSQL only (no VP, DynamoDB, secrets)', () => {
    const docs = iamPolicyDocs().filter(
      ({ doc }) =>
        doc.includes('dsql:DbConnectAdmin') &&
        !doc.includes('verifiedpermissions:IsAuthorized') &&
        // The expiry-sweep role (9.2) legitimately carries the M2M secret
        // grant — checked in its own test below.
        !doc.includes('secretsmanager:'),
    );
    expect(docs).toHaveLength(3);
    for (const d of docs) {
      expect(d.doc).not.toContain('dynamodb:');
      expect(d.doc).not.toContain('secretsmanager:');
    }
  });

  // add-catalog-effective-dates-and-promotion task 9.2 (design › Security and
  // IAM; threat-model TM-05/m-1802, TM-S2): the sweep role's least privilege.
  test('the sweep role is least-privilege: DSQL + the M2M secret path only', () => {
    // The sweep role is the DSQL+secret doc WITHOUT the API role's VP /
    // DynamoDB grants.
    const docs = iamPolicyDocs().filter(
      ({ doc }) =>
        doc.includes('dsql:DbConnectAdmin') &&
        doc.includes('secretsmanager:GetSecretValue') &&
        !doc.includes('verifiedpermissions:') &&
        !doc.includes('dynamodb:'),
    );
    expect(docs).toHaveLength(1);
    expect(docs[0].doc).toContain('secret:galaxy/dev/service-catalog/m2m-client-secret');
    // TM-05/m-1802: cluster-wide admin accepted (ICA-12 — DSQL offers no
    // finer grant); the sweep code path performs only › Workflows A.
    expect(docs[0].doc).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    // NO VP, NO DynamoDB, NO SQS/S3 on the sweep role.
    expect(docs[0].doc).not.toContain('verifiedpermissions:');
    expect(docs[0].doc).not.toContain('dynamodb:');
    expect(docs[0].doc).not.toContain('sqs:');
    expect(docs[0].doc).not.toContain('s3:');
  });
});

// add-catalog-effective-dates-and-promotion task 9.2 (design › Security and
// IAM / › Configuration / › Workflows A; threat-model TM-05/m-1802, TM-S2).
describe('ServiceCatalogStack — expiry sweep (9.2)', () => {
  const SWEEP_HANDLER = 'service_catalog.sweep.handler';

  test('the sweep Lambda exists with the documented env and NO inbound-auth env', () => {
    const env = envOfHandler(SWEEP_HANDLER);
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('service-m2m-id-5678');
    expect(String(env.GALAXY_AUTH_TOKEN_ENDPOINT)).toContain('amazoncognito.com/oauth2/token');
    // No inbound-token config, no idempotency table, no VP store (a scheduled
    // invocation carries no JWT and no idempotency key — design › Configuration).
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
  });

  test('one Scheduler schedule drives the sweep at rate(15 minutes) by default', () => {
    const schedules = synth().findResources('AWS::Scheduler::Schedule');
    expect(Object.keys(schedules)).toHaveLength(1);
    const props = Object.values(schedules)[0].Properties as {
      Name?: string;
      ScheduleExpression?: string;
    };
    expect(props.Name).toBe('galaxy-dev-service-catalog-expiry-sweep');
    expect(props.ScheduleExpression).toBe('rate(15 minutes)');
  });

  test('the scheduler execution role holds lambda:InvokeFunction on the sweep function only', () => {
    // The CDK custom-resources Provider framework roles also carry
    // lambda:InvokeFunction (onEvent invocation + lambda:GetFunction); the
    // scheduler role is the one WITHOUT the framework's GetFunction verb.
    const docs = iamPolicyDocs()
      .filter(
        ({ doc }) => doc.includes('lambda:InvokeFunction') && !doc.includes('lambda:GetFunction'),
      )
      .map(({ doc }) => doc);
    expect(docs).toHaveLength(1);
    // The sweep function ARN (logical id of the sweep Lambda).
    const sweepIds = functionIdsByHandler([SWEEP_HANDLER]);
    expect(sweepIds).toHaveLength(1);
    expect(docs[0]).toContain(sweepIds[0]);
  });
});

describe('ServiceCatalogStack — Cedar policies and authorization wiring (6.3)', () => {
  test('serviceDesigner policy permits manageServiceCatalog, guarded on User', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/serviceDesignerManageServiceCatalog');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('GalaxyIdentity::Action::\\"manageServiceCatalog\\"');
    expect(policy!.statementJson).toContain('roles.contains(\\"serviceDesigner\\")');
    expect(policy!.statementJson).toContain('principal is User');
  });

  test('catalogManager is NOT granted manageServiceCatalog', () => {
    for (const p of cedarPolicies()) {
      expect(p.statementJson).not.toContain('catalogManager');
    }
  });

  test('publish binding pins the registry client id to sourceComponent "service-catalog"', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/serviceCatalogPublishBinding');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('Client::\\"service-m2m-id-5678\\"');
    expect(policy!.statementJson).toContain('publishEvent');
    expect(policy!.statementJson).toContain('sourceComponent == \\"service-catalog\\"');
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('exactly six policies, all with the name/ prefix', () => {
    const names = cedarPolicies().map((p) => p.name);
    // 6: serviceDesigner permit, publish binding, reference-data permit,
    // dev-only authoring forbid, rollback permit (task 9.1), and the
    // archetype-registry permit (add-archetype-registry task 7.1).
    expect(names).toHaveLength(6);
    for (const n of names) expect(n).toMatch(/^name\//);
  });

  // add-catalog-effective-dates-and-promotion task 9.1 (design › Security and
  // IAM policy 1; threat-model TM-01/TM-E2): the `has`-guarded fail-closed
  // dev-only authoring forbid.
  test('the dev-only authoring forbid is the has-guarded fail-closed form', () => {
    const policy = cedarPolicies().find(
      (p) => p.name === 'name/serviceCatalogDevOnlyAuthoringForbid',
    );
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('forbid(principal');
    expect(policy!.statementJson).toContain('manageServiceCatalog');
    // TM-01: the `has` guard — a missing context key makes the `unless`
    // false, the forbid matches and the request DENIES (fail-closed). The
    // plain `when { context.environment != "dev" }` form is fail-open and
    // must never appear.
    expect(policy!.statementJson).toContain('unless { context has environment');
    expect(policy!.statementJson).toContain('context.environment == \\"dev\\"');
    expect(policy!.statementJson).not.toContain('when { context.environment != ');
  });

  // task 9.1 (design › Security and IAM policy 2): the serviceDesigner
  // rollback permit; admin rides the adminFullAccess blanket.
  test('the rollback permit is serviceDesigner-only and User-guarded', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/serviceCatalogRollbackPromotion');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('rollbackCatalogPromotion');
    expect(policy!.statementJson).toContain('principal is User');
    expect(policy!.statementJson).toContain('roles.contains(\\"serviceDesigner\\")');
  });

  // task 9.1 (design › Security and IAM policy 3; threat-model TM-E1):
  // approveCatalogPromotion has NO permit policy — admin-only by design.
  test('NO policy permits approveCatalogPromotion (admin rides the blanket)', () => {
    for (const p of cedarPolicies()) {
      expect(p.statementJson).not.toContain('approveCatalogPromotion');
    }
  });

  // add-reference-data-management task 5.1 (design › Security and IAM;
  // threat-model F6/V-5): the additive fail-closed manageReferenceData permit.
  test('the reference-data policy is User-only and gates on admin/orderOperations', () => {
    const policy = cedarPolicies().find(
      (p) => p.name === 'name/serviceCatalogManageReferenceData',
    );
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('manageReferenceData');
    // ICA-08: `principal is User` only — no M2M client can mutate.
    expect(policy!.statementJson).toContain('principal is User');
    expect(policy!.statementJson).toContain('roles.contains(\\"admin\\")');
    expect(policy!.statementJson).toContain('roles.contains(\\"orderOperations\\")');
    expect(policy!.statementJson).not.toContain('Client::');
  });

  // add-archetype-registry task 7.1 (design › Security and IAM; threat-model
  // E-1/E-2/E-3/E-4): the additive fail-closed manageArchetypeRegistry permit.
  test('the archetype-registry permit is User-only and gates on admin/serviceDesigner', () => {
    const policy = cedarPolicies().find(
      (p) => p.name === 'name/serviceCatalogManageArchetypeRegistry',
    );
    expect(policy).toBeDefined();
    // Exact statement per design › Security and IAM.
    const expectedStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageArchetypeRegistry", resource) ' +
      'when { principal is User && (principal.roles.contains("admin") ' +
      '|| principal.roles.contains("serviceDesigner")) };';
    expect(policy!.statementJson).toBe(JSON.stringify(expectedStatement));
    expect(policy!.statementJson).toContain('manageArchetypeRegistry');
    // E-3/E-4: `principal is User` only — a Client principal has no `roles`
    // and fails closed; the action is manageArchetypeRegistry, not
    // manageServiceCatalog.
    expect(policy!.statementJson).toContain('principal is User');
    expect(policy!.statementJson).toContain('roles.contains(\\"admin\\")');
    expect(policy!.statementJson).toContain('roles.contains(\\"serviceDesigner\\")');
    expect(policy!.statementJson).not.toContain('Client::');
    expect(policy!.statementJson).not.toContain('manageServiceCatalog');
  });

  test('no forbid policy attaches to manageArchetypeRegistry (definitions are environment-less)', () => {
    for (const p of cedarPolicies()) {
      if (p.statementJson.includes('manageArchetypeRegistry')) {
        expect(p.statementJson).not.toContain('forbid(');
      }
    }
  });

  test('serviceDesigner Cognito group is declared', () => {
    synth().hasResourceProperties('AWS::Cognito::UserPoolGroup', { GroupName: 'serviceDesigner' });
  });

  test('role seed CR exists, depends on migrations; its handler seeds serviceDesigner', () => {
    const seeds = synth().findResources('Custom::GalaxyServiceCatalogRoleSeed');
    const migrations = Object.keys(synth().findResources('Custom::GalaxyServiceCatalogMigrations'));
    expect(Object.keys(seeds)).toHaveLength(1);
    const dependsOn = (Object.values(seeds)[0].DependsOn ?? []) as string[];
    expect(dependsOn).toContain(migrations[0]);
    const handlerSrc = fs.readFileSync(
      path.join(
        __dirname,
        '..',
        'lambda',
        'service-catalog-seed',
        'src',
        'galaxy_service_catalog_seed',
        'handler.py',
      ),
      'utf8',
    );
    expect(handlerSrc).toContain('"serviceDesigner"');
    expect(handlerSrc).toContain('ON CONFLICT (name) DO NOTHING');
    expect(handlerSrc).not.toContain('catalogManager');
  });

  test('content seed CR depends on migrations', () => {
    const seeds = synth().findResources('Custom::GalaxyServiceCatalogContentSeed');
    const migrations = Object.keys(synth().findResources('Custom::GalaxyServiceCatalogMigrations'));
    expect(Object.keys(seeds)).toHaveLength(1);
    expect((Object.values(seeds)[0].DependsOn ?? []) as string[]).toContain(migrations[0]);
  });
});

// add-archetype-registry task 7.1 (design › Configuration; threat-model
// F-4/V-6): the service-catalog API endpoint SSM parameter, written only by
// CloudFormation — no runtime role holds ssm:PutParameter.
describe('ServiceCatalogStack — API endpoint SSM parameter (7.1)', () => {
  const PARAM_NAME = '/galaxy/dev/service-catalog/api-endpoint';

  test('one standard String parameter /galaxy/dev/service-catalog/api-endpoint with the API base URL', () => {
    const params = synth().findResources('AWS::SSM::Parameter');
    expect(Object.keys(params)).toHaveLength(1);
    const props = Object.values(params)[0].Properties as {
      Name?: string;
      Type?: string;
      Value?: unknown;
    };
    expect(props.Name).toBe(PARAM_NAME);
    expect(props.Type).toBe('String');
    // Value = `${apiEndpoint}${API_BASE}`: the API Gateway endpoint attribute
    // plus the TMF633 v5 base path.
    const apiIds = Object.keys(synth().findResources('AWS::ApiGatewayV2::Api'));
    expect(apiIds).toHaveLength(1);
    const valueJson = JSON.stringify(props.Value);
    expect(valueJson).toContain(apiIds[0]);
    expect(valueJson).toContain('ApiEndpoint');
    expect(valueJson).toContain('/tmf-api/serviceCatalogManagement/v5');
  });

  test('no stack role policy contains ssm:PutParameter (the parameter is CFN-managed)', () => {
    for (const { doc } of iamPolicyDocs()) {
      expect(doc).not.toContain('ssm:PutParameter');
    }
  });

  test('the service-catalog stack keeps zero SSM grants on any role', () => {
    for (const { doc } of iamPolicyDocs()) {
      expect(doc).not.toContain('ssm:');
    }
  });
});

describe('ServiceCatalogStack — outputs (6.2)', () => {
  test('ApiEndpoint and M2MClientId', () => {
    const outputs = (synth().toJSON().Outputs ?? {}) as Record<string, { Value?: unknown }>;
    expect(Object.keys(outputs).sort()).toEqual(['ApiEndpoint', 'M2MClientId']);
    expect(outputs.M2MClientId.Value).toBe('service-m2m-id-5678');
  });
});

describe('ServiceCatalogStack — migration bundle parity (6.2)', () => {
  const root = path.join(__dirname, '..', '..');
  const bundled = path.join(
    __dirname,
    '..',
    'lambda',
    'service-catalog-migrations',
    'src',
    'galaxy_service_catalog_migrations',
    'sql',
  );

  function sqlFiles(dir: string): Map<string, Buffer> {
    const files = new Map<string, Buffer>();
    for (const name of fs.readdirSync(dir)) {
      if (name.endsWith('.sql')) files.set(name, fs.readFileSync(path.join(dir, name)));
    }
    return files;
  }

  test('bundled sql is byte-identical to services/service-catalog/{migrations,outbox}', () => {
    const source = new Map<string, Buffer>([
      ...sqlFiles(path.join(root, 'services', 'service-catalog', 'migrations')),
      ...sqlFiles(path.join(root, 'services', 'service-catalog', 'outbox')),
    ]);
    const copy = sqlFiles(bundled);
    expect(source.size).toBeGreaterThan(0);
    expect([...copy.keys()].sort()).toEqual([...source.keys()].sort());
    for (const [name, content] of source) {
      expect(copy.get(name)!.equals(content)).toBe(true);
    }
  });
});
