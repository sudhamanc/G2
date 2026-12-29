import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { ProductCatalogStack } from '../lib/product-catalog-stack';

/**
 * Product-catalog stack tests (add-product-catalog task 6.1 + deploy-fix
 * ADR-0004). The stack is instantiated with the Foundation + Identity +
 * EventHub + ComponentIdentities outputs it consumes, then asserted via
 * Template.fromStack. Synth stages the Lambda assets (uv local bundling), so
 * the template is synthesized once in `beforeAll` and reused.
 *
 * Coverage (task 6.1's verify clause + the ADR-0004 topology):
 *  - the explicit stage throttle (TM-04) and the deliberately unset authorizer
 *    seam (D1);
 *  - the two Cedar policy texts — `manageProductSpecification` and the
 *    publish binding, INCLUDING the CONSUMED ComponentIdentities client-id
 *    interpolation (TM-02 resolution, ADR-0004);
 *  - the IAM grant lists: all five idempotency verbs (the m-0015 lesson),
 *    IsAuthorized on the policy-store ARN, GetSecretValue scoped to the
 *    product-catalog secret path, DSQL connect;
 *  - the custom resources (migrations, seed with its dependency — the local M2M
 *    provisioner/custom resource is REMOVED, ADR-0004), the catalogManager
 *    group, the env configuration (GALAXY_DSQL_USER=admin, GALAXY_POLICY_FORCE_FAIL
 *    never set) and the outputs (ApiEndpoint only — M2MClientId moved to
 *    ComponentIdentities).
 */

// Synth once and reuse: the stack bundles four Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';

function synthProductCatalog(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-product-catalog-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new ProductCatalogStack(app, 'Galaxy-dev-ProductCatalog', {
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
    // ADR-0004: the dedicated M2M client id is CONSUMED from ComponentIdentities
    // (a deploy-time token in production; a literal here for the template test).
    m2mClientId: 'component-m2m-id-1234',
    // add-product-ordering task 7.1 (D4/ADR-0009): the product-ordering M2M
    // client id joins the catalog's GALAXY_AUTH_AUDIENCE (additive audience
    // entry — product-ordering reads the catalog with its own M2M token).
    productOrderingM2mClientId: 'product-ordering-m2m-id-1234',
    // BB-DEV-2 (board m-0865): the billing-bridge M2M client id joins the
    // catalog's GALAXY_AUTH_AUDIENCE (additive audience entry — billing-bridge's
    // billability read (D12) is a direct M2M GET to product-catalog).
    billingBridgeM2mClientId: 'billing-bridge-m2m-id-1234',
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The four Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthProductCatalog();
}, 300_000);

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthProductCatalog().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = synthProductCatalog().findResources('AWS::Lambda::Function');
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** All Cedar policy statements in the stack (as template JSON strings). */
function cedarPolicies(): Array<{ name: string; statementJson: string }> {
  const policies = synthProductCatalog().findResources('AWS::VerifiedPermissions::Policy');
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
  const policies = synthProductCatalog().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

describe('ProductCatalogStack — HTTP API (6.1, D1/TM-04)', () => {
  test('stage throttle is set explicitly: rateLimit 100, burstLimit 50', () => {
    synthProductCatalog().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 50,
      },
    });
  });

  test('the authorizer seam is unset (no JWT authorizer on the API)', () => {
    expect(synthProductCatalog().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single proxy route covers ANY /tmf-api/productCatalogManagement/v5/{proxy+}', () => {
    const routes = synthProductCatalog().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /tmf-api/productCatalogManagement/v5/{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthProductCatalog().findResources('AWS::Lambda::Url')).toEqual({});
  });
});

