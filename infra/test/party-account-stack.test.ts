import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { PartyAccountStack } from '../lib/party-account-stack';

/**
 * Party-account stack tests (add-party-account task 8.3; design › §9).
 * The stack is instantiated with the Foundation + Identity + ComponentIdentities
 * + EventHub + PartySimulator outputs it consumes, then asserted via
 * Template.fromStack. Synth stages the Lambda assets (uv local bundling),
 * so the template is synthesized once in `beforeAll` and reused.
 *
 * Coverage (task 8.3's verify clause):
 *  - the per-function env split: the consumer RETAINS IDEMPOTENCY_TABLE_NAME
 *    (TM-PA-03) and drops ONLY the JWT/Cedar vars; the sync env mirrors it;
 *  - the nine Cedar policies — the seven delivered ones (readPartyData collection +
 *    per-item, recordPartyInteraction, triggerReferenceSync, the
 *    named-Client partyResolveReferenceClient pin — TM-PA-01, the lld-2
 *    named-Client projectManagementResolveReferenceClient pin (D12) plus the D9
 *    publish binding) and the two additive programManager readPartyData permits
 *    of add-user-groups task 5.5 (m-5097);
 *  - the scoped queue posture (T-12): NO sqs:SendMessage grant anywhere,
 *    SSL-only deny on the commands queue, consume grants on queue + DLQ;
 *  - the least-privilege IAM grant lists per function (design › §9): API
 *    (five idempotency verbs, IsAuthorized, scoped GetSecretValue, DSQL, no
 *    SQS), consumer (SQS consume, five idempotency verbs — TM-PA-03, scoped
 *    GetSecretValue, DSQL, no VP), sync (DSQL + scoped GetSecretValue, no
 *    VP/DynamoDB), migration (DSQL only);
 *  - the queue + DLQ (maxReceiveCount 5), the ESM (batch 10,
 *    ReportBatchItemFailures), the sweep schedule, the migration custom
 *    resource and the outputs;
 *  - add-user-groups task 5.4: the four execution roles' DSQL grants stay on the
 *    shared Foundation cluster hosting `identity_user_group*`, the execution-role
 *    statement/action set, the four function environment key sets and the API
 *    audience are unchanged, the component keeps no Cedar policy for group
 *    coverage, and the stack resource inventory stays as delivered.
 */

// Synth once and reuse: the stack bundles four Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';
const PARTY_SIMULATOR_API_URL = 'https://party-simulator-api.example.com';

// add-user-groups task 5.4: the shared Foundation DSQL cluster consumed by the
// party-account stack (the cluster hosting the identity_user_group* tables) and
// the delivered policy store the stack's Cedar policies attach to.
const SHARED_DSQL_CLUSTER_ARN = 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123';
const SHARED_DSQL_ENDPOINT = 'cluster-endpoint.example';
const POLICY_STORE_ID = 'policy-store-id-1234';

