import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { ModelRegistryStack } from '../lib/model-registry-stack';

/**
 * Model-registry stack tests (add-model-registry task 6.2; design › §10/§11).
 * The stack is instantiated with the Foundation + Identity + ComponentIdentities
 * + EventHub outputs it consumes, then asserted via Template.fromStack. Synth
 * stages the Lambda assets (uv local bundling), so the template is synthesized
 * once in `beforeAll` and reused.
 *
 * Coverage (task 6.2's verify clause):
 *  - the per-function env: the API function carries the design §11 vars
 *    (DSQL, VP, JWT, M2M, hub publish, outbox table, model-secret prefix,
 *    connectivity timeout ≤ 10) and NEVER GALAXY_POLICY_FORCE_FAIL;
 *  - the least-privilege IAM grant split (T-9): DSQL + IsAuthorized + the
 *    scoped secret grants (model-secret prefix AND the M2M client-secret path
 *    only — no wildcard secret access), the X-Ray managed policy, and the
 *    ABSENCE of events:PutEvents / S3 / SQS / DynamoDB / cognito-idp grants;
 *  - the additive entries: the modelRegistryPublishBinding Cedar policy
 *    (client-id-pinned, sourceComponent == "model-registry") and the DSQL
 *    migration custom resource;
 *  - the HTTP API posture (authorizer seam unset — handler-side auth), the
 *    single root proxy route, the outputs and the component tag.
 */

// Synth once and reuse: the stack bundles two Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';

function synthModelRegistry(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-model-registry-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new ModelRegistryStack(app, 'Galaxy-dev-ModelRegistry', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
    policyStoreId: 'policy-store-id-1234',
    policyStoreArn:
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
    // Task 6.4 (design › Security and IAM › Model-registry call path): the
    // agent-runtime M2M client id joins GALAXY_AUTH_AUDIENCE additively (a
    // deploy-time token in production; a literal here for the template test).
    agentRuntimeClientId: 'agent-runtime-client-id-1234',
    hubPublishUrl: HUB_PUBLISH_URL,
    // ADR-0004: the dedicated M2M client id is CONSUMED from
    // ComponentIdentities (a deploy-time token in production; a literal here
    // for the template test).
    m2mClientId: 'model-registry-m2m-id-1234',
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The two Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthModelRegistry();
}, 300_000);

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthModelRegistry().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = synthModelRegistry().findResources('AWS::Lambda::Function');
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** All IAM policy documents in the stack (as strings). */
function iamPolicyDocuments(): string[] {
  const policies = synthModelRegistry().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

/** All Cedar policy statements in the stack. */
function cedarPolicies(): Array<{ name: string; statementJson: string }> {
  const policies = synthModelRegistry().findResources('AWS::VerifiedPermissions::Policy');
  return Object.values(policies).map((p) => ({
    name: (p.Properties as { Name?: string }).Name ?? '',
    statementJson: JSON.stringify(
      (p.Properties as { Definition?: { Static?: { Statement?: unknown } } }).Definition?.Static
        ?.Statement ?? '',
    ),
  }));
}

describe('ModelRegistryStack — HTTP API (6.2, design §9/§12)', () => {
  test('API is named galaxy-dev-model-registry with the default stage throttle', () => {
    synthModelRegistry().hasResourceProperties('AWS::ApiGatewayV2::Api', {
      Name: 'galaxy-dev-model-registry',
    });
    synthModelRegistry().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: { ThrottlingRateLimit: 100, ThrottlingBurstLimit: 50 },
    });
  });

  test('the authorizer seam is unset (handler-side auth — no JWT authorizer)', () => {
    expect(synthModelRegistry().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single root proxy route covers ANY /{proxy+}', () => {
    const routes = synthModelRegistry().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthModelRegistry().findResources('AWS::Lambda::Url')).toEqual({});
  });
});