describe('ProductCatalogStack — Cedar policies (6.1, D8/ADR-0003/TM-02)', () => {
  test('the catalogManager policy permits manageProductSpecification for the role', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/catalogManagerManageProductSpecification');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('manageProductSpecification');
    expect(policy!.statementJson).toContain('roles.contains(\\"catalogManager\\")');
    // ICA-08 pattern: the role-keyed policy is guarded on the principal type.
    expect(policy!.statementJson).toContain('principal is User');
  });

  test('the publish binding pins the dedicated client to sourceComponent "product-catalog"', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/productCatalogPublishBinding');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('publishEvent');
    expect(policy!.statementJson).toContain('sourceComponent == \\"product-catalog\\"');
    // ADR-0004 (TM-02 resolution): the client id is the CONSUMED
    // ComponentIdentities client id (the m2mClientId prop), interpolated into
    // the statement — NOT a local custom resource. In this template test the
    // prop is a literal; at deploy it is the ComponentIdentities token,
    // resolved by CloudFormation.
    expect(policy!.statementJson).toContain('component-m2m-id-1234');
    // The blanket `permit(principal is Client, …publishEvent…)` is NOT used.
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('all policy names carry the name/ prefix (the delivered ICA fix)', () => {
    const names = cedarPolicies().map((p) => p.name);
    // 5: catalogManager permit, publish binding, reference-data permit,
    // dev-only authoring forbid, rollback permit (task 9.1).
    expect(names).toHaveLength(5);
    for (const name of names) {
      expect(name).toMatch(/^name\//);
    }
  });

  // add-catalog-effective-dates-and-promotion task 9.1 (design › Security and
  // IAM policy 1; threat-model TM-01/TM-E2): the `has`-guarded fail-closed
  // dev-only authoring forbid.
  test('the dev-only authoring forbid is the has-guarded fail-closed form', () => {
    const policy = cedarPolicies().find(
      (p) => p.name === 'name/productCatalogDevOnlyAuthoringForbid',
    );
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('forbid(principal');
    expect(policy!.statementJson).toContain('manageProductSpecification');
    // TM-01: the `has` guard — a missing context key makes the `unless`
    // false, the forbid matches and the request DENIES (fail-closed). The
    // plain `when { context.environment != "dev" }` form is fail-open and
    // must never appear.
    expect(policy!.statementJson).toContain('unless { context has environment');
    expect(policy!.statementJson).toContain('context.environment == \\"dev\\"');
    expect(policy!.statementJson).not.toContain('when { context.environment != ');
  });

  // task 9.1 (design › Security and IAM policy 2): the catalogManager
  // rollback permit; admin rides the adminFullAccess blanket.
  test('the rollback permit is catalogManager-only and User-guarded', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/productCatalogRollbackPromotion');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('rollbackCatalogPromotion');
    expect(policy!.statementJson).toContain('principal is User');
    expect(policy!.statementJson).toContain('roles.contains(\\"catalogManager\\")');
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
      (p) => p.name === 'name/productCatalogManageReferenceData',
    );
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('manageReferenceData');
    // ICA-08: `principal is User` only — no M2M client can mutate.
    expect(policy!.statementJson).toContain('principal is User');
    expect(policy!.statementJson).toContain('roles.contains(\\"admin\\")');
    expect(policy!.statementJson).toContain('roles.contains(\\"orderOperations\\")');
    expect(policy!.statementJson).not.toContain('Client::');
  });
});

describe('ProductCatalogStack — IAM grants (6.1, m-0015 lesson)', () => {
  test('the API role grants ALL FIVE idempotency verbs on the shared table', () => {
    const docs = iamPolicyDocuments();
    const idempotency = docs.find(
      (d) =>
        d.includes('dynamodb:GetItem') &&
        d.includes('arn:aws:dynamodb:us-east-2:123456789012:table/galaxy-idempotency'),
    );
    expect(idempotency).toBeDefined();
    for (const verb of [
      'dynamodb:GetItem',
      'dynamodb:PutItem',
      'dynamodb:UpdateItem',
      'dynamodb:ConditionCheckItem',
      'dynamodb:DeleteItem',
    ]) {
      expect(idempotency).toContain(verb);
    }
  });

  test('the API role grants IsAuthorized on the policy store ARN (never a hand-built string)', () => {
    const docs = iamPolicyDocuments();
    const vp = docs.find((d) => d.includes('verifiedpermissions:IsAuthorized'));
    expect(vp).toBeDefined();
    expect(vp).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
  });

  test('the API role grants GetSecretValue scoped to the product-catalog secret path', () => {
    const docs = iamPolicyDocuments();
    const secrets = docs.find((d) => d.includes('secretsmanager:GetSecretValue'));
    expect(secrets).toBeDefined();
    expect(secrets).toContain('secret:galaxy/dev/product-catalog/m2m-client-secret');
    // No other secret path is granted.
    expect(secrets).not.toContain('galaxy/dev/identity/');
  });

  test('the API role grants DSQL connect on the cluster (ICA-12 admin pattern)', () => {
    const docs = iamPolicyDocuments();
    const dsql = docs.find(
      (d) =>
        d.includes('dsql:DbConnect') &&
        d.includes('dsql:DbConnectAdmin') &&
        d.includes('arn:aws:dsql:us-east-2:123456789012:cluster/abc123'),
    );
    expect(dsql).toBeDefined();
  });

  test('NO events:PutEvents grant — publication goes through the hub boundary (ADR-0001)', () => {
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('events:PutEvents');
    }
  });
});