function synthPartyAccount(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-party-account-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new PartyAccountStack(app, 'Galaxy-dev-PartyAccount', {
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
    hubPublishUrl: HUB_PUBLISH_URL,
    // ADR-0004/D9: the dedicated M2M client id is CONSUMED from
    // ComponentIdentities (a deploy-time token in production; a literal here
    // for the template test).
    m2mClientId: 'party-account-m2m-id-1234',
    // TM-PA-01: the named-Client pin for readPartyData.
    productOrderingM2mClientId: 'product-ordering-m2m-id-5678',
    // lld-2 (add-project-management-core D12): the SECOND named-Client pin
    // for readPartyData (the event-fed consumer resolves the order's
    // customer with its own M2M token).
    projectManagementM2mClientId: 'project-management-m2m-id-9012',
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    // D10: the source-of-truth base URL (the PartySimulator API endpoint).
    partySimulatorApiUrl: PARTY_SIMULATOR_API_URL,
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The four Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthPartyAccount();
}, 300_000);

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthPartyAccount().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = synthPartyAccount().findResources('AWS::Lambda::Function');
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** The inline policy document (as a JSON string) of the execution role whose
 * logical ID contains the given fragment. */
function rolePoliciesJson(logicalIdFragment: string): string {
  const policies = synthPartyAccount().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

/** All Cedar policy statements in the stack (as template JSON strings). */
function cedarPolicies(): Array<{ name: string; statementJson: string }> {
  const policies = synthPartyAccount().findResources('AWS::VerifiedPermissions::Policy');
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
  const policies = synthPartyAccount().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

/** The statement list of the IAM policy on the role whose logical ID contains the fragment. */
function rolePolicyStatements(
  logicalIdFragment: string,
): Array<{ Action?: unknown; Effect?: string; Resource?: unknown }> {
  const policies = synthPartyAccount().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  const doc =
    (entry![1].Properties as { PolicyDocument?: { Statement?: unknown } }).PolicyDocument ?? {};
  const raw = doc.Statement;
  return (Array.isArray(raw) ? raw : [raw]) as Array<{
    Action?: unknown;
    Effect?: string;
    Resource?: unknown;
  }>;
}

/** Every Lambda function's environment variables in the synthesized template. */
function allLambdaEnvs(): Array<Record<string, unknown>> {
  const functions = synthPartyAccount().findResources('AWS::Lambda::Function');
  return Object.values(functions).map(
    (f) =>
      (f.Properties as { Environment?: { Variables?: Record<string, unknown> } }).Environment
        ?.Variables ?? {},
  );
}

describe('PartyAccountStack — HTTP API (8.3, D1/T-10)', () => {
  test('API is named galaxy-dev-party-account with the default stage throttle', () => {
    synthPartyAccount().hasResourceProperties('AWS::ApiGatewayV2::Api', {
      Name: 'galaxy-dev-party-account',
    });
    synthPartyAccount().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: { ThrottlingRateLimit: 100, ThrottlingBurstLimit: 50 },
    });
  });

  test('the authorizer seam is unset (no JWT authorizer on the API)', () => {
    expect(synthPartyAccount().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single root proxy route covers ANY /{proxy+}', () => {
    const routes = synthPartyAccount().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthPartyAccount().findResources('AWS::Lambda::Url')).toEqual({});
  });
});

describe('PartyAccountStack — Cedar policies (8.3, design §6, TM-PA-01)', () => {
  test('partyReadCollection grants the PM the collection decision', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/partyReadCollection');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('readPartyData');
    // DEPLOY FIX: the type constraint lives in the `when` clause as a BARE
    // type name — VP matches the request's entityType string literally, and
    // py-common's authorize() sends bare entityTypes (see the stack comment).
    expect(policy!.statementJson).toContain('resource is PartyCollection');
    expect(policy!.statementJson).toContain('roles.contains(\\"customerProjectManager\\")');
  });

  test('partyReadAssignedRecord grants the PM per-item reads only for assigned customers', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/partyReadAssignedRecord');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('resource is PartyRecord');
    expect(policy!.statementJson).toContain('context.assignedCustomers.contains(context.targetCustomer)');
  });

  test('partyRecordInteraction grants order-operations; partyTriggerReferenceSync grants admin', () => {
    const record = cedarPolicies().find((p) => p.name === 'name/partyRecordInteraction');
    expect(record).toBeDefined();
    expect(record!.statementJson).toContain('recordPartyInteraction');
    expect(record!.statementJson).toContain('roles.contains(\\"orderOperations\\")');

    const trigger = cedarPolicies().find((p) => p.name === 'name/partyTriggerReferenceSync');
    expect(trigger).toBeDefined();
    expect(trigger!.statementJson).toContain('triggerReferenceSync');
    expect(trigger!.statementJson).toContain('roles.contains(\\"admin\\")');
  });

  test('partyResolveReferenceClient is the NAMED-Client permit (TM-PA-01 — never a blanket grant)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/partyResolveReferenceClient');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('readPartyData');
    // The consumed ComponentIdentities product-ordering client id (a
    // deploy-time token; a literal in this template test).
    expect(policy!.statementJson).toContain('product-ordering-m2m-id-5678');
    // Cross-kind confusion is default-denied: exactly one client principal —
    // never a blanket `principal is Client` grant.
    expect(policy!.statementJson).not.toContain('principal is Client');
    expect(policy!.statementJson).not.toContain('principal is User');
  });

  test('projectManagementResolveReferenceClient is the SECOND NAMED-Client permit (lld-2 / D12 — pinned, readPartyData only, no wildcard)', () => {
    const policy = cedarPolicies().find(
      (p) => p.name === 'name/projectManagementResolveReferenceClient',
    );
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('readPartyData');
    // The consumed ComponentIdentities project-management client id (a
    // deploy-time token; a literal in this template test).
    expect(policy!.statementJson).toContain('project-management-m2m-id-9012');
    // Least privilege + additive: exactly one client principal pinned to
    // readPartyData — never a blanket `principal is Client` grant, and the
    // statement is EXACTLY the readPartyData permit (no other action, no
    // condition broadening).
    expect(policy!.statementJson).not.toContain('principal is Client');
    expect(policy!.statementJson).not.toContain('principal is User');
    expect(policy!.statementJson).toBe(
      JSON.stringify(
        'permit(principal == Client::"project-management-m2m-id-9012", ' +
          'action == GalaxyIdentity::Action::"readPartyData", resource);',
      ),
    );
    // The product-ordering pin is untouched (additive, not a replacement).
    const poPolicy = cedarPolicies().find((p) => p.name === 'name/partyResolveReferenceClient');
    expect(poPolicy!.statementJson).toContain('product-ordering-m2m-id-5678');
  });

  test('partyAccountPublishBinding pins the publisher to sourceComponent "party-account" (D9)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/partyAccountPublishBinding');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('publishEvent');
    expect(policy!.statementJson).toContain('sourceComponent == \\"party-account\\"');
    expect(policy!.statementJson).toContain('party-account-m2m-id-1234');
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('all nine policy names carry the name/ prefix (the delivered ICA fix)', () => {
    const names = cedarPolicies().map((p) => p.name);
    expect(names).toHaveLength(9);
    for (const name of names) {
      expect(name).toMatch(/^name\//);
    }
  });
});