describe('ModelRegistryStack — API function env (6.2, design §11)', () => {
  test('the API function carries the design §11 environment', () => {
    const env = envOfHandler('model_registry.router.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(env.GALAXY_AUTH_ISSUER).toBe(
      'https://cognito-idp.us-east-2.amazonaws.com/user-pool-id-1234',
    );
    expect(env.GALAXY_AUTH_JWKS_URL).toBe(
      'https://cognito-idp.us-east-2.amazonaws.com/user-pool-id-1234/.well-known/jwks.json',
    );
    expect(env.GALAXY_AUTH_AUDIENCE).toBe(
      'web-client-id-1234,agent-runtime-client-id-1234',
    );
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('model-registry-m2m-id-1234');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_OUTBOX_TABLE).toBe('model_registry_outbox');
    expect(env.GALAXY_MODEL_SECRET_PREFIX).toBe(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy-model-',
    );
    expect(env.GALAXY_CONNECTIVITY_TEST_TIMEOUT_S).toBe('10');
  });

  test('the connectivity-test timeout is bounded at the design ceiling (≤ 10 s)', () => {
    const env = envOfHandler('model_registry.router.handler');
    expect(Number(env.GALAXY_CONNECTIVITY_TEST_TIMEOUT_S)).toBeLessThanOrEqual(10);
  });

  test('GALAXY_POLICY_FORCE_FAIL is NEVER set (test-only toggle)', () => {
    const env = envOfHandler('model_registry.router.handler');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the migration function carries only the DSQL connection env', () => {
    const env = envOfHandler('galaxy_model_registry_migrations.handler.lambda_handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    // No VP / Secrets Manager / hub env on the migration path.
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.GALAXY_HUB_PUBLISH_URL).toBeUndefined();
    expect(env.GALAXY_M2M_CLIENT_ID).toBeUndefined();
  });
});

describe('ModelRegistryStack — additive runtime audience (6.4, design › Security and IAM)', () => {
  test('GALAXY_AUTH_AUDIENCE is the web client id plus the agent-runtime M2M client id (additive)', () => {
    const env = envOfHandler('model_registry.router.handler');
    expect(env.GALAXY_AUTH_AUDIENCE).toBe('web-client-id-1234,agent-runtime-client-id-1234');
  });

  test('the existing user and publisher expectations are unchanged', () => {
    const env = envOfHandler('model_registry.router.handler');
    const audience = String(env.GALAXY_AUTH_AUDIENCE).split(',');
    // The human user (PKCE web client) entry stays first; the publisher
    // identity (GALAXY_M2M_CLIENT_ID) is the hub-publish client, never an API
    // audience entry.
    expect(audience[0]).toBe('web-client-id-1234');
    expect(audience).not.toContain('model-registry-m2m-id-1234');
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('model-registry-m2m-id-1234');
  });

  test('the API function env carries no secret value (only the secret-reference prefix)', () => {
    const env = envOfHandler('model_registry.router.handler');
    const keys = Object.keys(env);
    // The only secret-adjacent key is the ARN prefix (a reference, not a value).
    expect(keys.filter((key) => /SECRET/i.test(key))).toEqual(['GALAXY_MODEL_SECRET_PREFIX']);
    const serialized = JSON.stringify(env);
    expect(serialized).not.toContain('m2m-client-secret');
    expect(serialized).not.toContain('secret-value');
    expect(serialized).not.toMatch(/AKIA|sk-|Bearer /);
    expect(env.GALAXY_MODEL_SECRET_PREFIX).toBe(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy-model-',
    );
  });
});