// add-catalog-effective-dates-and-promotion task 9.2 (design › Security and
// IAM / › Configuration / › Workflows A; threat-model TM-05/m-1802, TM-S2).
describe('ProductCatalogStack — expiry sweep (9.2)', () => {
  const SWEEP_HANDLER = 'product_catalog.sweep.handler';

  test('the sweep Lambda exists with the documented env and NO inbound-auth env', () => {
    const env = envOfHandler(SWEEP_HANDLER);
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('component-m2m-id-1234');
    expect(String(env.GALAXY_AUTH_TOKEN_ENDPOINT)).toContain('amazoncognito.com/oauth2/token');
    // No inbound-token config, no idempotency table, no VP store (a scheduled
    // invocation carries no JWT and no idempotency key — design › Configuration).
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
  });

  test('the sweep role is least-privilege: DSQL + the M2M secret path only', () => {
    // The sweep role is the DSQL+secret doc WITHOUT the API role's VP /
    // DynamoDB grants.
    const docs = iamPolicyDocuments().filter(
      (d) =>
        d.includes('dsql:DbConnectAdmin') &&
        d.includes('secretsmanager:GetSecretValue') &&
        !d.includes('verifiedpermissions:') &&
        !d.includes('dynamodb:'),
    );
    expect(docs).toHaveLength(1);
    expect(docs[0]).toContain('secret:galaxy/dev/product-catalog/m2m-client-secret');
    // TM-05/m-1802: cluster-wide admin accepted (ICA-12 — DSQL offers no
    // finer grant); the sweep code path performs only › Workflows A.
    expect(docs[0]).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    // NO VP, NO DynamoDB, NO SQS/S3 on the sweep role.
    expect(docs[0]).not.toContain('verifiedpermissions:');
    expect(docs[0]).not.toContain('dynamodb:');
    expect(docs[0]).not.toContain('sqs:');
    expect(docs[0]).not.toContain('s3:');
  });

  test('one Scheduler schedule drives the sweep at rate(15 minutes) by default', () => {
    const schedules = synthProductCatalog().findResources('AWS::Scheduler::Schedule');
    expect(Object.keys(schedules)).toHaveLength(1);
    const props = Object.values(schedules)[0].Properties as {
      Name?: string;
      ScheduleExpression?: string;
    };
    expect(props.Name).toBe('galaxy-dev-product-catalog-expiry-sweep');
    expect(props.ScheduleExpression).toBe('rate(15 minutes)');
  });

  test('the scheduler execution role holds lambda:InvokeFunction on the sweep function only', () => {
    // The CDK custom-resources Provider framework roles also carry
    // lambda:InvokeFunction (onEvent invocation + lambda:GetFunction); the
    // scheduler role is the one WITHOUT the framework's GetFunction verb.
    const docs = iamPolicyDocuments().filter(
      (d) => d.includes('lambda:InvokeFunction') && !d.includes('lambda:GetFunction'),
    );
    expect(docs).toHaveLength(1);
    // The sweep function ARN (logical id of the sweep Lambda).
    const sweepIds = functionIdsByHandler([SWEEP_HANDLER]);
    expect(sweepIds).toHaveLength(1);
    expect(docs[0]).toContain(sweepIds[0]);
  });
});