describe('PartyAccountStack — add-user-groups task 5.5: programManager readPartyData permits (m-5097)', () => {
  // Design › Security and IAM › party-account Cedar (m-5097): two additive
  // permits so a `programManager`-only caller can read the customer, party-role
  // and account collections and the records inside its supervised/group-covered
  // union. Same GalaxyIdentity policy store, same `readPartyData` action, same
  // delivered statement shape (resource variable + bare type name in `when`).

  test('partyReadCollectionProgramManager grants the programManager collection decision', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/partyReadCollectionProgramManager');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('readPartyData');
    expect(policy!.statementJson).toContain('principal is User');
    expect(policy!.statementJson).toContain('resource is PartyCollection');
    expect(policy!.statementJson).toContain('principal.roles.contains(\\"programManager\\")');
    // Additive only: never a blanket Client grant and no group-coverage keyword.
    expect(policy!.statementJson).not.toContain('principal is Client');
    expect(policy!.statementJson).not.toContain('context.administeredGroups');
    expect(policy!.statementJson).not.toContain('context.targetGroup');
    expect(policy!.statementJson).toBe(
      JSON.stringify(
        'permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource) ' +
          'when { principal is User && resource is PartyCollection ' +
          '&& principal.roles.contains("programManager") };',
      ),
    );
  });

  test('partyReadAssignedRecordProgramManager grants per-item reads only for covered customers', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/partyReadAssignedRecordProgramManager');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('readPartyData');
    expect(policy!.statementJson).toContain('principal is User');
    expect(policy!.statementJson).toContain('resource is PartyRecord');
    expect(policy!.statementJson).toContain('principal.roles.contains(\\"programManager\\")');
    expect(policy!.statementJson).toContain(
      'context.assignedCustomers.contains(context.targetCustomer)',
    );
    // Additive only: never a blanket Client grant and no group-coverage keyword.
    expect(policy!.statementJson).not.toContain('principal is Client');
    expect(policy!.statementJson).not.toContain('context.administeredGroups');
    expect(policy!.statementJson).not.toContain('context.targetGroup');
    expect(policy!.statementJson).toBe(
      JSON.stringify(
        'permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource) ' +
          'when { principal is User && resource is PartyRecord ' +
          '&& principal.roles.contains("programManager") ' +
          '&& context.assignedCustomers.contains(context.targetCustomer) };',
      ),
    );
  });

  test('the seven delivered policy statements stay byte-identical', () => {
    const byName = new Map(cedarPolicies().map((p) => [p.name, p.statementJson]));
    const expected: Record<string, string> = {
      'name/partyReadCollection':
        'permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource) ' +
        'when { principal is User && resource is PartyCollection ' +
        '&& principal.roles.contains("customerProjectManager") };',
      'name/partyReadAssignedRecord':
        'permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource) ' +
        'when { principal is User && resource is PartyRecord ' +
        '&& principal.roles.contains("customerProjectManager") ' +
        '&& context.assignedCustomers.contains(context.targetCustomer) };',
      'name/partyRecordInteraction':
        'permit(principal, action == GalaxyIdentity::Action::"recordPartyInteraction", resource) ' +
        'when { principal is User && principal.roles.contains("orderOperations") };',
      'name/partyTriggerReferenceSync':
        'permit(principal, action == GalaxyIdentity::Action::"triggerReferenceSync", resource) ' +
        'when { principal is User && principal.roles.contains("admin") };',
      'name/partyResolveReferenceClient':
        'permit(principal == Client::"product-ordering-m2m-id-5678", ' +
        'action == GalaxyIdentity::Action::"readPartyData", resource);',
      'name/projectManagementResolveReferenceClient':
        'permit(principal == Client::"project-management-m2m-id-9012", ' +
        'action == GalaxyIdentity::Action::"readPartyData", resource);',
      'name/partyAccountPublishBinding':
        'permit(principal == Client::"party-account-m2m-id-1234", ' +
        'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
        'when { context.sourceComponent == "party-account" };',
    };
    for (const [name, statement] of Object.entries(expected)) {
      expect(byName.get(name)).toBe(JSON.stringify(statement));
    }
  });

  test('the two new permits are the only ProgramManager permits and carry no group-administration keyword', () => {
    const policies = cedarPolicies();
    const newNames = policies
      .map((p) => p.name)
      .filter((n) => n.endsWith('ProgramManager'))
      .sort();
    expect(newNames).toEqual([
      'name/partyReadAssignedRecordProgramManager',
      'name/partyReadCollectionProgramManager',
    ]);
    const statements = policies.map((p) => p.statementJson).join('\n');
    // Neither new permit is a group-administration or group-coverage permit.
    for (const needle of [
      'manageUserGroup',
      'manageGroupMembership',
      'readUserGroup',
      'searchDirectoryUsers',
      'readUserGroupAuthority',
      'UserGroup',
      'UserDirectory',
      'administeredGroups',
      'targetGroup',
    ]) {
      expect(statements).not.toContain(needle);
    }
  });
});