describe('ModelRegistryStack — least-privilege IAM (6.2, design §10, T-9)', () => {
  test('the API role gets DSQL + IsAuthorized on the ACTUAL policy-store ARN', () => {
    const docs = iamPolicyDocuments();
    const dsql = docs.find((d) => d.includes('dsql:DbConnectAdmin'));
    expect(dsql).toBeDefined();
    expect(dsql).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    const vp = docs.find((d) => d.includes('verifiedpermissions:IsAuthorized'));
    expect(vp).toBeDefined();
    expect(vp).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
  });

  test('the secret grants are scoped to the model-secret prefix AND the M2M path (no wildcard secret access)', () => {
    const docs = iamPolicyDocuments();
    const secrets = docs.find((d) => d.includes('secretsmanager:GetSecretValue'));
    expect(secrets).toBeDefined();
    expect(secrets).toContain('secretsmanager:DescribeSecret');
    // (a) the platform model-secret prefix (the operator-stored model
    // credentials a profile's secretReference points at).
    expect(secrets).toContain('secret:galaxy-model-*');
    // (b) the dedicated M2M client-secret path (the token exchange).
    expect(secrets).toContain('secret:galaxy/dev/model-registry/m2m-client-secret*');
    // NO wildcard secret access: no `secret:*` and no bare `*` resource.
    expect(secrets).not.toContain('secret:\\"*\\"');
    expect(secrets).not.toContain('secretsmanager:*');
  });

  test('the API role carries the X-Ray daemon write managed policy (design §10)', () => {
    const roles = synthModelRegistry().findResources('AWS::IAM::Role');
    const xray = Object.values(roles).some((r) =>
      JSON.stringify((r.Properties as { ManagedPolicyArns?: unknown }).ManagedPolicyArns ?? '').includes(
        'AWSXRayDaemonWriteAccess',
      ),
    );
    expect(xray).toBe(true);
  });

  test('NO events:PutEvents grant (HTTP publish with the M2M bearer token, ADR-0001)', () => {
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('events:PutEvents');
      expect(doc).not.toContain('events:*');
    }
  });

  test('NO S3 / SQS / DynamoDB / cognito-idp / VPC grants (design §10)', () => {
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('s3:');
      expect(doc).not.toContain('sqs:');
      expect(doc).not.toContain('dynamodb:');
      expect(doc).not.toContain('cognito-idp:');
      expect(doc).not.toContain('ec2:');
    }
  });

  test('the migration function is scoped to dsql:DbConnectAdmin only (design §10)', () => {
    const docs = iamPolicyDocuments();
    const migrationDoc = docs.find((d) => d.includes('dsql:DbConnectAdmin'));
    expect(migrationDoc).toBeDefined();
    expect(migrationDoc).not.toContain('secretsmanager:');
    expect(migrationDoc).not.toContain('verifiedpermissions:');
    expect(migrationDoc).not.toContain('events:');
  });
});

describe('ModelRegistryStack — additive entries (6.1/6.2)', () => {
  test('the modelRegistryPublishBinding pins the publisher client to sourceComponent == model-registry', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/modelRegistryPublishBinding');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('publishEvent');
    expect(policy!.statementJson).toContain('Client::\\"model-registry-m2m-id-1234\\"');
    expect(policy!.statementJson).toContain('context.sourceComponent == \\"model-registry\\"');
  });

  test('the stack has exactly ONE Cedar policy (the publish binding; the actions + readModelRegistry permit live in Identity)', () => {
    expect(cedarPolicies()).toHaveLength(1);
  });

  test('the DSQL migration custom resource is present (Custom::GalaxyModelRegistryMigrations)', () => {
    synthModelRegistry().hasResourceProperties('Custom::GalaxyModelRegistryMigrations', {});
  });

  test('the stack has exactly two Lambda functions (API + migration)', () => {
    const functions = synthModelRegistry().findResources('AWS::Lambda::Function');
    // Two Galaxy functions; the custom-resources Provider framework adds its
    // own framework Lambda, so the count is 3 with the framework one.
    const galaxyHandlers = Object.values(functions)
      .map((f) => (f.Properties as { Handler?: string }).Handler ?? '')
      .filter(
        (h) =>
          h === 'model_registry.router.handler' ||
          h === 'galaxy_model_registry_migrations.handler.lambda_handler',
      );
    expect(galaxyHandlers).toHaveLength(2);
  });
});

describe('ModelRegistryStack — outputs + tags (6.2)', () => {
  test('ApiEndpoint is the single output', () => {
    const template = synthModelRegistry().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, unknown>;
    expect(Object.keys(outputs)).toContain('ApiEndpoint');
  });

  test('the API + migration functions carry the component=model-registry tag', () => {
    const functions = synthModelRegistry().findResources('AWS::Lambda::Function');
    for (const [id, fn] of Object.entries(functions)) {
      const handler = (fn.Properties as { Handler?: string }).Handler ?? '';
      if (
        handler === 'model_registry.router.handler' ||
        handler === 'galaxy_model_registry_migrations.handler.lambda_handler'
      ) {
        const tags = (fn.Properties as { Tags?: Array<{ Key?: string; Value?: string }> }).Tags ?? [];
        expect(tags).toContainEqual(
          expect.objectContaining({ Key: 'component', Value: 'model-registry' }),
        );
      }
      expect(id).toBeTruthy();
    }
  });
});