import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { IdentityAccessStack } from '../lib/identity-access-stack';

/**
 * Identity-access stack tests (add-notification-service task 8.4; board
 * m-2029 — the identity-access API split out of Galaxy-dev-Identity into
 * Galaxy-dev-IdentityAccess). The stack is instantiated with the Foundation +
 * Identity + ComponentIdentities outputs it consumes, then asserted via
 * Template.fromStack. Synth stages the Lambda asset (uv local bundling), so
 * the template is synthesized once and reused.
 *
 * Coverage (task 8.4(e)):
 *  - the audience entry: GALAXY_AUTH_AUDIENCE carries the PKCE client + the
 *    Identity M2M client + the ComponentIdentities notifications client id
 *    (the entry the m-2029 cycle blocked from Identity — cycle-free here);
 *  - the grants: VP IsAuthorized (the store's real ARN), DSQL
 *    DbConnect/DbConnectAdmin, the five idempotency verbs, the cognito-idp
 *    group/admin actions;
 *  - the routes: every contract route wired to the router Lambda — 25 delivered
 *    routes plus the eight add-user-groups routes (task 5.2: GET|POST
 *    /userGroup, GET|PATCH|DELETE /userGroup/{id}, POST /userGroupMember,
 *    DELETE /userGroupMember/{id}, GET /userGroupAuthority); no gateway
 *    authorizer (handler-side auth);
 *  - the IdentityAccessApiUrl output;
 *  - the group-deletion guard (task 6.3, design › Security and IAM ›
 *    Least-privilege permissions per function and Configuration): exactly one
 *    `ssm:GetParameter` statement on the exact parameter ARN (no wildcard, no
 *    `GetParameters`/`DescribeParameters`), the `GALAXY_PM_API_ENDPOINT_PARAMETER`
 *    environment variable, and no `aws-cdk-lib/aws-ssm` import.
 */

const BASE = '/tmf-api/identityAccessManagement/v1';

let cachedTemplate: Template | undefined;