describe('PartyAccountStack — per-function env (8.3, TM-PA-03)', () => {
  test('the consumer RETAINS IDEMPOTENCY_TABLE_NAME (TM-PA-03) and the M2M/token/hub/source vars', () => {
    const env = envOfHandler('party_account.consumer.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    // TM-PA-03: the shared idempotent handlers run the delivered
    // IdempotencyGateway on the queue path too.
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('party-account-m2m-id-1234');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.PARTY_SYSTEM_BASE_URL).toBe(PARTY_SIMULATOR_API_URL);
  });

  test('the consumer DROPS only the JWT/Cedar vars', () => {
    const env = envOfHandler('party_account.consumer.handler');
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    // The client SECRET is never an env var (Secrets Manager only).
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the API Lambda receives the documented configuration env vars', () => {
    const env = envOfHandler('party_account.router.handler');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // Audience: the PKCE web client id + the product-ordering M2M client id
    // (TM-PA-01 — its tokens pass audience validation before the per-item
    // readPartyData decision) + the project-management M2M client id
    // (lld-2 / D12 — the event-fed consumer resolves the order's customer
    // with its own M2M token on the same resolution surface).
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('web-client-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('product-ordering-m2m-id-5678');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('project-management-m2m-id-9012');
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.PARTY_SYSTEM_BASE_URL).toBe(PARTY_SIMULATOR_API_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('party-account-m2m-id-1234');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
  });

  test('the sync Lambda env mirrors the API env minus the JWT/Cedar vars', () => {
    const env = envOfHandler('party_account.sync_entry.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.PARTY_SYSTEM_BASE_URL).toBe(PARTY_SIMULATOR_API_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('party-account-m2m-id-1234');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    // DROPPED (the scheduled sweep is not a user request):
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the migration Lambda connects as the admin DSQL role', () => {
    expect(
      envOfHandler('galaxy_party_account_migrations.handler.lambda_handler').GALAXY_DSQL_USER,
    ).toBe('admin');
  });
});

describe('PartyAccountStack — IAM grants (8.3, design §9, m-0015 lesson)', () => {
  test('the API role grants ALL FIVE idempotency verbs on the shared table', () => {
    const policies = rolePoliciesJson('PartyAccountApiFunctionExecutionRole');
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
    const policies = rolePoliciesJson('PartyAccountApiFunctionExecutionRole');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
  });

  test('the consumer role grants ALL FIVE idempotency verbs (TM-PA-03)', () => {
    const policies = rolePoliciesJson('PartyAccountConsumerFunctionExecutionRole');
    for (const verb of [
      'dynamodb:GetItem',
      'dynamodb:PutItem',
      'dynamodb:UpdateItem',
      'dynamodb:ConditionCheckItem',
      'dynamodb:DeleteItem',
    ]) {
      expect(policies).toContain(verb);
    }
  });

  test('BOTH the API and the consumer roles grant GetSecretValue scoped to the party-account secret path', () => {
    const api = rolePoliciesJson('PartyAccountApiFunctionExecutionRole');
    const consumer = rolePoliciesJson('PartyAccountConsumerFunctionExecutionRole');
    for (const policies of [api, consumer]) {
      expect(policies).toContain('secretsmanager:GetSecretValue');
      expect(policies).toContain(
        'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/party-account/m2m-client-secret',
      );
      // No other secret path is granted.
      expect(policies).not.toContain('galaxy/dev/identity/');
      expect(policies).not.toContain('galaxy/dev/product-ordering/');
    }
  });

  test('the sync role grants the scoped secret + DSQL but NO VP and NO DynamoDB', () => {
    const policies = rolePoliciesJson('PartyAccountSyncFunctionExecutionRole');
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('dynamodb:');
  });

  test('the API role grants DSQL connect and NO SQS (design §9)', () => {
    const policies = rolePoliciesJson('PartyAccountApiFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    expect(policies).not.toContain('sqs:');
  });

  test('the consumer role grants SQS consume on queue + DLQ — no VP', () => {
    const policies = rolePoliciesJson('PartyAccountConsumerFunctionExecutionRole');
    expect(policies).toContain('sqs:ReceiveMessage');
    expect(policies).toContain('sqs:DeleteMessage');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('events:PutEvents');
  });

  test('the migration role grants DSQL connect ONLY (design §9)', () => {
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

describe('PartyAccountStack — commands queue + DLQ + ESM (8.3, T-12)', () => {
  test('the commands queue and DLQ exist with maxReceiveCount 5', () => {
    const queues = synthPartyAccount().findResources('AWS::SQS::Queue');
    const commands = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-dev-party-account-commands',
    );
    expect(commands).toBeDefined();
    const redrive = (commands!.Properties as { RedrivePolicy?: { maxReceiveCount: number } })
      .RedrivePolicy;
    expect(redrive).toBeDefined();
    expect(redrive!.maxReceiveCount).toBe(5);
    const dlq = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-dev-party-account-commands-dlq',
    );
    expect(dlq).toBeDefined();
  });

  test('the commands queue enforces SSL-only (AwsSolutions-SQS4 remediated)', () => {
    const queuePolicies = synthPartyAccount().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(queuePolicies).map((p) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    expect(docs.some((d) => d.includes('"Deny"') && d.includes('aws:SecureTransport'))).toBe(true);
  });

  test('NO sqs:SendMessage grant anywhere — scoped grants only, never wildcarded (T-12)', () => {
    // No in-stack sender exists today (the product-ordering / order-operations
    // backends add their scoped grants when they land); the queue policy is
    // the authorization boundary.
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('sqs:SendMessage');
    }
  });

  test('the ESM consumes the commands queue with batch 10 and ReportBatchItemFailures', () => {
    const esms = synthPartyAccount().findResources('AWS::Lambda::EventSourceMapping');
    const esm = Object.values(esms)[0].Properties as {
      EventSourceArn?: unknown;
      BatchSize?: number;
      FunctionResponseTypes?: string[];
    };
    expect(esm.BatchSize).toBe(10);
    expect(esm.FunctionResponseTypes).toContain('ReportBatchItemFailures');
    expect(JSON.stringify(esm.EventSourceArn)).toContain('Fn::GetAtt');
  });
});

describe('PartyAccountStack — sweep schedule + custom resources + outputs (8.3)', () => {
  test('the sweep schedule targets the sync Lambda at the deployment-configured rate', () => {
    const schedules = Object.values(
      synthPartyAccount().findResources('AWS::Scheduler::Schedule'),
    );
    expect(schedules).toHaveLength(1);
    const props = schedules[0].Properties as {
      ScheduleExpression?: string;
      Target?: Array<{ Arn?: unknown }>;
    };
    expect(props.ScheduleExpression).toBe('rate(5 minutes)');
    const syncIds = functionIdsByHandler(['party_account.sync_entry.handler']);
    expect(syncIds).toHaveLength(1);
    expect(JSON.stringify(props.Target)).toContain(syncIds[0]);
  });

  test('the migrations custom resource is created (Custom::GalaxyPartyAccountMigrations)', () => {
    synthPartyAccount().hasResourceProperties('Custom::GalaxyPartyAccountMigrations', {});
  });

  test('the stack has no seed custom resource (the orderOperations row is seeded by Identity)', () => {
    const resources = synthPartyAccount().findResources('Custom::GalaxyPartyAccountSeed');
    expect(resources).toEqual({});
  });

  test('the outputs are ApiEndpoint, CommandsQueueUrl and CommandsQueueArn', () => {
    const template = synthPartyAccount().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toHaveLength(3);
    expect(keys).toContain('ApiEndpoint');
    expect(keys).toContain('CommandsQueueUrl');
    expect(keys).toContain('CommandsQueueArn');
  });
});

describe('PartyAccountStack — add-user-groups task 5.4: shared-cluster DSQL access unchanged', () => {
  // Design › Stack wiring and Security and IAM › Least-privilege permissions per
  // function: the party-account stack file needs no IAM, env or audience change.
  // The new `identity_user_group*` tables live on the same shared Foundation
  // DSQL cluster, so the delivered dsql:DbConnect/dsql:DbConnectAdmin grants
  // already cover the shared `galaxy_common.directory` read. These assertions
  // pin that posture so a regression cannot silently add a grant, statement,
  // environment variable, Cedar policy or resource.

  const DSQL_ROLE_FRAGMENTS = [
    'PartyAccountApiFunctionExecutionRole',
    'PartyAccountConsumerFunctionExecutionRole',
    'PartyAccountSyncFunctionExecutionRole',
    'MigrationFunctionExecutionRole',
  ];

  test('all four function roles grant dsql:DbConnect/dsql:DbConnectAdmin ONLY on the shared Foundation cluster', () => {
    // Exactly the four function roles carry a DSQL grant — no other DSQL policy exists.
    const iamPolicies = synthPartyAccount().findResources('AWS::IAM::Policy');
    const dsqlDocs = Object.entries(iamPolicies).filter(([, p]) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {}).includes(
        'dsql:',
      ),
    );
    expect(dsqlDocs).toHaveLength(4);
    for (const fragment of DSQL_ROLE_FRAGMENTS) {
      const statements = rolePolicyStatements(fragment);
      const dsqlStatements = statements.filter((s) =>
        JSON.stringify(s.Action ?? '').includes('dsql:'),
      );
      expect(dsqlStatements).toHaveLength(1);
      const statement = dsqlStatements[0];
      expect(statement.Effect).toBe('Allow');
      expect(statement.Action).toEqual(['dsql:DbConnect', 'dsql:DbConnectAdmin']);
      // The shared Foundation cluster ARN — the cluster hosting parity-mirrored
      // identity migrations, including the new identity_user_group* tables.
      expect(statement.Resource).toBe(SHARED_DSQL_CLUSTER_ARN);
    }
    // No wildcard action and no other cluster target anywhere in the DSQL grants.
    for (const [, p] of dsqlDocs) {
      const json = JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument);
      expect(json).not.toContain('dsql:*');
      expect(json).not.toContain('"*"');
      const arns = json.match(/arn:aws:dsql:[^"]+/g) ?? [];
      expect(arns).toHaveLength(1);
      expect(arns[0]).toBe(SHARED_DSQL_CLUSTER_ARN);
    }
  });

  test('the four execution roles carry exactly the delivered statements and actions (no new grant)', () => {
    const expectedStatementCounts: Record<string, number> = {
      PartyAccountApiFunctionExecutionRole: 4,
      PartyAccountConsumerFunctionExecutionRole: 5,
      PartyAccountSyncFunctionExecutionRole: 2,
      MigrationFunctionExecutionRole: 1,
    };
    const actions = new Set<string>();
    for (const [fragment, expected] of Object.entries(expectedStatementCounts)) {
      const statements = rolePolicyStatements(fragment);
      expect(statements).toHaveLength(expected);
      for (const statement of statements) {
        const raw = Array.isArray(statement.Action) ? statement.Action : [statement.Action];
        for (const action of raw) actions.add(String(action));
      }
    }
    expect([...actions].sort()).toEqual(
      [
        // DSQL on the shared Foundation cluster.
        'dsql:DbConnect',
        'dsql:DbConnectAdmin',
        // Cedar decisions on the existing GalaxyIdentity policy store.
        'verifiedpermissions:IsAuthorized',
        // Powertools idempotency on the shared galaxy-idempotency table.
        'dynamodb:GetItem',
        'dynamodb:PutItem',
        'dynamodb:UpdateItem',
        'dynamodb:ConditionCheckItem',
        'dynamodb:DeleteItem',
        // The dedicated party-account M2M client secret.
        'secretsmanager:GetSecretValue',
        // SQS consume on the commands queue + DLQ (consumer ESM only).
        'sqs:ReceiveMessage',
        'sqs:ChangeMessageVisibility',
        'sqs:GetQueueUrl',
        'sqs:DeleteMessage',
        'sqs:GetQueueAttributes',
      ].sort(),
    );
  });

  test('the four Lambda environment key sets and the API audience are unchanged (no new env var)', () => {
    // Exhaustive key pinning: any added or removed env var must be a deliberate edit.
    expect(Object.keys(envOfHandler('party_account.router.handler')).sort()).toEqual(
      [
        'GALAXY_DSQL_HOST',
        'GALAXY_DSQL_REGION',
        'GALAXY_DSQL_USER',
        'GALAXY_VP_POLICY_STORE_ID',
        'GALAXY_AUTH_ISSUER',
        'GALAXY_AUTH_JWKS_URL',
        'GALAXY_AUTH_AUDIENCE',
        'IDEMPOTENCY_TABLE_NAME',
        'GALAXY_HUB_PUBLISH_URL',
        'PARTY_SYSTEM_BASE_URL',
        'GALAXY_M2M_CLIENT_ID',
        'GALAXY_AUTH_TOKEN_ENDPOINT',
        'POWERTOOLS_METRICS_NAMESPACE',
      ].sort(),
    );
    const queueEnvKeys = [
      'GALAXY_DSQL_HOST',
      'GALAXY_DSQL_REGION',
      'GALAXY_DSQL_USER',
      'IDEMPOTENCY_TABLE_NAME',
      'GALAXY_HUB_PUBLISH_URL',
      'PARTY_SYSTEM_BASE_URL',
      'GALAXY_M2M_CLIENT_ID',
      'GALAXY_AUTH_TOKEN_ENDPOINT',
      'POWERTOOLS_METRICS_NAMESPACE',
    ];
    expect(Object.keys(envOfHandler('party_account.consumer.handler')).sort()).toEqual(
      queueEnvKeys.slice().sort(),
    );
    expect(Object.keys(envOfHandler('party_account.sync_entry.handler')).sort()).toEqual(
      queueEnvKeys.slice().sort(),
    );
    expect(
      Object.keys(envOfHandler('galaxy_party_account_migrations.handler.lambda_handler')).sort(),
    ).toEqual(
      ['GALAXY_DSQL_HOST', 'GALAXY_DSQL_REGION', 'GALAXY_DSQL_USER', 'POWERTOOLS_METRICS_NAMESPACE'].sort(),
    );

    // The API audience is the exact delivered three-client list (web + product-ordering +
    // project-management M2M); the queue/sync/migration paths keep no audience.
    expect(envOfHandler('party_account.router.handler').GALAXY_AUTH_AUDIENCE).toBe(
      'web-client-id-1234,product-ordering-m2m-id-5678,project-management-m2m-id-9012',
    );
    for (const handler of [
      'party_account.consumer.handler',
      'party_account.sync_entry.handler',
      'galaxy_party_account_migrations.handler.lambda_handler',
    ]) {
      expect(envOfHandler(handler).GALAXY_AUTH_AUDIENCE).toBeUndefined();
    }

    // All four functions connect to the shared Foundation cluster (the same DSQL host).
    for (const handler of [
      'party_account.router.handler',
      'party_account.consumer.handler',
      'party_account.sync_entry.handler',
      'galaxy_party_account_migrations.handler.lambda_handler',
    ]) {
      const env = envOfHandler(handler);
      expect(env.GALAXY_DSQL_HOST).toBe(SHARED_DSQL_ENDPOINT);
      expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
      expect(env.GALAXY_DSQL_USER).toBe('admin');
      expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
    }

    // The fail-closed test toggle is set in no Lambda environment or template text.
    for (const env of allLambdaEnvs()) {
      expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
    }
    expect(JSON.stringify(synthPartyAccount().toJSON())).not.toContain('GALAXY_POLICY_FORCE_FAIL');
  });

  test('the component keeps no Cedar policy for group administration or group-coverage context keys, plus the two additive programManager permits', () => {
    const policies = cedarPolicies();
    expect(policies.map((p) => p.name).sort()).toEqual([
      'name/partyAccountPublishBinding',
      'name/partyReadAssignedRecord',
      'name/partyReadAssignedRecordProgramManager',
      'name/partyReadCollection',
      'name/partyReadCollectionProgramManager',
      'name/partyRecordInteraction',
      'name/partyResolveReferenceClient',
      'name/partyTriggerReferenceSync',
      'name/projectManagementResolveReferenceClient',
    ]);
    const statements = policies.map((p) => p.statementJson).join('\n');
    // Group administration and group coverage are decided in identity-stack.ts;
    // party-account keeps the delivered readPartyData / interaction / sync /
    // publish permits plus only the two additive programManager readPartyData
    // permits of task 5.5, and adds nothing for user groups.
    for (const needle of [
      'manageUserGroup',
      'manageGroupMembership',
      'readUserGroup',
      'searchDirectoryUsers',
      'readUserGroupAuthority',
      'UserGroup',
      'UserDirectory',
      'administeredGroups',
      'targetGroup',
    ]) {
      expect(statements).not.toContain(needle);
    }
    // Every policy still attaches to the existing GalaxyIdentity policy store.
    const vpPolicies = synthPartyAccount().findResources('AWS::VerifiedPermissions::Policy');
    for (const policy of Object.values(vpPolicies)) {
      expect((policy.Properties as { PolicyStoreId?: string }).PolicyStoreId).toBe(POLICY_STORE_ID);
    }
  });

  test('no new resource appears: the stack resource inventory is pinned to the delivered resources', () => {
    const template = synthPartyAccount().toJSON();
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
      'AWS::ApiGatewayV2::Route': 1,
      'AWS::ApiGatewayV2::Stage': 1,
      'AWS::IAM::Policy': 6,
      'AWS::IAM::Role': 6,
      'AWS::Lambda::EventSourceMapping': 1,
      'AWS::Lambda::Function': 5,
      'AWS::Lambda::Permission': 1,
      'AWS::Logs::LogGroup': 5,
      'AWS::Scheduler::Schedule': 1,
      'AWS::SQS::Queue': 2,
      'AWS::SQS::QueuePolicy': 1,
      'AWS::VerifiedPermissions::Policy': 9,
      'Custom::GalaxyPartyAccountMigrations': 1,
    });
    // Absent resource families: no new secret, table, parameter, function URL, IAM user,
    // event rule/bus or state machine.
    for (const type of [
      'AWS::SecretsManager::Secret',
      'AWS::DynamoDB::Table',
      'AWS::SSM::Parameter',
      'AWS::Lambda::Url',
      'AWS::IAM::User',
      'AWS::Events::Rule',
      'AWS::Events::EventBus',
      'AWS::StepFunctions::StateMachine',
    ]) {
      expect(synthPartyAccount().findResources(type)).toEqual({});
    }
    // The only Lambda handlers are the four Galaxy handlers plus the CDK Provider framework.
    const handlers = Object.values(synthPartyAccount().findResources('AWS::Lambda::Function'))
      .map((f) => (f.Properties as { Handler?: string }).Handler ?? '')
      .sort();
    expect(handlers).toEqual([
      'framework.onEvent',
      'galaxy_party_account_migrations.handler.lambda_handler',
      'party_account.consumer.handler',
      'party_account.router.handler',
      'party_account.sync_entry.handler',
    ]);
  });
});