describe('ProductCatalogStack — custom resources and group (6.1)', () => {
  test('the migrations custom resource is created (Custom::GalaxyProductCatalogMigrations)', () => {
    synthProductCatalog().hasResourceProperties('Custom::GalaxyProductCatalogMigrations', {});
  });

  test('the seed custom resource depends on the migrations custom resource', () => {
    const seed = synthProductCatalog().findResources('Custom::GalaxyProductCatalogSeed');
    const migrations = synthProductCatalog().findResources('Custom::GalaxyProductCatalogMigrations');
    const [seedId, seedResource] = Object.entries(seed)[0];
    expect(seedResource).toBeDefined();
    const dependsOn = (seedResource.DependsOn ?? []) as string[];
    expect(dependsOn.some((id) => id === Object.keys(migrations)[0])).toBe(true);
    expect(seedId).toBeTruthy();
  });

  test('the demo-content seed CR runs product_catalog.seed (add-intake-routing-and-agreement deploy-2)', () => {
    // The ContentSeed pattern (service-catalog / product-ordering precedent):
    // the service package's idempotent seed module creates the deterministic
    // demo product specification the CPQ agreement-path templates reference.
    const contentSeed = synthProductCatalog().findResources(
      'Custom::GalaxyProductCatalogContentSeed',
    );
    expect(Object.keys(contentSeed)).toHaveLength(1);
    expect(functionIdsByHandler(['product_catalog.seed.lambda_handler'])).toHaveLength(1);
  });

  test('the local M2M provisioner/custom resource is REMOVED (ADR-0004 — moved to ComponentIdentities)', () => {
    // The dedicated M2M client is now provisioned by the ComponentIdentities
    // registry stack; this stack consumes its client id. Removing the old
    // Custom::GalaxyProductCatalogM2MClient does NOT delete the client or
    // secret (the provisioner's Delete is a no-op, TM-06/T-21).
    expect(
      synthProductCatalog().findResources('Custom::GalaxyProductCatalogM2MClient'),
    ).toEqual({});
    // No M2M-provisioning Lambda remains in this stack.
    expect(
      functionIdsByHandler(['galaxy_m2m_provisioner.handler.lambda_handler']),
    ).toEqual([]);
  });

  test('the catalogManager Cognito group is created additively', () => {
    synthProductCatalog().hasResourceProperties('AWS::Cognito::UserPoolGroup', {
      GroupName: 'catalogManager',
    });
  });
});