function synthIdentityAccess(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-identity-access-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new IdentityAccessStack(app, 'Galaxy-dev-IdentityAccess', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
    idempotencyTableName: 'galaxy-idempotency',
    policyStoreId: 'policy-store-id-1234',
    policyStoreArn:
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    userPoolId: 'user-pool-id-1234',
    userPoolArn: 'arn:aws:cognito-idp:us-east-2:123456789012:userpool/user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
    m2mClientId: 'identity-m2m-client-id-5678',
    notificationsM2mClientId: 'notifications-m2m-id-4321',
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

describe('IdentityAccessStack — audience wiring (task 8.4, board m-2029)', () => {
  test('GALAXY_AUTH_AUDIENCE carries the PKCE + Identity M2M + notifications client ids', () => {
    const template = synthIdentityAccess();
    const fns = template.findResources('AWS::Lambda::Function');
    let found = false;
    for (const fn of Object.values(fns)) {
      const handler = (fn.Properties as { Handler?: string }).Handler ?? '';
      if (!handler.startsWith('identity_access.router')) continue;
      found = true;
      const vars =
        (fn.Properties as { Environment?: { Variables?: Record<string, string> } }).Environment
          ?.Variables ?? {};
      // The three accepted caller kinds — the notifications entry is the one
      // the m-2029 cycle blocked from Galaxy-dev-Identity (this stack deploys
      // after ComponentIdentities, so the reference is cycle-free).
      expect(vars.GALAXY_AUTH_AUDIENCE).toBe(
        'web-client-id-1234,identity-m2m-client-id-5678,notifications-m2m-id-4321',
      );
      expect(vars.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
      expect(vars.GALAXY_DSQL_REGION).toBe('us-east-2');
      expect(vars.GALAXY_DSQL_USER).toBe('admin');
      expect(vars.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
      expect(vars.GALAXY_AUTH_ISSUER).toContain('user-pool-id-1234');
      expect(vars.GALAXY_AUTH_JWKS_URL).toContain('user-pool-id-1234');
      expect(vars.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
      // test-3: Powertools requires a metrics namespace.
      expect(vars.POWERTOOLS_METRICS_NAMESPACE).toBe('Galaxy');
      // TM-20: the test-only toggle is never set.
      expect(vars).not.toHaveProperty('GALAXY_POLICY_FORCE_FAIL');
    }
    expect(found).toBe(true);
  });
});

describe('IdentityAccessStack — grants (moved verbatim from Identity)', () => {
  test('the execution role carries the four delivered grant statements', () => {
    const template = synthIdentityAccess();
    const policies = template.findResources('AWS::IAM::Policy');
    const entry = Object.entries(policies).find(([pid]) =>
      pid.includes('IdentityAccessFunctionExecutionRole'),
    );
    expect(entry).toBeDefined();
    const doc = JSON.stringify(
      (entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {},
    );
    // VP: the policy store's ACTUAL ARN (never a hand-built string).
    expect(doc).toContain('verifiedpermissions:IsAuthorized');
    expect(doc).toContain('arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234');
    // DSQL: DbConnect + DbConnectAdmin (ICA-12 admin pattern).
    expect(doc).toContain('dsql:DbConnect');
    expect(doc).toContain('dsql:DbConnectAdmin');
    // Powertools idempotency: ALL FIVE verbs (the m-0015 lesson).
    for (const verb of [
      'dynamodb:GetItem',
      'dynamodb:PutItem',
      'dynamodb:UpdateItem',
      'dynamodb:ConditionCheckItem',
      'dynamodb:DeleteItem',
    ]) {
      expect(doc).toContain(verb);
    }
    // Cognito group/admin actions (the delivered ICA-11/SR-04 set).
    expect(doc).toContain('cognito-idp:AdminDisableUser');
    expect(doc).toContain('cognito-idp:ListUsers');
    expect(doc).toContain('cognito-idp:DeleteGroup');
    // ICA-11: AdminCreateUser/AdminGetUser stay dropped.
    expect(doc).not.toContain('cognito-idp:AdminCreateUser');
    expect(doc).not.toContain('cognito-idp:AdminGetUser');
  });
});

describe('IdentityAccessStack — HTTP API routes (moved from Identity 5.5)', () => {
  test('every contract route is wired to the identity-access Lambda', () => {
    const template = synthIdentityAccess();
    const routes = template.findResources('AWS::ApiGatewayV2::Route');
    const routeKeys = new Set(
      Object.values(routes).map((r) => (r.Properties as { RouteKey: string }).RouteKey),
    );
    const expected = [
      `GET ${BASE}/role`,
      `POST ${BASE}/role`,
      `GET ${BASE}/role/{id}`,
      `PATCH ${BASE}/role/{id}`,
      `GET ${BASE}/userRole`,
      `POST ${BASE}/userRole`,
      `GET ${BASE}/userRole/{id}`,
      `DELETE ${BASE}/userRole/{id}`,
      `GET ${BASE}/user`,
      `GET ${BASE}/user/{id}`,
      `POST ${BASE}/user/{id}/deactivate`,
      `GET ${BASE}/userGroup`,
      `POST ${BASE}/userGroup`,
      `GET ${BASE}/userGroup/{id}`,
      `PATCH ${BASE}/userGroup/{id}`,
      `DELETE ${BASE}/userGroup/{id}`,
      `POST ${BASE}/userGroupMember`,
      `DELETE ${BASE}/userGroupMember/{id}`,
      `GET ${BASE}/userGroupAuthority`,
      `GET ${BASE}/customerAssignment`,
      `POST ${BASE}/customerAssignment`,
      `GET ${BASE}/customerAssignment/{id}`,
      `DELETE ${BASE}/customerAssignment/{id}`,
      `GET ${BASE}/programAssignment`,
      `POST ${BASE}/programAssignment`,
      `GET ${BASE}/programAssignment/{id}`,
      `DELETE ${BASE}/programAssignment/{id}`,
      `GET ${BASE}/auditEntry`,
      `GET ${BASE}/auditEntry/{id}`,
      `GET ${BASE}/demoCustomer`,
      `GET ${BASE}/demoCustomer/{id}`,
      `GET ${BASE}/demoCustomerRecord`,
      `GET ${BASE}/demoCustomerRecord/{id}`,
    ];
    for (const key of expected) {
      expect(routeKeys.has(key)).toBe(true);
    }
    expect(routeKeys.size).toBe(expected.length);
  });

  test('the identity-access API has no gateway authorizer (handler-side auth)', () => {
    const template = synthIdentityAccess();
    // No JWT authorizer is configured on the API (the seam is deliberately unset).
    const authorizers = template.findResources('AWS::ApiGatewayV2::Authorizer');
    expect(Object.keys(authorizers)).toHaveLength(0);
  });

  test('the API name is the new galaxy-dev-identity-access (endpoint change, board m-2042)', () => {
    synthIdentityAccess().hasResourceProperties('AWS::ApiGatewayV2::Api', {
      Name: 'galaxy-dev-identity-access',
    });
  });
});

describe('IdentityAccessStack — outputs', () => {
  test('the IdentityAccessApiUrl output is present', () => {
    const outputs = (synthIdentityAccess().toJSON().Outputs ?? {}) as Record<string, { Value?: unknown }>;
    expect(Object.keys(outputs)).toContain('IdentityAccessApiUrl');
  });
});

describe('IdentityAccessStack — no Cedar policy added (task 5.3, design › Security and IAM)', () => {
  test('the stack creates ZERO Verified Permissions policies and no policy store (the new permits live in identity-stack.ts)', () => {
    const template = synthIdentityAccess();
    expect(template.findResources('AWS::VerifiedPermissions::Policy')).toEqual({});
    expect(template.findResources('AWS::VerifiedPermissions::PolicyStore')).toEqual({});
  });

  test('no order-read Cedar identifier or policy text appears anywhere in the template', () => {
    const json = JSON.stringify(synthIdentityAccess().toJSON());
    for (const needle of [
      'readProductOrderData',
      'readServiceOrderData',
      'orderReadUnrestricted',
      'orderReadScopedCollections',
      'orderReadScopedProductOrderRecord',
      'orderReadScopedServiceOrderRecord',
      'orderReadClient',
      'targetCustomers',
    ]) {
      expect(json).not.toContain(needle);
    }
  });

  test('the execution role policy carries the four delivered grant statements plus the one deletion-guard statement', () => {
    const template = synthIdentityAccess();
    const policies = template.findResources('AWS::IAM::Policy');
    const entry = Object.entries(policies).find(([pid]) =>
      pid.includes('IdentityAccessFunctionExecutionRole'),
    );
    expect(entry).toBeDefined();
    const doc =
      ((entry![1].Properties as { PolicyDocument?: { Statement?: unknown } }).PolicyDocument ??
        {}) as { Statement?: unknown };
    const statements = Array.isArray(doc.Statement) ? doc.Statement : [doc.Statement];
    expect(statements).toHaveLength(5);
  });

  test('the function environment key set is the delivered set plus GALAXY_PM_API_ENDPOINT_PARAMETER (deletion guard)', () => {
    const template = synthIdentityAccess();
    const fns = template.findResources('AWS::Lambda::Function');
    const fn = Object.values(fns).find((f) =>
      ((f.Properties as { Handler?: string }).Handler ?? '').startsWith('identity_access.router'),
    );
    expect(fn).toBeDefined();
    const vars =
      ((fn!.Properties as { Environment?: { Variables?: Record<string, unknown> } }).Environment
        ?.Variables ?? {}) as Record<string, unknown>;
    expect(Object.keys(vars).sort()).toEqual(
      [
        'GALAXY_AUTH_AUDIENCE',
        'GALAXY_AUTH_ISSUER',
        'GALAXY_AUTH_JWKS_URL',
        'GALAXY_DSQL_HOST',
        'GALAXY_DSQL_REGION',
        'GALAXY_DSQL_USER',
        'GALAXY_PM_API_ENDPOINT_PARAMETER',
        'GALAXY_VP_POLICY_STORE_ID',
        'IDEMPOTENCY_TABLE_NAME',
        'POWERTOOLS_METRICS_NAMESPACE',
      ].sort(),
    );
  });

  test('the stack resource inventory is pinned (unchanged: HTTP API routes + Lambda + role only)', () => {
    const template = synthIdentityAccess().toJSON();
    const resources = (template.Resources ?? {}) as Record<string, { Type: string }>;
    const counts: Record<string, number> = {};
    for (const resource of Object.values(resources)) {
      // CDK adds its metadata resource to every stack; not a Galaxy resource.
      if (resource.Type === 'AWS::CDK::Metadata') continue;
      counts[resource.Type] = (counts[resource.Type] ?? 0) + 1;
    }
    expect(counts).toEqual({
      'AWS::ApiGatewayV2::Api': 1,
      'AWS::ApiGatewayV2::Integration': 1,
      'AWS::Lambda::Permission': 33,
      'AWS::ApiGatewayV2::Route': 33,
      'AWS::Logs::LogGroup': 2,
      'AWS::ApiGatewayV2::Stage': 1,
      'AWS::IAM::Role': 1,
      'AWS::IAM::Policy': 1,
      'AWS::Lambda::Function': 1,
    });
  });
});

describe('IdentityAccessStack — group-deletion guard grant and configuration (task 6.3)', () => {
  // The SSM parameter NAME and the exact ARN the identity-access Lambda reads
  // with ssm:GetParameter (design › Security and IAM › Least-privilege
  // permissions per function and Configuration; task 6.3). Region/account
  // come from the stack's own env.
  const PARAMETER_NAME = '/galaxy/dev/project-management/api-endpoint';
  const PARAMETER_ARN =
    'arn:aws:ssm:us-east-2:123456789012:parameter/galaxy/dev/project-management/api-endpoint';

  function executionRoleStatements(): Array<Record<string, unknown>> {
    const policies = synthIdentityAccess().findResources('AWS::IAM::Policy');
    const entry = Object.entries(policies).find(([pid]) =>
      pid.includes('IdentityAccessFunctionExecutionRole'),
    );
    expect(entry).toBeDefined();
    const doc =
      ((entry![1].Properties as { PolicyDocument?: { Statement?: unknown } }).PolicyDocument ??
        {}) as { Statement?: unknown };
    return (Array.isArray(doc.Statement) ? doc.Statement : [doc.Statement]) as Array<
      Record<string, unknown>
    >;
  }

  function asStrings(value: unknown): string[] {
    return Array.isArray(value) ? value.map(String) : [String(value)];
  }

  test('exactly one ssm:GetParameter statement, scoped to the exact parameter ARN (no wildcard)', () => {
    const statements = executionRoleStatements();
    const ssmStatements = statements.filter((s) =>
      asStrings(s.Action).some((action) => action.startsWith('ssm:')),
    );
    expect(ssmStatements).toHaveLength(1);
    expect(asStrings(ssmStatements[0].Action)).toEqual(['ssm:GetParameter']);
    expect(asStrings(ssmStatements[0].Resource)).toEqual([PARAMETER_ARN]);
  });

  test('no other SSM action and no wildcard resource appears in the execution-role policy', () => {
    const statements = executionRoleStatements();
    const json = JSON.stringify(statements);
    for (const forbidden of [
      'ssm:GetParameters',
      'ssm:GetParametersByPath',
      'ssm:DescribeParameters',
      'ssm:PutParameter',
      'ssm:DeleteParameter',
      'ssm:*',
    ]) {
      expect(json).not.toContain(forbidden);
    }
    for (const statement of statements) {
      for (const resource of asStrings(statement.Resource)) {
        expect(resource).not.toContain('*');
      }
    }
  });

  test('GALAXY_PM_API_ENDPOINT_PARAMETER names the project-management api-endpoint parameter', () => {
    const fns = synthIdentityAccess().findResources('AWS::Lambda::Function');
    const fn = Object.values(fns).find((f) =>
      ((f.Properties as { Handler?: string }).Handler ?? '').startsWith('identity_access.router'),
    );
    expect(fn).toBeDefined();
    const vars =
      ((fn!.Properties as { Environment?: { Variables?: Record<string, unknown> } }).Environment
        ?.Variables ?? {}) as Record<string, unknown>;
    expect(vars.GALAXY_PM_API_ENDPOINT_PARAMETER).toBe(PARAMETER_NAME);
  });

  test('the grant is a plain IAM statement: the stack source imports no aws-ssm construct', () => {
    const source = fs.readFileSync(
      path.join(__dirname, '..', 'lib', 'identity-access-stack.ts'),
      'utf8',
    );
    expect(source).not.toContain('aws-cdk-lib/aws-ssm');
    expect(source).not.toContain('new ssm.StringParameter(');
  });
});