describe('ProductCatalogStack — Lambda configuration (6.1)', () => {
  test('the API Lambda connects as the admin DSQL role and never sets GALAXY_POLICY_FORCE_FAIL', () => {
    const env = envOfHandler('product_catalog.router.handler');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the API Lambda receives the documented configuration env vars', () => {
    const env = envOfHandler('product_catalog.router.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // Audience: the PKCE client id + the consumed dedicated M2M client id
    // (ADR-0004) + the product-ordering M2M client id (add-product-ordering
    // task 7.1; D4/ADR-0009 — catalog reads with product-ordering's own M2M
    // token must pass audience validation). In this template test the client
    // ids are literals; at deploy they are the ComponentIdentities tokens.
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('web-client-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('component-m2m-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('product-ordering-m2m-id-1234');
    // BB-DEV-2 (board m-0865): the billing-bridge M2M client id joins the
    // catalog's GALAXY_AUTH_AUDIENCE — its billability read (D12) is a direct
    // M2M GET to product-catalog and must pass audience validation.
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('billing-bridge-m2m-id-1234');
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    // The dedicated M2M client id is the CONSUMED ComponentIdentities client id.
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('component-m2m-id-1234');
    expect(String(env.GALAXY_AUTH_TOKEN_ENDPOINT)).toContain('amazoncognito.com/oauth2/token');
    // The client SECRET is never an env var.
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
  });

  test('the migration and seed Lambdas connect as the admin DSQL role', () => {
    for (const handler of [
      'galaxy_product_catalog_migrations.handler.lambda_handler',
      'galaxy_product_catalog_seed.handler.lambda_handler',
    ]) {
      expect(envOfHandler(handler).GALAXY_DSQL_USER).toBe('admin');
    }
  });
});

// add-archetype-registry task 7.2 (design › Configuration and › Security and
// IAM; threat-model S-6/F-4, V-6): the product-catalog API function resolves
// the service-catalog registry endpoint from the deployment-owned SSM
// parameter, read-only on the exact parameter ARN.
describe('ProductCatalogStack — archetype registry endpoint config and IAM (7.2)', () => {
  const ENDPOINT_PARAMETER = '/galaxy/dev/service-catalog/api-endpoint';
  const ENDPOINT_PARAMETER_ARN =
    'arn:aws:ssm:us-east-2:123456789012:parameter/galaxy/dev/service-catalog/api-endpoint';

  /** The API Lambda's execution role logical id (its Function Role Fn::GetAtt). */
  function apiRoleLogicalId(): string {
    const ids = functionIdsByHandler(['product_catalog.router.handler']);
    expect(ids).toHaveLength(1);
    const fn = synthProductCatalog().findResources('AWS::Lambda::Function')[ids[0]];
    const role = (fn.Properties as { Role?: { 'Fn::GetAtt'?: string[] } }).Role;
    expect(role?.['Fn::GetAtt']).toHaveLength(2);
    return role!['Fn::GetAtt']![0];
  }

  /** The IAM policy documents attached to the API function's execution role. */
  function apiRolePolicies(): Array<{ Statement?: Array<Record<string, unknown>> }> {
    const roleId = apiRoleLogicalId();
    const policies = synthProductCatalog().findResources('AWS::IAM::Policy');
    return Object.values(policies)
      .filter((p) => {
        const roles = (p.Properties as { Roles?: Array<{ Ref?: string }> }).Roles ?? [];
        return roles.some((r) => r.Ref === roleId);
      })
      .map(
        (p) =>
          (
            p.Properties as {
              PolicyDocument?: { Statement?: Array<Record<string, unknown>> };
            }
          ).PolicyDocument ?? {},
      );
  }

  /** Actions of a policy statement, always as an array. */
  function actionsOf(statement: Record<string, unknown>): string[] {
    const action = statement.Action;
    if (Array.isArray(action)) {
      return action.map(String);
    }
    return action === undefined ? [] : [String(action)];
  }

  test('the API Lambda env names the service-catalog endpoint SSM parameter', () => {
    const env = envOfHandler('product_catalog.router.handler');
    expect(env.GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER).toBe(ENDPOINT_PARAMETER);
  });

  test('only the API Lambda receives GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER', () => {
    for (const handler of [
      'product_catalog.sweep.handler',
      'product_catalog.seed.lambda_handler',
      'galaxy_product_catalog_seed.handler.lambda_handler',
      'galaxy_product_catalog_migrations.handler.lambda_handler',
    ]) {
      expect(envOfHandler(handler).GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER).toBeUndefined();
    }
  });

  test('the API role grants ssm:GetParameter on the EXACT parameter ARN only', () => {
    const statements = apiRolePolicies().flatMap((p) => p.Statement ?? []);
    const ssmStatements = statements.filter((s) =>
      actionsOf(s).some((a) => a.startsWith('ssm:')),
    );
    expect(ssmStatements).toHaveLength(1);
    expect(actionsOf(ssmStatements[0])).toEqual(['ssm:GetParameter']);
    const resource = JSON.stringify(ssmStatements[0].Resource);
    expect(resource).toContain(ENDPOINT_PARAMETER_ARN);
    expect(resource).not.toContain('*');
  });

  test('only the API role holds an SSM grant, and no policy uses ssm:*', () => {
    const docsWithSsm = iamPolicyDocuments().filter((d) => d.includes('ssm:'));
    expect(docsWithSsm).toHaveLength(1);
    expect(docsWithSsm[0]).toContain('ssm:GetParameter');
    expect(docsWithSsm[0]).toContain(ENDPOINT_PARAMETER_ARN);
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('ssm:*');
    }
  });

  test('NO stack role policy contains ssm:PutParameter (deployment writes the parameter only)', () => {
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('ssm:PutParameter');
    }
  });

  test('no new stack, Lambda, secret or SSM parameter resource is added', () => {
    const template = synthProductCatalog();
    // The stack keeps its delivered five Galaxy Lambdas + the three
    // custom-resource provider framework handlers (8 total).
    expect(Object.keys(template.findResources('AWS::Lambda::Function'))).toHaveLength(8);
    expect(Object.keys(template.findResources('AWS::CloudFormation::Stack'))).toEqual([]);
    expect(Object.keys(template.findResources('AWS::SecretsManager::Secret'))).toEqual([]);
    // The parameter is created by ServiceCatalogStack (task 7.1); this stack reads it.
    expect(Object.keys(template.findResources('AWS::SSM::Parameter'))).toEqual([]);
  });
});

describe('ProductCatalogStack — outputs (6.1 + ADR-0004)', () => {
  test('ApiEndpoint is the only output (M2MClientId moved to ComponentIdentities)', () => {
    const template = synthProductCatalog().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    expect(Object.keys(outputs)).toHaveLength(1);
    const json = JSON.stringify(outputs);
    // ApiEndpoint: references the HTTP API's endpoint.
    expect(json).toContain('ApiEndpoint');
    // ADR-0004: the M2M client id is no longer an output of this stack.
    expect(json).not.toContain('M2MClientId');
  });
});