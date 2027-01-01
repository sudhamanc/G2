import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { AwsSolutionsChecks } from 'cdk-nag';
import { ProjectManagementStack, ProjectManagementStackProps } from '../lib/project-management-stack';

/**
 * Project-management stack tests (add-project-management-core task 7.2;
 * design › Deployment view + §7/§8; add-project-reporting-and-appointments
 * task 7.1 — the command queue + command consumer + documents bucket). The
 * stack is instantiated with the Foundation + Identity + ComponentIdentities
 * + EventHub + ProductOrdering outputs it consumes, then asserted via
 * Template.fromStack. Synth stages the Lambda assets (uv local bundling), so
 * the template is synthesized once in `beforeAll` and reused.
 *
 * Coverage (task 7.2's verify clause + task 7.1's):
 *  - the consumer env split (design › §8): the queue path drops ONLY the
 *    JWT/Cedar/idempotency vars and RETAINS the hub/order/M2M vars, gaining
 *    EVENT_DEDUPE_TABLE_NAME;
 *  - the grant split (design › §7, T11/AR-1): the consumer role has NO
 *    `verifiedpermissions:IsAuthorized` grant (the queue policy is the
 *    authorization boundary); the API role carries the five idempotency
 *    verbs + IsAuthorized + scoped GetSecretValue + DSQL and no SQS;
 *  - the eleven Cedar policy texts — the delivered five (the two PM read
 *    permits, the scoped manage permit, the named-Client registerHub grant and
 *    the named-Client publish binding pinning `sourceComponent ==
 *    "project-management"` (T8)) plus the six additive pm-assignment permits
 *    of task 11.2 (PGM role-list extensions, ProjectRecord
 *    manageProjectAssignment, UnassignedQueue access, TM-3
 *    ProjectAssignmentRule scoped write + unscoped read, ProjectChecklistTemplate
 *    manage, internalReadOnly read-any with deny-by-absence);
 *  - the delivery queue + DLQ (maxReceiveCount 5, the hub-derived queue
 *    name, EventBridge-only SendMessage + SSL-only), the ESM (batch 10,
 *    ReportBatchItemFailures), the two custom resources and the outputs;
 *  - task 7.1 (add-project-reporting-and-appointments): the command queue +
 *    DLQ (maxReceiveCount 5) with NO sqs:SendMessage grant anywhere (R1 —
 *    trusted-internal-principals-only, the party-account T-12 pattern) +
 *    SSL-only; the command consumer role (DSQL + IsAuthorized + the five
 *    idempotency verbs + scoped secret + consume verbs, NO S3 grant) and env
 *    (COMMAND_QUEUE_URL, no JWT vars); the router role's ONLY new grant is
 *    s3:PutObject/GetObject on the documents bucket's project-reports/*
 *    prefix (the #6 grants retained) + the DOCUMENTS_BUCKET_NAME /
 *    REPORT_DOWNLOAD_TTL_SECONDS env; the documents bucket posture; the
 *    command ESM (batch 10, ReportBatchItemFailures); the four outputs.
 */

// Synth once and reuse: the stack bundles four Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const HUB_API_URL = 'https://hub-api.example.com';
const PRODUCT_ORDERING_API_URL = 'https://product-ordering-api.example.com';
const PARTY_ACCOUNT_API_URL = 'https://party-account-api.example.com';
// add-project-hierarchy-model task 7.1: the product-ordering M2M client id
// (ComponentIdentities registry — a deploy-time token in production; a literal
// stand-in here) — the releaseView read bearer + the named-Client permit pin.
const PRODUCT_ORDERING_M2M_CLIENT_ID = 'product-ordering-m2m-id-5678';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';

function projectManagementProps(): ProjectManagementStackProps {
  return {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
    idempotencyTableName: 'galaxy-idempotency',
    dedupeTableName: 'galaxy-event-dedupe',
    policyStoreId: 'policy-store-id-1234',
    policyStoreArn:
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
    hubPublishUrl: HUB_PUBLISH_URL,
    hubApiUrl: HUB_API_URL,
    productOrderingApiUrl: PRODUCT_ORDERING_API_URL,
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    // D12: the party-account API endpoint (PARTY_ACCOUNT_BASE_URL, consumer
    // only — the customer-reference resolution base URL).
    partyAccountApiUrl: PARTY_ACCOUNT_API_URL,
    // ADR-0004: the dedicated M2M client id is CONSUMED from ComponentIdentities
    // (a deploy-time token in production; a literal here for the template test).
    m2mClientId: 'project-management-m2m-id-9012',
    // add-notification-service task 8.2: the notifications M2M client id
    // (audience — the project-task read is audience + Cedar readProjectData).
    notificationsM2mClientId: 'notifications-m2m-id-4321',
    // add-project-hierarchy-model task 7.1: the product-ordering M2M client id
    // — the releaseView read bearer (audience) + the named-Client permit pin.
    productOrderingM2mClientId: PRODUCT_ORDERING_M2M_CLIENT_ID,
  };
}

function synthProjectManagement(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-project-management-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new ProjectManagementStack(
    app,
    'Galaxy-dev-ProjectManagement',
    projectManagementProps(),
  );
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The four Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthProjectManagement();
}, 300_000);

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthProjectManagement().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = synthProjectManagement().findResources('AWS::Lambda::Function');
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** The inline policy document (as a JSON string) of the execution role whose
 * logical ID contains the given fragment. CDK renders a role's inline
 * policies as an `AWS::IAM::Policy` resource named `<Role>DefaultPolicy<hash>`
 * (the delivered pattern the service-ordering / party-account tests assert too). */
function rolePoliciesJson(logicalIdFragment: string): string {
  const policies = synthProjectManagement().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

/** All Cedar policy statements in the stack (as template JSON strings). */
function cedarPolicies(): Array<{ name: string; statementJson: string }> {
  const policies = synthProjectManagement().findResources('AWS::VerifiedPermissions::Policy');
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
  const policies = synthProjectManagement().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

/** The logical ID of the single SQS queue with the given QueueName. */
function queueIdByName(name: string): string {
  const queues = synthProjectManagement().findResources('AWS::SQS::Queue');
  const entry = Object.entries(queues).find(
    ([, q]) => (q.Properties as { QueueName?: string }).QueueName === name,
  );
  expect(entry).toBeDefined();
  return entry![0];
}

/** The resource-policy documents (as strings) attached to the queue with the
 * given QueueName (the `Queues` property references the queue's logical ID). */
function queuePolicyDocsForQueue(queueName: string): string[] {
  const queueId = queueIdByName(queueName);
  const policies = synthProjectManagement().findResources('AWS::SQS::QueuePolicy');
  return Object.values(policies)
    .filter((p) => {
      const queues = (p.Properties as { Queues?: unknown[] }).Queues ?? [];
      return queues.some((q) => JSON.stringify(q).includes(queueId));
    })
    .map((p) => JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument));
}

/** The Properties of the single ESM whose EventSourceArn targets the queue
 * with the given QueueName. */
function esmForQueue(queueName: string): { BatchSize?: number; FunctionResponseTypes?: string[] } {
  const queueId = queueIdByName(queueName);
  const esms = synthProjectManagement().findResources('AWS::Lambda::EventSourceMapping');
  const entry = Object.values(esms).find((e) =>
    JSON.stringify((e.Properties as { EventSourceArn?: unknown }).EventSourceArn).includes(queueId),
  );
  expect(entry).toBeDefined();
  return (entry!.Properties as { BatchSize?: number; FunctionResponseTypes?: string[] });
}

describe('ProjectManagementStack — HTTP API (7.2, design §4)', () => {
  test('the authorizer seam is unset (no JWT authorizer on the API)', () => {
    expect(synthProjectManagement().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single proxy route covers ANY /tmf-api/projectManagement/v5/{proxy+}', () => {
    const routes = synthProjectManagement().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /tmf-api/projectManagement/v5/{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthProjectManagement().findResources('AWS::Lambda::Url')).toEqual({});
  });
});

describe('ProjectManagementStack — cdk-nag AwsSolutionsChecks (design › Nag)', () => {
  test('the stack synth is AwsSolutionsChecks-clean (zero findings; no unacknowledged suppression)', () => {
    // The full app entry registers AwsSolutionsChecks as a validation plugin
    // (bin/galaxy.ts); this asserts the same gate on this stack alone.
    const app = new cdk.App({
      outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-project-management-nag-')),
    });
    cdk.Tags.of(app).add('project', 'galaxy');
    cdk.Tags.of(app).add('env', 'dev');
    cdk.Validations.of(app).addPlugins(new AwsSolutionsChecks(app));
    new ProjectManagementStack(app, 'Galaxy-dev-ProjectManagementNag', projectManagementProps());
    expect(() => app.synth()).not.toThrow();
  }, 300_000);
});

describe('ProjectManagementStack — Cedar policies (7.1/7.2, design §5, T8)', () => {
  test('projectManagementReadCollection permits PM reads of the collection (row-filter pattern)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/projectManagementReadCollection');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('readProjectData');
    expect(policy!.statementJson).toContain('ProjectCollection');
    expect(policy!.statementJson).toContain('customerProjectManager');
    // The collection permit makes ONE decision; the handler row-filters.
    expect(policy!.statementJson).not.toContain('targetCustomer');
  });

  test('projectManagementReadAssignedRecord permits PM per-item reads scoped to assigned customers', () => {
    const policy = cedarPolicies().find(
      (p) => p.name === 'name/projectManagementReadAssignedRecord',
    );
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('readProjectData');
    expect(policy!.statementJson).toContain('ProjectRecord');
    expect(policy!.statementJson).toContain(
      'context.assignedCustomers.contains(context.targetCustomer)',
    );
  });

  test('projectManagementManageRecord permits PM + order-operations writes scoped to assigned customers', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/projectManagementManageRecord');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('manageProjectData');
    expect(policy!.statementJson).toContain('ProjectRecord');
    expect(policy!.statementJson).toContain('customerProjectManager');
    expect(policy!.statementJson).toContain('orderOperations');
    expect(policy!.statementJson).toContain(
      'context.assignedCustomers.contains(context.targetCustomer)',
    );
  });

  test('projectManagementRegisterHub grants the M2M client registerHub (deploy-time registration)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/projectManagementRegisterHub');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('registerHub');
    expect(policy!.statementJson).toContain('project-management-m2m-id-9012');
  });

  test('projectManagementPublishBinding pins the publisher to sourceComponent "project-management" (T8)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/projectManagementPublishBinding');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('publishEvent');
    expect(policy!.statementJson).toContain('sourceComponent == \\"project-management\\"');
    // ADR-0004: the client id is the CONSUMED ComponentIdentities client id
    // (the m2mClientId prop), interpolated into the statement — resolved by
    // CloudFormation at deploy.
    expect(policy!.statementJson).toContain('project-management-m2m-id-9012');
    // T8: a named-Client permit — never a blanket `principal is Client`.
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('projectManagementManageRolloutGroup permits an assigned PM to manage rollout groups (customer-scoped)', () => {
    // add-project-hierarchy-model task 7.1 (design › Security and IAM;
    // threat-model I1/E1/E2): the manageRolloutGroup command permit — an
    // assigned customerProjectManager scoped to the project's customer; admin
    // rides the delivered adminFullAccess blanket. No other role and no Client
    // is granted it (fail closed — implicit deny → 403; a VP outage → 503).
    const policy = cedarPolicies().find(
      (p) => p.name === 'name/projectManagementManageRolloutGroup',
    );
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('GalaxyIdentity::Action::\\"manageRolloutGroup\\"');
    expect(policy!.statementJson).toContain('principal is User');
    expect(policy!.statementJson).toContain('principal.roles.contains(\\"customerProjectManager\\")');
    expect(policy!.statementJson).toContain(
      'context.assignedCustomers.contains(context.targetCustomer)',
    );
    // Deliberately NOT orderOperations (the task grants assigned PM + admin
    // blanket only) and never a Client principal.
    expect(policy!.statementJson).not.toContain('orderOperations');
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('projectManagementManageRelease permits an assigned PM to manage releases (customer-scoped)', () => {
    // add-project-hierarchy-model task 7.1 (design › Security and IAM;
    // threat-model I1/E2): the manageRelease command permit — the same
    // customer-scoped customerProjectManager shape as manageRolloutGroup.
    const policy = cedarPolicies().find(
      (p) => p.name === 'name/projectManagementManageRelease',
    );
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('GalaxyIdentity::Action::\\"manageRelease\\"');
    expect(policy!.statementJson).toContain('principal is User');
    expect(policy!.statementJson).toContain('principal.roles.contains(\\"customerProjectManager\\")');
    expect(policy!.statementJson).toContain(
      'context.assignedCustomers.contains(context.targetCustomer)',
    );
    expect(policy!.statementJson).not.toContain('orderOperations');
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('projectManagementReadProjectReleaseView is M2M-only, pinned to the product-ordering client and sourceComponent (I3)', () => {
    // add-project-hierarchy-model task 7.1 (design › Security and IAM;
    // threat-model S2/I3): the internal releaseView read — M2M-only (never a
    // PM user read), bound to sourceComponent == "product-ordering" and pinned
    // to the product-ordering M2M client id (the delivered named-Client T8
    // pattern — never a blanket `principal is Client`).
    const policy = cedarPolicies().find(
      (p) => p.name === 'name/projectManagementReadProjectReleaseView',
    );
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('GalaxyIdentity::Action::\\"readProjectReleaseView\\"');
    expect(policy!.statementJson).toContain(
      `Client::\\"${PRODUCT_ORDERING_M2M_CLIENT_ID}\\"`,
    );
    expect(policy!.statementJson).toContain('context.sourceComponent == \\"product-ordering\\"');
    // M2M-only: no user principal, no PM role, no blanket Client grant.
    expect(policy!.statementJson).not.toContain('principal is User');
    expect(policy!.statementJson).not.toContain('customerProjectManager');
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('the hierarchy permits fail closed: only the three named actions are granted, each to exactly one principal set', () => {
    // Scan EVERY policy statement in the stack: the two command actions are
    // granted only by the customer-scoped PM permits (User principals), and
    // readProjectReleaseView only by the M2M permit (Client, product-ordering).
    const statements = cedarPolicies();
    for (const action of ['manageRolloutGroup', 'manageRelease']) {
      const mentioning = statements.filter((p) =>
        p.statementJson.includes(`\\"${action}\\"`),
      );
      expect(mentioning).toHaveLength(1);
      expect(mentioning[0].name).toBe(
        `name/projectManagementManage${action === 'manageRolloutGroup' ? 'RolloutGroup' : 'Release'}`,
      );
      expect(mentioning[0].statementJson).toContain('principal is User');
      expect(mentioning[0].statementJson).not.toContain('principal is Client');
    }
    const readMentioning = statements.filter((p) =>
      p.statementJson.includes('readProjectReleaseView'),
    );
    expect(readMentioning).toHaveLength(1);
    expect(readMentioning[0].name).toBe('name/projectManagementReadProjectReleaseView');
    expect(readMentioning[0].statementJson).not.toContain('principal is User');
  });

  test('the API audience includes the product-ordering M2M client id (the releaseView read bearer)', () => {
    // add-project-hierarchy-model task 7.1: the product-ordering component's
    // releaseView read token carries its own client id; without it in the API's
    // GALAXY_AUTH_AUDIENCE the read would 401 InvalidAudience before Cedar.
    const env = envOfHandler('project_management.router.handler');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain(PRODUCT_ORDERING_M2M_CLIENT_ID);
  });

  test('all twenty policy names carry the name/ prefix and the exact names (the delivered ICA fix)', () => {
    // The delivered five, the three hierarchy policies
    // (add-project-hierarchy-model task 7.1), the six pm-assignment policies
    // (add-pm-assignment-and-checklists task 11.2), the role-free
    // own-follow-ups permit (task 11.8) and the five assign-projects-through-
    // user-groups policies (task 6.2).
    const names = cedarPolicies().map((p) => p.name).sort();
    expect(names).toHaveLength(20);
    expect(names).toEqual([
      'name/projectManagementAssignmentRuleRead',
      'name/projectManagementAssignmentRuleScope',
      'name/projectManagementChecklistTemplateManage',
      'name/projectManagementGroupQueueAssign',
      'name/projectManagementGroupQueueClaim',
      'name/projectManagementGroupQueueReadCollection',
      'name/projectManagementGroupQueueReadGroup',
      'name/projectManagementInternalReadOnlyRead',
      'name/projectManagementManageAssignmentRecord',
      'name/projectManagementManageRecord',
      'name/projectManagementManageRelease',
      'name/projectManagementManageRolloutGroup',
      'name/projectManagementOwnFollowUpsRead',
      'name/projectManagementPublishBinding',
      'name/projectManagementReadAssignedRecord',
      'name/projectManagementReadAssignmentTarget',
      'name/projectManagementReadCollection',
      'name/projectManagementReadProjectReleaseView',
      'name/projectManagementRegisterHub',
      'name/projectManagementUnassignedQueueAccess',
    ]);
    for (const name of names) {
      expect(name).toMatch(/^name\//);
    }
  });
});

describe('ProjectManagementStack — group-queue and assignment-target Cedar policies (6.2, design › Security and IAM › Cedar)', () => {
  // The five additive policies of assign-projects-through-user-groups task
  // 6.2 (design › Security and IAM › Cedar reference schema and policies).
  const NEW_POLICY_STATEMENTS: Record<string, string> = {
    ProjectManagementGroupQueueAssign:
      'permit(principal is User, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
      'when { resource is GroupQueue ' +
      '&& context has targetGroup ' +
      '&& context has administeredGroups ' +
      '&& context has targetUserGroups ' +
      '&& context.administeredGroups.contains(context.targetGroup) ' +
      '&& context.targetUserGroups.contains(context.targetGroup) };',
    ProjectManagementGroupQueueClaim:
      'permit(principal is User, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
      'when { resource is GroupQueue ' +
      '&& context has targetGroup ' +
      '&& context has memberGroups ' +
      '&& !(context has targetUserGroups) ' +
      '&& context.memberGroups.contains(context.targetGroup) };',
    ProjectManagementGroupQueueReadGroup:
      'permit(principal is User, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
      'when { resource is GroupQueue ' +
      '&& context has targetGroup ' +
      '&& ((context has administeredGroups && context.administeredGroups.contains(context.targetGroup)) ' +
      '|| (context has memberGroups && context.memberGroups.contains(context.targetGroup))) };',
    ProjectManagementGroupQueueReadCollection:
      'permit(principal is User, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
      'when { resource is GroupQueue ' +
      '&& !(context has targetGroup) ' +
      '&& ((context has administeredGroups && !context.administeredGroups.isEmpty()) ' +
      '|| (context has memberGroups && !context.memberGroups.isEmpty())) };',
    ProjectManagementReadAssignmentTarget:
      'permit(principal is User, action == GalaxyIdentity::Action::"readAssignmentTarget", resource) ' +
      'when { resource is AssignmentTarget ' +
      '&& context has targetGroup ' +
      '&& context has administeredGroups ' +
      '&& context.administeredGroups.contains(context.targetGroup) };',
  };

  test('the five new permits have the exact design statement texts', () => {
    for (const [name, expected] of Object.entries(NEW_POLICY_STATEMENTS)) {
      expect(cedarStatement(`${name.charAt(0).toLowerCase()}${name.slice(1)}`)).toBe(expected);
    }
  });

  test('every new permit carries principal is User and never principal is Client', () => {
    for (const statement of Object.values(NEW_POLICY_STATEMENTS)) {
      expect(statement).toContain('principal is User');
      expect(statement).not.toContain('principal is Client');
      expect(statement).not.toContain('Client::');
    }
  });

  test('the claim/assignment permit separation holds (m-5834): guard line present and claim cannot match an assign/transfer', () => {
    // design › Security and IAM › Claim/assignment permit separation (m-5834):
    // the claim call passes memberGroups only (no targetUserGroups, no
    // administeredGroups); a group-owned assign/transfer always passes
    // targetUserGroups present-even-empty (and administeredGroups via
    // group_authority_scope). The claim permit therefore carries
    // `&& !(context has targetUserGroups)` and never dereferences
    // administeredGroups, so a plain member's assign/transfer cannot match it.
    const claim = cedarStatement('projectManagementGroupQueueClaim');
    expect(claim).toContain('&& !(context has targetUserGroups)');
    expect(claim).not.toContain('administeredGroups');
    expect(claim).not.toContain('GroupTarget');

    const claimPermit = cedarStatement('projectManagementGroupQueueClaim');
    const assignPermit = cedarStatement('projectManagementGroupQueueAssign');

    // A member's claim: targetGroup + memberGroups (containing the owning
    // group), no targetUserGroups/administeredGroups -> claim permit ALLOW,
    // assignment permit does not match.
    const memberClaim = { targetGroup: ['g-1'], memberGroups: ['g-1'] };
    expect(groupQueuePermitMatches(claimPermit, memberClaim)).toBe(true);
    expect(groupQueuePermitMatches(assignPermit, memberClaim)).toBe(false);

    // A plain member's assign/transfer on a group-owned row: targetGroup,
    // memberGroups, administeredGroups (empty) and targetUserGroups present
    // (empty or any target) -> claim permit is blocked by the guard; the
    // assignment permit fails administeredGroups.contains(targetGroup) -> deny.
    for (const targetUserGroups of [[], ['g-1'], ['g-2']]) {
      const memberAssign = {
        targetGroup: ['g-1'],
        memberGroups: ['g-1'],
        administeredGroups: [],
        targetUserGroups,
      };
      expect(groupQueuePermitMatches(claimPermit, memberAssign)).toBe(false);
      expect(groupQueuePermitMatches(assignPermit, memberAssign)).toBe(false);
    }

    // A group admin's assign to a member: both sets contain the owning group ->
    // assignment permit ALLOW, claim permit does not match (guard).
    const adminAssign = {
      targetGroup: ['g-1'],
      memberGroups: ['g-1'],
      administeredGroups: ['g-1'],
      targetUserGroups: ['g-1'],
    };
    expect(groupQueuePermitMatches(assignPermit, adminAssign)).toBe(true);
    expect(groupQueuePermitMatches(claimPermit, adminAssign)).toBe(false);

    // A group admin who is not a member claiming the row: the claim call has
    // no targetUserGroups/administeredGroups and memberGroups lacks the group
    // -> neither permit matches -> deny.
    const nonMemberAdminClaim = { targetGroup: ['g-1'], memberGroups: [] };
    expect(groupQueuePermitMatches(claimPermit, nonMemberAdminClaim)).toBe(false);
    expect(groupQueuePermitMatches(assignPermit, nonMemberAdminClaim)).toBe(false);
  });

  test('the two delivered permits gain the in-place has-guards (no other change)', () => {
    const manageAssignment = cedarStatement('projectManagementManageAssignmentRecord');
    expect(manageAssignment).toContain('resource is ProjectRecord && context has targetOwner');
    expect(manageAssignment).toBe(
      'permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
        'when { principal is User && resource is ProjectRecord && context has targetOwner ' +
        '&& ((principal.roles.contains("customerProjectManager") ' +
        '&& context.targetOwner == principal.sub ' +
        '&& context.assignedCustomers.contains(context.targetCustomer)) ' +
        '|| (principal.roles.contains("programManager") ' +
        '&& context.supervisedPMs.contains(context.targetOwner))) };',
    );
    const ruleScope = cedarStatement('projectManagementAssignmentRuleScope');
    expect(ruleScope).toContain('&& context has targetUserId');
    expect(ruleScope).toBe(
      'permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
        'when { principal is User && resource is ProjectAssignmentRule ' +
        '&& principal.roles.contains("programManager") ' +
        '&& context.assignedCustomers.contains(context.targetCustomer) ' +
        '&& context has targetUserId ' +
        '&& context.supervisedPMs.contains(context.targetUserId) };',
    );
  });

  test('GroupTarget appears in no policy text (only adminFullAccess permits it)', () => {
    const statements = cedarPolicies();
    expect(statements).toHaveLength(20);
    for (const policy of statements) {
      expect(policy.statementJson).not.toContain('GroupTarget');
    }
  });

  test('internalReadOnly is absent from every mutation permit and from the GroupQueue read permits', () => {
    const policies = synthProjectManagement().findResources('AWS::VerifiedPermissions::Policy');
    const byName = Object.entries(policies).map(([, p]) => ({
      name: (p.Properties as { Name?: string }).Name ?? '',
      statement:
        (p.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition?.Static
          ?.Statement ?? '',
    }));
    // Every mutation permit (manageProjectAssignment / manageProjectData) and
    // the two GroupQueue read permits never list internalReadOnly.
    const mutationStatements = byName.filter(
      (p) =>
        p.statement.includes('manageProjectAssignment') || p.statement.includes('manageProjectData'),
    );
    expect(mutationStatements.length).toBeGreaterThan(0);
    for (const p of mutationStatements) {
      expect(p.statement).not.toContain('internalReadOnly');
    }
    for (const name of [
      'name/projectManagementGroupQueueReadGroup',
      'name/projectManagementGroupQueueReadCollection',
    ]) {
      const policy = byName.find((p) => p.name === name);
      expect(policy).toBeDefined();
      expect(policy!.statement).not.toContain('internalReadOnly');
      expect(policy!.statement).not.toContain('orderOperations');
      expect(policy!.statement).not.toContain('integrationEngineer');
    }
  });

  test('the delivered fifteen statements stay byte-identical apart from the two has-guards', () => {
    const expectedDelivered: Record<string, string> = {
      ProjectManagementReadCollection:
        'permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
        'when { principal is User && resource is ProjectCollection ' +
        '&& (principal.roles.contains("customerProjectManager") ' +
        '|| principal.roles.contains("programManager")) };',
      ProjectManagementReadAssignedRecord:
        'permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
        'when { principal is User && resource is ProjectRecord ' +
        '&& (principal.roles.contains("customerProjectManager") ' +
        '|| principal.roles.contains("programManager")) ' +
        '&& context.assignedCustomers.contains(context.targetCustomer) };',
      ProjectManagementManageRecord:
        'permit(principal, action == GalaxyIdentity::Action::"manageProjectData", resource) ' +
        'when { principal is User && resource is ProjectRecord ' +
        '&& (principal.roles.contains("customerProjectManager") ' +
        '|| principal.roles.contains("orderOperations") ' +
        '|| principal.roles.contains("programManager")) ' +
        '&& context.assignedCustomers.contains(context.targetCustomer) };',
      ProjectManagementUnassignedQueueAccess:
        'permit(principal, action in [\n' +
        '    GalaxyIdentity::Action::"readProjectData",\n' +
        '    GalaxyIdentity::Action::"manageProjectAssignment"\n' +
        '  ], resource) ' +
        'when { principal is User && resource is UnassignedQueue ' +
        '&& (principal.roles.contains("customerProjectManager") ' +
        '|| principal.roles.contains("programManager") ' +
        '|| principal.roles.contains("admin")) };',
      ProjectManagementManageAssignmentRecord:
        'permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
        'when { principal is User && resource is ProjectRecord && context has targetOwner ' +
        '&& ((principal.roles.contains("customerProjectManager") ' +
        '&& context.targetOwner == principal.sub ' +
        '&& context.assignedCustomers.contains(context.targetCustomer)) ' +
        '|| (principal.roles.contains("programManager") ' +
        '&& context.supervisedPMs.contains(context.targetOwner))) };',
      ProjectManagementAssignmentRuleScope:
        'permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
        'when { principal is User && resource is ProjectAssignmentRule ' +
        '&& principal.roles.contains("programManager") ' +
        '&& context.assignedCustomers.contains(context.targetCustomer) ' +
        '&& context has targetUserId ' +
        '&& context.supervisedPMs.contains(context.targetUserId) };',
      ProjectManagementAssignmentRuleRead:
        'permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
        'when { principal is User && resource is ProjectAssignmentRule ' +
        '&& (principal.roles.contains("programManager") ' +
        '|| principal.roles.contains("admin")) ' +
        '&& !(context has targetCustomer) ' +
        '&& !(context has targetUserId) };',
      ProjectManagementChecklistTemplateManage:
        'permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource) ' +
        'when { principal is User && resource is ProjectChecklistTemplate ' +
        '&& (principal.roles.contains("admin") ' +
        '|| principal.roles.contains("programManager")) };',
      ProjectManagementInternalReadOnlyRead:
        'permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
        'when { principal is User ' +
        '&& (resource is ProjectCollection || resource is ProjectRecord) ' +
        '&& principal.roles.contains("internalReadOnly") };',
      ProjectManagementOwnFollowUpsRead:
        'permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
        'when { principal is User && resource is MyFollowUps };',
      ProjectManagementManageRolloutGroup:
        'permit(principal, action == GalaxyIdentity::Action::"manageRolloutGroup", resource) ' +
        'when { principal is User && principal.roles.contains("customerProjectManager") ' +
        '&& context.assignedCustomers.contains(context.targetCustomer) };',
      ProjectManagementManageRelease:
        'permit(principal, action == GalaxyIdentity::Action::"manageRelease", resource) ' +
        'when { principal is User && principal.roles.contains("customerProjectManager") ' +
        '&& context.assignedCustomers.contains(context.targetCustomer) };',
      ProjectManagementReadProjectReleaseView:
        'permit(principal == Client::"product-ordering-m2m-id-5678", ' +
        'action == GalaxyIdentity::Action::"readProjectReleaseView", resource) ' +
        'when { context.sourceComponent == "product-ordering" };',
      ProjectManagementRegisterHub:
        'permit(principal == Client::"project-management-m2m-id-9012", ' +
        'action == GalaxyIdentity::Action::"registerHub", resource);',
      ProjectManagementPublishBinding:
        'permit(principal == Client::"project-management-m2m-id-9012", ' +
        'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
        'when { context.sourceComponent == "project-management" };',
    };
    expect(cedarPolicies()).toHaveLength(20);
    for (const [name, expected] of Object.entries(expectedDelivered)) {
      expect(cedarStatement(`${name.charAt(0).toLowerCase()}${name.slice(1)}`)).toBe(expected);
    }
  });
});

/** The raw Cedar statement of the policy with the given VP `name/<x>` name. */
function cedarStatement(name: string): string {
  const policies = synthProjectManagement().findResources('AWS::VerifiedPermissions::Policy');
  const policy = Object.values(policies).find(
    (p) => (p.Properties as { Name?: string }).Name === `name/${name}`,
  );
  expect(policy).toBeDefined();
  return (
    (policy!.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition?.Static
      ?.Statement ?? ''
  );
}

/**
 * Evaluate the `when { ... }` clause list of a GroupQueue permit statement
 * against a decision context (m-5834 separation tests). Supports only the
 * clause forms those two permits use, so an unknown clause throws instead of
 * silently passing: `resource is GroupQueue`, `context has K`,
 * `!(context has K)`, `context.A.contains(context.B)`.
 */
function groupQueuePermitMatches(statement: string, context: Record<string, string[]>): boolean {
  const whenStart = statement.indexOf('when { ');
  const whenEnd = statement.lastIndexOf(' };');
  expect(whenStart).toBeGreaterThanOrEqual(0);
  expect(whenEnd).toBeGreaterThan(whenStart);
  const clauses = statement
    .slice(whenStart + 'when { '.length, whenEnd)
    .split(' && ')
    .map((clause) => clause.trim());
  return clauses.every((clause) => {
    if (clause === 'resource is GroupQueue') {
      return true;
    }
    const has = /^context has (\w+)$/.exec(clause);
    if (has) {
      return Object.prototype.hasOwnProperty.call(context, has[1]);
    }
    const notHas = /^!\(context has (\w+)\)$/.exec(clause);
    if (notHas) {
      return !Object.prototype.hasOwnProperty.call(context, notHas[1]);
    }
    const contains = /^context\.(\w+)\.contains\(context\.(\w+)\)$/.exec(clause);
    if (contains) {
      const target = context[contains[2]]?.[0];
      return target !== undefined && (context[contains[1]] ?? []).includes(target);
    }
    throw new Error(`unsupported GroupQueue permit clause: ${clause}`);
  });
}

describe('ProjectManagementStack — pm-assignment Cedar policies (11.2, design › Security and IAM › Cedar; TM-3/S8/S9)', () => {
  test('the delivered PM read/manage role lists gain programManager (assignedCustomers condition stays)', () => {
    // design › Security and IAM › Cedar: additive extension of the delivered
    // readProjectData/manageProjectData role lists. A programManager inherits
    // customer scope through the decision-time assignedCustomers union
    // (ADR-0024 decision 3) — the condition itself is unchanged.
    const readCollection = cedarStatement('projectManagementReadCollection');
    expect(readCollection).toContain('principal.roles.contains("customerProjectManager")');
    expect(readCollection).toContain('principal.roles.contains("programManager")');
    // the collection permit still makes ONE decision; the handler row-filters
    expect(readCollection).not.toContain('targetCustomer');

    const readRecord = cedarStatement('projectManagementReadAssignedRecord');
    expect(readRecord).toContain('principal.roles.contains("customerProjectManager")');
    expect(readRecord).toContain('principal.roles.contains("programManager")');
    expect(readRecord).toContain('context.assignedCustomers.contains(context.targetCustomer)');

    const manage = cedarStatement('projectManagementManageRecord');
    expect(manage).toContain('principal.roles.contains("customerProjectManager")');
    expect(manage).toContain('principal.roles.contains("orderOperations")');
    expect(manage).toContain('principal.roles.contains("programManager")');
    expect(manage).toContain('context.assignedCustomers.contains(context.targetCustomer)');
  });

  test('ProjectRecord manageProjectAssignment permits the owning PM and the supervising PGM (admin rides the blanket)', () => {
    // design › Security and IAM › Cedar + ADR-0024 decision 4: the owning PM
    // (owner == caller subject AND customer covered) or the supervising PGM
    // (current owner among its supervised PMs); the decision reads the CURRENT
    // owner every request, so the previous owner loses modify rights immediately.
    const statement = cedarStatement('projectManagementManageAssignmentRecord');
    expect(statement).toContain('GalaxyIdentity::Action::"manageProjectAssignment"');
    expect(statement).toContain('principal is User');
    expect(statement).toContain('resource is ProjectRecord');
    // owning PM leg
    expect(statement).toContain('principal.roles.contains("customerProjectManager")');
    expect(statement).toContain('context.targetOwner == principal.sub');
    expect(statement).toContain('context.assignedCustomers.contains(context.targetCustomer)');
    // supervising PGM leg
    expect(statement).toContain('principal.roles.contains("programManager")');
    expect(statement).toContain('context.supervisedPMs.contains(context.targetOwner)');
    // admin rides the delivered adminFullAccess blanket; no explicit admin role
    expect(statement).not.toContain('"admin"');
    // deny-by-absence: internalReadOnly is never listed on a mutation permit
    expect(statement).not.toContain('internalReadOnly');
    expect(statement).not.toContain('orderOperations');
    expect(statement).not.toContain('principal is Client');
  });

  test('UnassignedQueue permit: queue read + claim/first-assign for PM, PGM and admin only', () => {
    // design › Security and IAM › Cedar + ADR-0024 decision 5: the shared
    // claim pool is deliberately not customer-scoped; the handler picks
    // UnassignedQueue for an unassigned project (that is where claim and the
    // first assign authorize) and the queue read uses readProjectData on it.
    const statement = cedarStatement('projectManagementUnassignedQueueAccess');
    expect(statement).toContain('resource is UnassignedQueue');
    expect(statement).toContain('principal is User');
    expect(statement).toContain('GalaxyIdentity::Action::"readProjectData"');
    expect(statement).toContain('GalaxyIdentity::Action::"manageProjectAssignment"');
    // exact role set — customerProjectManager, programManager, admin only
    expect(statement).toContain('principal.roles.contains("customerProjectManager")');
    expect(statement).toContain('principal.roles.contains("programManager")');
    expect(statement).toContain('principal.roles.contains("admin")');
    expect(statement).not.toContain('internalReadOnly');
    expect(statement).not.toContain('orderOperations');
    expect(statement).not.toContain('integrationEngineer');
    // deliberately not customer-scoped (the shared claim pool)
    expect(statement).not.toContain('assignedCustomers');
    expect(statement).not.toContain('targetCustomer');
    expect(statement).not.toContain('supervisedPMs');
  });

  test('ProjectAssignmentRule write permit is scoped on both legs (customer coverage AND supervised-PM target, TM-3)', () => {
    // design › Workflows › Rule maintenance scoping (TM-3 / m-1655): a PGM may
    // create/update/delete rules only for supervised-coverage customers toward
    // supervised-PM targets; out-of-scope 403 before any write; admin rides
    // the delivered blanket.
    const statement = cedarStatement('projectManagementAssignmentRuleScope');
    expect(statement).toContain('GalaxyIdentity::Action::"manageProjectAssignment"');
    expect(statement).toContain('resource is ProjectAssignmentRule');
    expect(statement).toContain('principal is User');
    expect(statement).toContain('principal.roles.contains("programManager")');
    expect(statement).toContain('context.assignedCustomers.contains(context.targetCustomer)');
    expect(statement).toContain('context.supervisedPMs.contains(context.targetUserId)');
    // no other role may maintain rules
    expect(statement).not.toContain('customerProjectManager');
    expect(statement).not.toContain('"admin"');
    expect(statement).not.toContain('internalReadOnly');
    expect(statement).not.toContain('orderOperations');
  });

  test('ProjectAssignmentRule read permit is the unscoped admin/PGM collection read (accepted residual) and excludes the write shape', () => {
    // threat-model §7 accepted residual: rule READS stay unscoped for PGMs
    // (configuration metadata). Reads call with NO target context, so the
    // has-guards keep an out-of-scope WRITE (which always carries
    // targetCustomer/targetUserId) from matching this read permit.
    const statement = cedarStatement('projectManagementAssignmentRuleRead');
    expect(statement).toContain('GalaxyIdentity::Action::"manageProjectAssignment"');
    expect(statement).toContain('resource is ProjectAssignmentRule');
    expect(statement).toContain('principal is User');
    expect(statement).toContain('principal.roles.contains("programManager")');
    expect(statement).toContain('principal.roles.contains("admin")');
    expect(statement).toContain('!(context has targetCustomer)');
    expect(statement).toContain('!(context has targetUserId)');
    expect(statement).not.toContain('assignedCustomers');
    expect(statement).not.toContain('supervisedPMs');
    expect(statement).not.toContain('customerProjectManager');
    expect(statement).not.toContain('internalReadOnly');
    expect(statement).not.toContain('orderOperations');
  });

  test('ProjectChecklistTemplate manageProjectAssignment permit is admin + programManager only (accepted residual)', () => {
    // design › Security and IAM › Cedar: template maintenance is admin +
    // programManager only, NOT oversight-scoped (recorded accepted residual);
    // customerProjectManager and internalReadOnly are denied.
    const statement = cedarStatement('projectManagementChecklistTemplateManage');
    expect(statement).toContain('GalaxyIdentity::Action::"manageProjectAssignment"');
    expect(statement).toContain('resource is ProjectChecklistTemplate');
    expect(statement).toContain('principal is User');
    expect(statement).toContain('principal.roles.contains("admin")');
    expect(statement).toContain('principal.roles.contains("programManager")');
    expect(statement).not.toContain('assignedCustomers');
    expect(statement).not.toContain('supervisedPMs');
    expect(statement).not.toContain('customerProjectManager');
    expect(statement).not.toContain('internalReadOnly');
    expect(statement).not.toContain('orderOperations');
    expect(statement).not.toContain('integrationEngineer');
  });

  test('ProjectManagementOwnFollowUpsRead is the role-free own-follow-ups read permit (11.8, m-3426 (b))', () => {
    // design › Security and IAM › Cedar — Own follow-ups (MyFollowUps
    // resource type); m-3426 (b) / decision m-3527: one additive permit —
    // permit(principal, action == readProjectData, resource) when
    // { principal is User && resource is MyFollowUps }. It carries NO role
    // condition and NO customer condition: every signed-in Cognito user
    // (including role-less callers and orderOperations / integrationEngineer /
    // internalReadOnly) reads their own aggregate because the handler query is
    // pinned to caller.subject; M2M Client principals are excluded by
    // `principal is User`.
    const statement = cedarStatement('projectManagementOwnFollowUpsRead');
    expect(statement).toBe(
      'permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
        'when { principal is User && resource is MyFollowUps };',
    );
    // Role-free, customer-free, Client-free.
    expect(statement).toContain('principal is User');
    expect(statement).toContain('resource is MyFollowUps');
    expect(statement).not.toContain('principal is Client');
    expect(statement).not.toContain('principal.roles');
    expect(statement).not.toContain('assignedCustomers');
    expect(statement).not.toContain('targetCustomer');
    expect(statement).not.toContain('supervisedPMs');
    // Read-only: no mutation action and no mutation role vocabulary.
    expect(statement).not.toContain('manageProjectData');
    expect(statement).not.toContain('manageProjectAssignment');
    expect(statement).not.toContain('internalReadOnly');
  });

  test('internalReadOnly read-any permit grants readProjectData across ProjectCollection/ProjectRecord with no customer condition', () => {
    // ADR-0024 decision 6 / design › Security and IAM › Cedar: the role has no
    // customer assignments of its own, so the read permit carries no
    // assignedCustomers/targetCustomer condition (the read-all overdue scope
    // and collection reads ride readProjectData on ProjectCollection/Record).
    const statement = cedarStatement('projectManagementInternalReadOnlyRead');
    expect(statement).toContain('GalaxyIdentity::Action::"readProjectData"');
    expect(statement).toContain('resource is ProjectCollection');
    expect(statement).toContain('resource is ProjectRecord');
    expect(statement).toContain('principal is User');
    expect(statement).toContain('principal.roles.contains("internalReadOnly")');
    expect(statement).not.toContain('assignedCustomers');
    expect(statement).not.toContain('targetCustomer');
    // read only — never a mutation action
    expect(statement).not.toContain('manageProjectData');
    expect(statement).not.toContain('manageProjectAssignment');
  });

  test('DENY-BY-ABSENCE (code-review checklist): internalReadOnly is absent from every mutation permit', () => {
    // threat-model S8 / ADR-0024 decision 6: "read never implies write" is a
    // property of the policy set. This is the invariant a FUTURE mutation
    // permit can break: every new mutation permit MUST keep internalReadOnly
    // out of its role list (deny-by-absence fails safe only while that holds).
    const policies = synthProjectManagement().findResources('AWS::VerifiedPermissions::Policy');
    const byName = Object.entries(policies).map(([, p]) => ({
      name: (p.Properties as { Name?: string }).Name ?? '',
      statement:
        (p.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition?.Static
          ?.Statement ?? '',
    }));
    // internalReadOnly appears in exactly ONE permit — the read-any permit.
    const mentioning = byName.filter((p) => p.statement.includes('internalReadOnly'));
    expect(mentioning).toHaveLength(1);
    expect(mentioning[0].name).toBe('name/projectManagementInternalReadOnlyRead');
    // No mutation statement lists the role...
    const mutationStatements = byName.filter(
      (p) =>
        p.statement.includes('manageProjectData') || p.statement.includes('manageProjectAssignment'),
    );
    expect(mutationStatements.length).toBeGreaterThan(0);
    for (const p of mutationStatements) {
      expect(p.statement).not.toContain('internalReadOnly');
    }
    // ...and the queue permit (read + claim) never lists the role either.
    const queue = byName.find((p) => p.name === 'name/projectManagementUnassignedQueueAccess');
    expect(queue).toBeDefined();
    expect(queue!.statement).not.toContain('internalReadOnly');
  });
});

describe('ProjectManagementStack — consumer env split (7.2, design §8)', () => {
  test('the consumer RETAINS the hub/order/M2M vars and GAINS the dedupe table', () => {
    const env = envOfHandler('project_management.consumer.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    // The projection reads the current order with the component's own M2M
    // token and publishes post-commit on the queue path too.
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('project-management-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.PRODUCT_ORDERING_BASE_URL).toBe(
      `${PRODUCT_ORDERING_API_URL}/tmf-api/productOrderingManagement/v5`,
    );
    // GAINS the shared event-dedupe table (dedupe before any side effect).
    expect(env.EVENT_DEDUPE_TABLE_NAME).toBe('galaxy-event-dedupe');
    // D12 (design › §6/§8): the customer-reference resolution base URL —
    // the consumer resolves the relatedParty customer through party-account.
    expect(env.PARTY_ACCOUNT_BASE_URL).toBe(PARTY_ACCOUNT_API_URL);
  });

  test('the consumer DROPS only the JWT/Cedar/idempotency vars', () => {
    const env = envOfHandler('project_management.consumer.handler');
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    // The client SECRET is never an env var (Secrets Manager only).
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the API Lambda receives the documented configuration env vars (design §8)', () => {
    const env = envOfHandler('project_management.router.handler');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // Audience: the PKCE web client id + the project-management M2M client id
    // (design › §8 — the two accepted caller kinds).
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('web-client-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('project-management-m2m-id-9012');
    // add-project-hierarchy-model task 7.1: the product-ordering M2M client id
    // joins the audience — the internal releaseView read's bearer.
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain(PRODUCT_ORDERING_M2M_CLIENT_ID);
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.PRODUCT_ORDERING_BASE_URL).toBe(
      `${PRODUCT_ORDERING_API_URL}/tmf-api/productOrderingManagement/v5`,
    );
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('project-management-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    // The client SECRET is never an env var; the dedupe table is consumer-only.
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.EVENT_DEDUPE_TABLE_NAME).toBeUndefined();
    // D12: PARTY_ACCOUNT_BASE_URL is consumer-only (design › §8).
    expect(env.PARTY_ACCOUNT_BASE_URL).toBeUndefined();
  });

  test('the migration Lambda connects as the admin DSQL role', () => {
    expect(
      envOfHandler('galaxy_project_management_migrations.handler.lambda_handler').GALAXY_DSQL_USER,
    ).toBe('admin');
  });

  test('the hub-registration Lambda carries the hub URL + M2M identity env', () => {
    const env = envOfHandler('galaxy_project_management_hub_registration.handler.lambda_handler');
    expect(env.GALAXY_HUB_API_URL).toBe(HUB_API_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('project-management-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_M2M_SECRET_NAME).toBe('galaxy/dev/project-management/m2m-client-secret');
    // The client SECRET is never an env var (Secrets Manager only).
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
  });
});

describe('ProjectManagementStack — IAM grants (7.2, design §7, T11/AR-1)', () => {
  test('the API role grants ALL FIVE idempotency verbs on the shared table', () => {
    const policies = rolePoliciesJson('ProjectManagementApiFunctionExecutionRole');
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
    const policies = rolePoliciesJson('ProjectManagementApiFunctionExecutionRole');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
  });

  test('the API, consumer, command-consumer, flowback-consumer, evaluator and hub-registration roles grant GetSecretValue scoped to the project-management secret path', () => {
    const api = rolePoliciesJson('ProjectManagementApiFunctionExecutionRole');
    const consumer = rolePoliciesJson('ProjectManagementConsumerFunctionExecutionRole');
    // add-project-reporting-and-appointments: the command consumer reads the
    // SAME M2M secret for its post-commit publish (design › §7).
    const commandConsumer = rolePoliciesJson('ProjectCommandConsumerFunctionExecutionRole');
    // add-appointment-flowback 8.4: the flowback consumer reads the SAME M2M
    // secret for its announcement publish (design › Security and IAM).
    const flowbackConsumer = rolePoliciesJson('ProjectFlowbackConsumerFunctionExecutionRole');
    // add-four-date-model 5.3: the scheduled evaluator publishes post-commit
    // with the same publisher identity (design › Security and IAM).
    const evaluator = rolePoliciesJson('ProjectManagementEvaluatorFunctionExecutionRole');
    for (const policies of [api, consumer, commandConsumer, flowbackConsumer, evaluator]) {
      expect(policies).toContain('secretsmanager:GetSecretValue');
      expect(policies).toContain(
        'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/project-management/m2m-client-secret',
      );
      // No other secret path is granted.
      expect(policies).not.toContain('galaxy/dev/service-ordering/');
      expect(policies).not.toContain('galaxy/dev/identity/');
    }
    // Exactly six roles carry the scoped secret grant (API + consumer +
    // command-consumer + flowback-consumer + evaluator + hub-registration);
    // the migration role carries none (asserted below).
    const policies = synthProjectManagement().findResources('AWS::IAM::Policy');
    const secretPolicies = Object.entries(policies).filter(([, p]) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {}).includes(
        'secretsmanager:GetSecretValue',
      ),
    );
    expect(secretPolicies).toHaveLength(6);
  });

  test('the API role grants DSQL connect and NO SQS (design §7)', () => {
    const policies = rolePoliciesJson('ProjectManagementApiFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    expect(policies).not.toContain('sqs:');
  });

  test('the consumer role grants SQS consume on queue + DLQ, dedupe verbs, DSQL and the scoped secret — NO Cedar grant (AR-1)', () => {
    const policies = rolePoliciesJson('ProjectManagementConsumerFunctionExecutionRole');
    expect(policies).toContain('sqs:ReceiveMessage');
    expect(policies).toContain('sqs:DeleteMessage');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    // The dedupe check + mark verbs on the SHARED dedupe table only.
    expect(policies).toContain('dynamodb:GetItem');
    expect(policies).toContain('dynamodb:PutItem');
    expect(policies).toContain(
      'arn:aws:dynamodb:us-east-2:123456789012:table/galaxy-event-dedupe',
    );
    // No idempotency-table grant (no gateway on the queue path).
    expect(policies).not.toContain('table/galaxy-idempotency');
    // NO Cedar step on the queue path (AR-1 — the queue policy is the
    // authorization boundary; design › §7).
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('events:PutEvents');
  });

  test('the migration role grants DSQL connect ONLY (design §7)', () => {
    const policies = rolePoliciesJson('MigrationFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).not.toContain('secretsmanager:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('verifiedpermissions:');
  });

  test('the hub-registration role grants the scoped secret read ONLY (design §7)', () => {
    const policies = rolePoliciesJson('HubRegistrationFunctionExecutionRole');
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/project-management/m2m-client-secret',
    );
    expect(policies).not.toContain('dsql:');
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

describe('ProjectManagementStack — delivery queue + DLQ + ESM (7.2, design §3)', () => {
  test('the delivery queue and DLQ exist with the hub-derived name and maxReceiveCount 5', () => {
    const queues = synthProjectManagement().findResources('AWS::SQS::Queue');
    const delivery = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-project-management',
    );
    expect(delivery).toBeDefined();
    // RedrivePolicy renders as an object in the template (the delivered
    // service-ordering test reads it the same way).
    const redrive = (delivery!.Properties as { RedrivePolicy?: { maxReceiveCount: number } })
      .RedrivePolicy;
    expect(redrive).toBeDefined();
    expect(redrive!.maxReceiveCount).toBe(5);
    const dlq = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-project-management-dlq',
    );
    expect(dlq).toBeDefined();
  });

  test('the delivery queue policy allows SendMessage ONLY from EventBridge (same account, TLS)', () => {
    // The queue's resource policy renders as an AWS::SQS::QueuePolicy (the
    // service-ordering delivery-queue precedent).
    const queuePolicies = synthProjectManagement().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(queuePolicies).map((p) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    const allow = docs.find(
      (d) => d.includes('sqs:SendMessage') && d.includes('events.amazonaws.com'),
    );
    expect(allow).toBeDefined();
    expect(allow).toContain('aws:SourceAccount');
    expect(allow).toContain('123456789012');
  });

  test('the delivery queue enforces SSL-only (AwsSolutions-SQS4 remediated)', () => {
    const queuePolicies = synthProjectManagement().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(queuePolicies).map((p) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    expect(docs.some((d) => d.includes('"Deny"') && d.includes('aws:SecureTransport'))).toBe(true);
  });

  test('the ESM consumes the delivery queue with batch 10 and ReportBatchItemFailures', () => {
    // add-project-reporting-and-appointments: the stack now has TWO ESMs
    // (delivery + command), so select by source queue (the helper).
    const esm = esmForQueue('galaxy-eventhub-project-management');
    expect(esm.BatchSize).toBe(10);
    expect(esm.FunctionResponseTypes).toContain('ReportBatchItemFailures');
  });
});

describe('ProjectManagementStack — command queue + command consumer (7.1, add-project-reporting-and-appointments)', () => {
  test('the command queue and DLQ exist (standard, maxReceiveCount 5)', () => {
    const queues = synthProjectManagement().findResources('AWS::SQS::Queue');
    const command = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'project-management-commands',
    );
    expect(command).toBeDefined();
    // Standard queue (FIFO names end in .fifo — AGENTS.md §2.4: FIFO only
    // where per-order ordering is required; the command channel is not).
    expect((command!.Properties as { QueueName?: string }).QueueName).not.toMatch(/\.fifo$/);
    const redrive = (command!.Properties as { RedrivePolicy?: { maxReceiveCount: number } })
      .RedrivePolicy;
    expect(redrive).toBeDefined();
    expect(redrive!.maxReceiveCount).toBe(5);
    const dlq = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'project-management-commands-dlq',
    );
    expect(dlq).toBeDefined();
  });

  test('R1: NO sqs:SendMessage grant on the command queue or DLQ — trusted-internal-producers-only (party-account T-12 pattern)', () => {
    // The command queue's resource policy carries ONLY the SSL-only deny —
    // no ALLOW statement grants SendMessage to any principal (no user-facing
    // or cross-service write; threat-model R1, closes the CDK side of board
    // challenge m-0919). Trusted internal producers add their scoped grants
    // when they land; the deploy/test tooling uses the deployer's credentials.
    const docs = queuePolicyDocsForQueue('project-management-commands');
    expect(docs.length).toBeGreaterThan(0);
    for (const doc of docs) {
      expect(doc).not.toContain('sqs:SendMessage');
    }
    // No IAM role policy anywhere grants sqs:SendMessage (the consume grants
    // are ReceiveMessage/DeleteMessage only).
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('sqs:SendMessage');
    }
  });

  test('the command queue enforces SSL-only (AwsSolutions-SQS4 remediated)', () => {
    const docs = queuePolicyDocsForQueue('project-management-commands');
    expect(docs.some((d) => d.includes('"Deny"') && d.includes('aws:SecureTransport'))).toBe(true);
  });

  test('the command consumer role: DSQL + IsAuthorized + five idempotency verbs + scoped secret + consume verbs — NO S3, NO events:PutEvents, NO SendMessage', () => {
    const policies = rolePoliciesJson('ProjectCommandConsumerFunctionExecutionRole');
    // DSQL connect (the delivered ICA-12 pattern — design › §7).
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    // The SAME Cedar decision as the REST path (R9 — no internal-command shortcut).
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
    // ALL FIVE idempotency verbs on the shared table (the m-0015 lesson —
    // the shared IdempotencyGateway uses ConditionCheckItem + DeleteItem too).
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
    // Scoped M2M secret (post-commit publish, design › D8).
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/project-management/m2m-client-secret',
    );
    // SQS consume verbs on the command queue + DLQ only (design › §7).
    expect(policies).toContain('sqs:ReceiveMessage');
    expect(policies).toContain('sqs:DeleteMessage');
    // NO S3 grant (D9 — report generation/export stay sync; the async
    // commands never touch the documents bucket).
    expect(policies).not.toContain('s3:');
    // NO direct bus write (ADR-0001 — the hub HTTP publish boundary).
    expect(policies).not.toContain('events:PutEvents');
    // NO SendMessage (R1 — the consumer consumes only).
    expect(policies).not.toContain('sqs:SendMessage');
  });

  test('the command consumer env: COMMAND_QUEUE_URL + the shared-handler vars, NO JWT vars, NO S3 vars', () => {
    const env = envOfHandler('project_management.command_consumer.handler');
    // The ESM source (design › §8).
    expect(env.COMMAND_QUEUE_URL).toBeDefined();
    // Retained: the shared Cedar decision + IdempotencyGateway + post-commit publish.
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('project-management-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    // Dropped: the queue path verifies no JWT (the acting context is rebuilt
    // from the envelope's principal by a trusted producer).
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    // No S3 vars (D9 — generation/export stay sync).
    expect(env.DOCUMENTS_BUCKET_NAME).toBeUndefined();
    expect(env.REPORT_DOWNLOAD_TTL_SECONDS).toBeUndefined();
    // The client SECRET is never an env var; the force-fail toggle never ships.
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the command ESM consumes the command queue with batch 10 and ReportBatchItemFailures', () => {
    const esm = esmForQueue('project-management-commands');
    expect(esm.BatchSize).toBe(10);
    expect(esm.FunctionResponseTypes).toContain('ReportBatchItemFailures');
  });

  test('the router role gains ONLY s3:PutObject + s3:GetObject on the project-reports/* prefix (#6 grants retained)', () => {
    const policies = rolePoliciesJson('ProjectManagementApiFunctionExecutionRole');
    // The ONLY new grant (design › §7, threat-model R5 — the presigned GET is
    // signed with the router role's credentials, so GetObject is required).
    expect(policies).toContain('s3:PutObject');
    expect(policies).toContain('s3:GetObject');
    expect(policies).toContain('project-reports/*');
    // No wildcard S3 surface. (add-project-documents-and-notes task 7.1: the
    // role NOW also carries the two new prefix grants + the prefix-conditioned
    // ListBucket — asserted in the dedicated describe block below; the
    // project-reports/* grant itself is still Put/Get only.)
    expect(policies).not.toContain('s3:*');
    // The #6 grants are retained (purely additive change).
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain('dynamodb:GetItem');
    expect(policies).toContain('secretsmanager:GetSecretValue');
  });

  test('the router env gains DOCUMENTS_BUCKET_NAME + REPORT_DOWNLOAD_TTL_SECONDS (default 900)', () => {
    const env = envOfHandler('project_management.router.handler');
    expect(env.DOCUMENTS_BUCKET_NAME).toBe('galaxy-dev-project-management-documents');
    // threat-model R5: the presigned-URL TTL default is 15 minutes.
    expect(env.REPORT_DOWNLOAD_TTL_SECONDS).toBe('900');
  });

  test('the documents bucket is non-public with SSE and the SSL-only deny', () => {
    const buckets = synthProjectManagement().findResources('AWS::S3::Bucket');
    const bucket = Object.values(buckets).find(
      (b) =>
        (b.Properties as { BucketName?: string }).BucketName ===
        'galaxy-dev-project-management-documents',
    );
    expect(bucket).toBeDefined();
    const props = bucket!.Properties as {
      BucketEncryption?: {
        ServerSideEncryptionConfiguration?: Array<{
          ServerSideEncryptionByDefault?: { SSEAlgorithm?: string };
        }>;
      };
      PublicAccessBlockConfiguration?: Record<string, boolean>;
    };
    expect(
      props.BucketEncryption?.ServerSideEncryptionConfiguration?.[0]?.ServerSideEncryptionByDefault
        ?.SSEAlgorithm,
    ).toBe('AES256');
    expect(props.PublicAccessBlockConfiguration).toMatchObject({
      BlockPublicAcls: true,
      BlockPublicPolicy: true,
      IgnorePublicAcls: true,
      RestrictPublicBuckets: true,
    });
  });
});

describe('ProjectManagementStack — document storage (add-project-documents-and-notes task 7.1, design › IAM/CDK deltas)', () => {
  const POLICY_PARAM_NAME = '/galaxy/dev/project-management/document-policy';

  /** The API role's inline policy document, parsed. */
  function apiRolePolicy(): { Statement: Array<Record<string, unknown>> } {
    return JSON.parse(rolePoliciesJson('ProjectManagementApiFunctionExecutionRole'));
  }

  /** The statement's actions as an array (CDK renders a single action as a
   * one-element array). */
  function actionsOf(statement: Record<string, unknown>): string[] {
    const action = statement.Action;
    return Array.isArray(action) ? (action as string[]) : [action as string];
  }

  /** The documents bucket's logical ID (its ARN renders as Fn::GetAtt, so the
   * grant assertions reference the logical ID + the exact prefix suffix). */
  function documentsBucketLogicalId(): string {
    const buckets = synthProjectManagement().findResources('AWS::S3::Bucket');
    const [id] = Object.keys(buckets).filter(
      (k) =>
        (buckets[k].Properties as { BucketName?: string }).BucketName ===
        'galaxy-dev-project-management-documents',
    );
    expect(id).toBeDefined();
    return id;
  }

  /** Assert a grant statement targets the documents bucket with the given
   * exact object-key suffix (the ARN renders as Fn::GetAtt + the suffix). */
  function expectBucketSuffix(statement: Record<string, unknown>, suffix: string): void {
    const resJson = JSON.stringify(statement.Resource);
    expect(resJson).toContain(documentsBucketLogicalId());
    expect(resJson).toContain(suffix);
  }

  test('the router role grants Get/Put/Delete scoped to project-documents/* ONLY', () => {
    const doc = apiRolePolicy();
    const stmt = doc.Statement.find((s) =>
      JSON.stringify(s.Resource).includes('/project-documents/*'),
    );
    expect(stmt).toBeDefined();
    expect(actionsOf(stmt!)).toEqual(['s3:GetObject', 's3:PutObject', 's3:DeleteObject']);
    expectBucketSuffix(stmt!, '/project-documents/*');
    // The staging→final CopyObject is authorized by GetObject on the SOURCE
    // prefix + PutObject on the DESTINATION prefix (AWS docs — there is NO
    // s3:CopyObject IAM action); both prefixes carry Get+Put, so
    // "copy source+destination" is covered (board challenge m-2333).
  });

  test('the router role grants Get/Put/Delete + prefix-conditioned ListBucket on project-documents-staging/*', () => {
    const doc = apiRolePolicy();
    const objStmt = doc.Statement.find((s) =>
      JSON.stringify(s.Resource).includes('/project-documents-staging/*'),
    );
    expect(objStmt).toBeDefined();
    expect(actionsOf(objStmt!)).toEqual(['s3:GetObject', 's3:PutObject', 's3:DeleteObject']);
    expectBucketSuffix(objStmt!, '/project-documents-staging/*');
    // ListBucket on the bucket ARN ONLY with the staging-prefix condition
    // (design › IAM/CDK deltas 1 — never a bare bucket-wide list).
    const listStmt = doc.Statement.find((s) => actionsOf(s).includes('s3:ListBucket'));
    expect(listStmt).toBeDefined();
    expect(JSON.stringify(listStmt!.Resource)).toContain(documentsBucketLogicalId());
    expect(listStmt!.Condition).toEqual({
      StringLike: { 's3:prefix': 'project-documents-staging/*' },
    });
  });

  test('the delivered project-reports/* grant is untouched (Put/Get only)', () => {
    const doc = apiRolePolicy();
    const stmt = doc.Statement.find((s) =>
      JSON.stringify(s.Resource).includes('/project-reports/*'),
    );
    expect(stmt).toBeDefined();
    expect(actionsOf(stmt!)).toEqual(['s3:PutObject', 's3:GetObject']);
    expectBucketSuffix(stmt!, '/project-reports/*');
  });

  test('exactly ONE lifecycle rule expires project-documents-staging/ after 1 day; the other prefixes are excluded', () => {
    const buckets = synthProjectManagement().findResources('AWS::S3::Bucket');
    const bucket = Object.values(buckets).find(
      (b) =>
        (b.Properties as { BucketName?: string }).BucketName ===
        'galaxy-dev-project-management-documents',
    );
    expect(bucket).toBeDefined();
    const rules = (bucket!.Properties as { LifecycleConfiguration?: { Rules?: unknown[] } })
      .LifecycleConfiguration?.Rules ?? [];
    expect(rules).toHaveLength(1);
    expect(rules[0]).toMatchObject({
      Id: 'ExpireStagingUploads',
      Prefix: 'project-documents-staging/',
      Status: 'Enabled',
      ExpirationInDays: 1,
    });
    // No rule touches the immutable finals or the report PDFs.
    const ruleJson = JSON.stringify(rules);
    expect(ruleJson).not.toContain('project-documents/');
    expect(ruleJson).not.toContain('project-reports/');
  });

  test('the document-policy parameter is seeded ONCE (no CDK-managed value; seed CR carries the defaults)', () => {
    const template = synthProjectManagement();
    // RC-PD-1: the document-policy parameter is NO LONGER a CDK-managed
    // AWS::SSM::Parameter — a template-managed value would be drift-corrected
    // on every cdk deploy, silently reverting operator edits (the design's
    // "edit in place, no deployment" promise). The seed CR creates it only
    // when absent. (The only template-managed parameter is the
    // add-project-hierarchy-model api-endpoint seam, asserted separately.)
    const parameters = Object.values(template.findResources('AWS::SSM::Parameter'));
    expect(
      parameters.some((p) => (p.Properties as { Name?: string }).Name === POLICY_PARAM_NAME),
    ).toBe(false);
    // The seed CR exists and carries the parameter name + the design defaults.
    const seeds = template.findResources('Custom::GalaxyProjectManagementDocumentPolicySeed');
    const entries = Object.values(seeds);
    expect(entries).toHaveLength(1);
    const props = entries[0].Properties as { ParameterName?: string; DefaultPolicy?: string };
    expect(props.ParameterName).toBe(POLICY_PARAM_NAME);
    const policy = JSON.parse(props.DefaultPolicy ?? '{}') as {
      maxFileSizeBytes?: number;
      allowedMimeTypes?: string[];
      customDocumentTypes?: string[];
    };
    expect(policy.maxFileSizeBytes).toBe(26214400);
    expect(policy.allowedMimeTypes).toEqual([
      'application/pdf',
      'application/msword',
      'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
      'application/vnd.ms-excel',
      'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      'image/png',
      'image/jpeg',
      'text/plain',
      'text/csv',
    ]);
    expect(policy.customDocumentTypes).toEqual([]);
    // The seed function's env carries the same defaults (the handler's
    // fallback path) + the exact parameter name.
    const env = envOfHandler('galaxy_project_management_document_policy_seed.handler.lambda_handler');
    expect(env.DOCUMENT_POLICY_PARAMETER).toBe(POLICY_PARAM_NAME);
    expect(JSON.parse(env.DOCUMENT_POLICY_DEFAULT as string)).toEqual(policy);
  });

  test('the seed handler is create-only: ParameterNotFound guard, no overwrite anywhere', () => {
    // Source-level pin of the seed-once guarantee (the behavioural half lives
    // in the lambda package's pytest suite): the handler branches on
    // ParameterNotFound and NEVER passes an overwrite flag to put_parameter.
    const handlerSrc = fs.readFileSync(
      path.join(
        __dirname,
        '..',
        'lambda',
        'project-management-document-policy-seed',
        'src',
        'galaxy_project_management_document_policy_seed',
        'handler.py',
      ),
      'utf8',
    );
    expect(handlerSrc).toContain('ParameterNotFound');
    expect(handlerSrc).toContain('put_parameter');
    expect(handlerSrc).not.toMatch(/overwrite\s*=\s*True/i);
    // Update is a no-op (the template never re-asserts the value).
    expect(handlerSrc).toMatch(/Update is a no-op/);
  });

  test('the seed role grants Get/Put/DeleteParameter scoped to the EXACT parameter ARN (no wildcard)', () => {
    const doc = JSON.parse(
      rolePoliciesJson('DocumentPolicySeedFunctionExecutionRole'),
    ) as { Statement: Array<Record<string, unknown>> };
    const ssmStmts = doc.Statement.filter((s) => actionsOf(s).some((a) => a.startsWith('ssm:')));
    expect(ssmStmts).toHaveLength(1);
    expect(actionsOf(ssmStmts[0]).sort()).toEqual([
      'ssm:DeleteParameter',
      'ssm:GetParameter',
      'ssm:PutParameter',
    ]);
    const resource = JSON.stringify(ssmStmts[0].Resource);
    expect(resource).toContain(
      'arn:aws:ssm:us-east-2:123456789012:parameter/galaxy/dev/project-management/document-policy',
    );
    expect(resource).not.toContain('*');
  });

  test('the router role grants ssm:GetParameter scoped to the EXACT parameter ARN (no wildcard)', () => {
    const doc = apiRolePolicy();
    // The router role holds two read-only GetParameter statements: the
    // document policy (RC-PD-1) + the platform scheduling defaults
    // (add-four-date-model 5.3) — both on exact parameter ARNs, never a
    // wildcard.
    const ssmStmts = doc.Statement.filter((s) => actionsOf(s).some((a) => a.startsWith('ssm:')));
    expect(ssmStmts).toHaveLength(2);
    const documentPolicyStmts = ssmStmts.filter((s) =>
      JSON.stringify(s.Resource).includes('project-management/document-policy'),
    );
    expect(documentPolicyStmts).toHaveLength(1);
    expect(actionsOf(documentPolicyStmts[0])).toEqual(['ssm:GetParameter']);
    const resource = JSON.stringify(documentPolicyStmts[0].Resource);
    expect(resource).toContain(
      'arn:aws:ssm:us-east-2:123456789012:parameter/galaxy/dev/project-management/document-policy',
    );
    expect(resource).not.toContain('*');
    const policies = rolePoliciesJson('ProjectManagementApiFunctionExecutionRole');
    expect(policies).not.toContain('ssm:*');
  });

  test('no new queue, bucket or table — the delta is IAM + lifecycle + the seed CR', () => {
    const template = synthProjectManagement();
    // The delivered resource counts are UNCHANGED except the seed-once CR
    // (RC-PD-1): the seed function + its provider framework function replace
    // the CDK-managed SSM parameter. No queue, topic, bucket, table or
    // hourly-charged service is added.
    // The 12 Lambdas: 8 Galaxy functions (migration, hub-registration, API
    // router, consumer, command-consumer, flowback-consumer, document-policy
    // seed, evaluator) + 4 framework/provider functions (add-four-date-model
    // 5.3 added the evaluator).
    expect(Object.keys(template.findResources('AWS::Lambda::Function'))).toHaveLength(12);
    // The 8 queues: delivery, command and flowback pairs + the orchestration
    // consumer pair (add-four-date-model 5.3).
    expect(Object.keys(template.findResources('AWS::SQS::Queue'))).toHaveLength(8);
    expect(Object.keys(template.findResources('AWS::S3::Bucket'))).toHaveLength(1);
    expect(template.findResources('AWS::DynamoDB::Table')).toEqual({});
    // The document-policy SSM surface is the seed CR (RC-PD-1); the only
    // template-managed parameter is the add-project-hierarchy-model api-endpoint
    // seam (design › Configuration; board m-4084).
    const parameterNames = Object.values(template.findResources('AWS::SSM::Parameter')).map(
      (p) => (p.Properties as { Name?: string }).Name,
    );
    expect(parameterNames).toEqual(['/galaxy/dev/project-management/api-endpoint']);
    expect(
      Object.keys(template.findResources('Custom::GalaxyProjectManagementDocumentPolicySeed')),
    ).toHaveLength(1);
  });
});

describe('ProjectManagementStack — ProjectClient config seam (add-project-hierarchy-model 7.2)', () => {
  // design › Configuration (SSM parameter); Security and IAM (SSM config seam,
  // board m-4084); ADR-0045 revision. The project-management stack is the SOLE
  // writer of the parameter, written from its OWN ApiEndpoint output — the
  // component-neutral seam that keeps the ProductOrdering -> ProjectManagement
  // stack reference out of the graph.
  const API_PARAM = '/galaxy/dev/project-management/api-endpoint';

  test('the stack writes the api-endpoint SSM parameter from its own ApiEndpoint output', () => {
    const template = synthProjectManagement();
    const entries = Object.entries(template.findResources('AWS::SSM::Parameter'));
    expect(entries).toHaveLength(1);
    const props = entries[0][1].Properties as {
      Name?: string;
      Type?: string;
      Value?: unknown;
      Tier?: string;
      Tags?: Record<string, string>;
    };
    expect(props.Name).toBe(API_PARAM);
    expect(props.Type).toBe('String');
    // Free-tier standard parameter.
    expect(props.Tier).toBe('Standard');
    // The value is THIS stack's own HTTP API endpoint (Fn::GetAtt on its
    // ApiEndpoint attribute) — never a supplied or request-derived URL.
    const apis = template.findResources('AWS::ApiGatewayV2::Api');
    const apiEntry = Object.entries(apis).find(
      ([, a]) => (a.Properties as { Name?: string }).Name === 'galaxy-dev-project-management',
    );
    expect(apiEntry).toBeDefined();
    expect(props.Value).toEqual({ 'Fn::GetAtt': [apiEntry![0], 'ApiEndpoint'] });
    // Tagged per the delivered convention (CDK renders `Tags` as a map on
    // AWS::SSM::Parameter).
    expect(props.Tags).toMatchObject({
      project: 'galaxy',
      env: 'dev',
      component: 'project-management',
    });
  });

  test('the api-endpoint parameter is the ONLY template-managed SSM parameter', () => {
    const names = Object.values(synthProjectManagement().findResources('AWS::SSM::Parameter')).map(
      (p) => (p.Properties as { Name?: string }).Name,
    );
    expect(names).toEqual([API_PARAM]);
  });
});

describe('ProjectManagementStack — custom resources and outputs (7.2)', () => {
  test('the migrations custom resource is created (Custom::GalaxyProjectManagementMigrations)', () => {
    synthProjectManagement().hasResourceProperties('Custom::GalaxyProjectManagementMigrations', {});
  });

  test('the hub-registration custom resource carries the design callback + query', () => {
    synthProjectManagement().hasResourceProperties('Custom::GalaxyProjectManagementHubRegistration', {
      Callback: 'sqs:project-management',
      Query: 'component=product-ordering',
    });
  });

  test('the stack has no seed custom resource (no role rows to insert)', () => {
    const resources = synthProjectManagement().findResources('Custom::GalaxyProjectManagementSeed');
    expect(resources).toEqual({});
  });

  test('the outputs are ApiEndpoint, DeliveryQueueUrl, CommandQueueUrl, FlowbackQueueUrl and DocumentsBucketName', () => {
    const template = synthProjectManagement().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    // add-project-reporting-and-appointments (design › §8, Migration Plan 4):
    // the command queue URL + the documents bucket name join the #6 outputs.
    // add-appointment-flowback task 8.4: the flowback queue URL joins them.
    expect(keys).toHaveLength(5);
    expect(keys).toContain('ApiEndpoint');
    expect(keys).toContain('DeliveryQueueUrl');
    expect(keys).toContain('CommandQueueUrl');
    expect(keys).toContain('FlowbackQueueUrl');
    expect(keys).toContain('DocumentsBucketName');
  });
});

describe('ProjectManagementStack — flowback queue + consumer + second registration (add-appointment-flowback 8.4)', () => {
  test('the flowback queue and DLQ exist with the hub-derived name and maxReceiveCount 5', () => {
    // The name is the hub's derived `galaxy-eventhub-<consumerId>` for the
    // registration callback `sqs:project-management-flowback`.
    const queues = synthProjectManagement().findResources('AWS::SQS::Queue');
    const flowback = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-project-management-flowback',
    );
    expect(flowback).toBeDefined();
    // Standard queue (not FIFO — no per-order ordering requirement).
    expect((flowback!.Properties as { QueueName?: string }).QueueName).not.toMatch(/\.fifo$/);
    const redrive = (flowback!.Properties as { RedrivePolicy?: { maxReceiveCount: number } })
      .RedrivePolicy;
    expect(redrive).toBeDefined();
    expect(redrive!.maxReceiveCount).toBe(5);
    const dlq = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-project-management-flowback-dlq',
    );
    expect(dlq).toBeDefined();
  });

  test('the flowback queue policy allows SendMessage ONLY from EventBridge (same account, TLS) + SSL-only', () => {
    const docs = queuePolicyDocsForQueue('galaxy-eventhub-project-management-flowback');
    const allow = docs.find(
      (d) => d.includes('sqs:SendMessage') && d.includes('events.amazonaws.com'),
    );
    expect(allow).toBeDefined();
    expect(allow).toContain('aws:SourceAccount');
    expect(allow).toContain('123456789012');
    expect(docs.some((d) => d.includes('"Deny"') && d.includes('aws:SecureTransport'))).toBe(true);
  });

  test('the flowback queue carries NO owner=event-hub tag (the hub never deletes it on unregister)', () => {
    const queues = synthProjectManagement().findResources('AWS::SQS::Queue');
    const flowback = Object.entries(queues).find(
      ([, q]) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-project-management-flowback',
    );
    expect(flowback).toBeDefined();
    const tags = (flowback![1].Properties as { Tags?: Array<{ Key?: string; Value?: string }> })
      .Tags ?? [];
    expect(tags.some((t) => t.Key === 'owner' && t.Value === 'event-hub')).toBe(false);
  });

  test('the ESM consumes the flowback queue with batch 10 and ReportBatchItemFailures', () => {
    const esm = esmForQueue('galaxy-eventhub-project-management-flowback');
    expect(esm.BatchSize).toBe(10);
    expect(esm.FunctionResponseTypes).toContain('ReportBatchItemFailures');
  });

  test('the flowback consumer receives the design env (DSQL + dedupe + the delivered PM publisher identity)', () => {
    const env = envOfHandler('project_management.flowback_consumer.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    // The fail-fast dedupe env (the module raises at load without it).
    expect(env.EVENT_DEDUPE_TABLE_NAME).toBe('galaxy-event-dedupe');
    // The delivered PM publisher identity (reused — the announcements publish
    // through the hub publish boundary with the component's own M2M token).
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('project-management-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_M2M_SECRET_NAME).toBe('galaxy/dev/project-management/m2m-client-secret');
    // DROPPED (the queue path has no JWT/Cedar/idempotency step — D11):
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the flowback consumer role: DSQL + the dedupe table FIVE verbs + scoped secret + consume verbs — NO VP, NO S3, NO SendMessage (D11)', () => {
    const policies = rolePoliciesJson('ProjectFlowbackConsumerFunctionExecutionRole');
    // DSQL connect on the shared cluster (the delivered PM-function grant).
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    // The dedupe table: ALL FIVE verbs (the m-0928 lesson — design › Security
    // and IAM pins the five-verb grant for this consumer).
    for (const verb of [
      'dynamodb:GetItem',
      'dynamodb:PutItem',
      'dynamodb:UpdateItem',
      'dynamodb:ConditionCheckItem',
      'dynamodb:DeleteItem',
    ]) {
      expect(policies).toContain(verb);
    }
    expect(policies).toContain('arn:aws:dynamodb:us-east-2:123456789012:table/galaxy-event-dedupe');
    // The PM publisher-secret scope (confined to the PM secret path).
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/project-management/m2m-client-secret*',
    );
    // NO Cedar/VP grant (D11 — ingestion is system-initiated, no user-level
    // decision; the queue policy is the authorization boundary).
    expect(policies).not.toContain('verifiedpermissions:');
    // NO S3, NO events:PutEvents, NO sqs:SendMessage (the consume grants are
    // ReceiveMessage/DeleteMessage/GetQueueAttributes/ChangeMessageVisibility).
    expect(policies).not.toContain('s3:');
    expect(policies).not.toContain('events:PutEvents');
    expect(policies).not.toContain('sqs:SendMessage');
    expect(policies).toContain('sqs:ReceiveMessage');
    expect(policies).toContain('sqs:DeleteMessage');
  });

  test('the SECOND hub-registration CR carries the flowback callback + query (the delivered one is untouched)', () => {
    // design › Integration › deploy-time listener registration: the second CR
    // reuses the delivered registration function + provider; the delivered
    // product-ordering registration, its queue and its rule are UNTOUCHED (D5).
    synthProjectManagement().hasResourceProperties('Custom::GalaxyProjectManagementHubRegistration', {
      Callback: 'sqs:project-management-flowback',
      Query: 'component=integration-hub',
    });
    // The delivered registration is still present, unchanged.
    synthProjectManagement().hasResourceProperties('Custom::GalaxyProjectManagementHubRegistration', {
      Callback: 'sqs:project-management',
      Query: 'component=product-ordering',
    });
    // Both CRs share the ONE delivered registration function (the design's
    // "same function with a second CR instance" option): exactly one Lambda
    // with the registration handler.
    const registrationIds = functionIdsByHandler([
      'galaxy_project_management_hub_registration.handler.lambda_handler',
    ]);
    expect(registrationIds).toHaveLength(1);
  });

  test('NO new Cedar policy for the flowback registration (the delivered registerHub grant covers it)', () => {
    // design › Security and IAM: the `projectManagementRegisterHub` Cedar
    // grant already covers the registerHub action for this client — the second
    // registration needs NO new policy. The stack now carries the delivered
    // five PLUS the three additive hierarchy policies of
    // add-project-hierarchy-model task 7.1, the six pm-assignment
    // policies of task 11.2, the role-free own-follow-ups permit of task 11.8
    // and the five assign-projects-through-user-groups permits of task 6.2
    // (20 total) — the flowback registration added none.
    const policies = cedarPolicies();
    expect(policies).toHaveLength(20);
    expect(policies.filter((p) => p.statementJson.includes('registerHub'))).toHaveLength(1);
    const registerHub = policies.find((p) => p.name === 'name/projectManagementRegisterHub');
    expect(registerHub).toBeDefined();
    expect(registerHub!.statementJson).toContain('project-management-m2m-id-9012');
    expect(registerHub!.statementJson).toContain('registerHub');
    for (const name of [
      'name/projectManagementReadCollection',
      'name/projectManagementReadAssignedRecord',
      'name/projectManagementManageRecord',
      'name/projectManagementPublishBinding',
    ]) {
      expect(policies.some((p) => p.name === name)).toBe(true);
    }
  });
});

describe('ProjectManagementStack — orchestration consumer queue, evaluator and scheduling defaults (add-four-date-model 5.3, ADR-0039/ADR-0042)', () => {
  const PARAMETER_NAME = '/galaxy/dev/platform/scheduling-defaults';
  const PARAMETER_ARN = `arn:aws:ssm:us-east-2:123456789012:parameter${PARAMETER_NAME}`;
  const ORCH_QUEUE = 'galaxy-eventhub-project-management-orch';
  const EVALUATOR_HANDLER = 'project_management.evaluator.handler';
  const SCHEDULING_PARAMETER_SENTINEL = 'platform/scheduling-defaults';

  /** The statement's actions as an array (CDK renders a single action as a
   * one-element array). */
  function actionsOf(statement: Record<string, unknown>): string[] {
    const action = statement.Action;
    return Array.isArray(action) ? (action as string[]) : [action as string];
  }

  /** The parsed inline policy statements of the role whose logical ID contains
   * the given fragment. */
  function statementsOf(logicalIdFragment: string): Array<Record<string, unknown>> {
    const doc = JSON.parse(rolePoliciesJson(logicalIdFragment)) as {
      Statement: Array<Record<string, unknown>>;
    };
    return doc.Statement;
  }

  /** The ssm:* statements of the role whose logical ID contains the fragment. */
  function ssmStatementsOf(logicalIdFragment: string): Array<Record<string, unknown>> {
    return statementsOf(logicalIdFragment).filter((s) =>
      actionsOf(s).some((a) => a.startsWith('ssm:')),
    );
  }

  /** The scheduling-defaults ssm statement of the role, or undefined. */
  function schedulingSsmStatement(
    logicalIdFragment: string,
  ): Record<string, unknown> | undefined {
    return ssmStatementsOf(logicalIdFragment).find((s) =>
      JSON.stringify(s.Resource).includes(SCHEDULING_PARAMETER_SENTINEL),
    );
  }

  /** The single Lambda with the given handler, as template properties. */
  function functionPropsOfHandler(handler: string): Record<string, unknown> {
    const ids = functionIdsByHandler([handler]);
    expect(ids).toHaveLength(1);
    const functions = synthProjectManagement().findResources('AWS::Lambda::Function');
    return functions[ids[0]].Properties as Record<string, unknown>;
  }

  test('the orchestration consumer queue and DLQ exist (standard, hub-derived name, maxReceiveCount 5, no owner=event-hub tag)', () => {
    const queues = synthProjectManagement().findResources('AWS::SQS::Queue');
    const orchEntry = Object.entries(queues).find(
      ([, q]) => (q.Properties as { QueueName?: string }).QueueName === ORCH_QUEUE,
    );
    expect(orchEntry).toBeDefined();
    const orchProps = orchEntry![1].Properties as {
      QueueName?: string;
      RedrivePolicy?: { maxReceiveCount: number };
      Tags?: Array<{ Key?: string; Value?: string }>;
    };
    // Standard queue (FIFO names end in .fifo — AGENTS.md §2.4).
    expect(orchProps.QueueName).not.toMatch(/\.fifo$/);
    expect(orchProps.RedrivePolicy).toBeDefined();
    expect(orchProps.RedrivePolicy!.maxReceiveCount).toBe(5);
    // The hub derives the name from the `sqs:project-management-orch`
    // callback; the queue carries NO owner=event-hub tag so the hub never
    // deletes it on unregister.
    const tags = orchProps.Tags ?? [];
    expect(tags.some((t) => t.Key === 'owner' && t.Value === 'event-hub')).toBe(false);
    const dlq = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === `${ORCH_QUEUE}-dlq`,
    );
    expect(dlq).toBeDefined();
  });

  test('the orchestration queue policy mirrors the delivered pattern: EventBridge-only SendMessage (aws:SourceAccount, TLS) + TLS-only deny (advisory A-4)', () => {
    const docs = queuePolicyDocsForQueue(ORCH_QUEUE);
    expect(docs.length).toBeGreaterThan(0);
    const statements = docs.flatMap(
      (d) =>
        (JSON.parse(d) as { Statement?: Array<Record<string, unknown>> }).Statement ?? [],
    );
    const allow = statements.find(
      (s) => s.Effect === 'Allow' && JSON.stringify(s.Action).includes('sqs:SendMessage'),
    );
    expect(allow).toBeDefined();
    // No wildcard principal: the only sender is EventBridge in this account.
    expect(allow!.Principal).toEqual({ Service: 'events.amazonaws.com' });
    const conditionJson = JSON.stringify(allow!.Condition);
    expect(conditionJson).toContain('"aws:SourceAccount":"123456789012"');
    expect(conditionJson).toContain('"aws:SecureTransport":"true"');
    // The allow grants SendMessage only (no consume verbs).
    expect(JSON.stringify(allow!.Action)).not.toContain('sqs:ReceiveMessage');
    expect(JSON.stringify(allow!.Action)).not.toContain('sqs:DeleteMessage');
    expect(statements.filter((s) => s.Effect === 'Allow')).toHaveLength(1);
    // TLS-only enforcement: an explicit Deny of any non-TLS request.
    const deny = statements.find(
      (s) =>
        s.Effect === 'Deny' &&
        JSON.stringify(s.Condition).includes('"aws:SecureTransport":"false"'),
    );
    expect(deny).toBeDefined();
    expect(JSON.stringify(deny!.Action)).toContain('sqs:*');
  });

  test('a second ESM on the consumer function consumes the orchestration queue (batch 10, ReportBatchItemFailures)', () => {
    const orchQueueId = queueIdByName(ORCH_QUEUE);
    const esms = synthProjectManagement().findResources('AWS::Lambda::EventSourceMapping');
    const entry = Object.entries(esms).find(
      ([, e]) =>
        JSON.stringify((e.Properties as { EventSourceArn?: unknown }).EventSourceArn).includes(
          orchQueueId,
        ),
    );
    expect(entry).toBeDefined();
    const props = entry![1].Properties as {
      BatchSize?: number;
      FunctionResponseTypes?: string[];
      FunctionName?: unknown;
    };
    expect(props.BatchSize).toBe(10);
    expect(props.FunctionResponseTypes).toContain('ReportBatchItemFailures');
    const consumerId = functionIdsByHandler(['project_management.consumer.handler'])[0];
    expect(JSON.stringify(props.FunctionName)).toContain(consumerId);
  });

  test('a THIRD hub-registration CR registers component=orchestration (reusing the delivered function + provider; delivered registrations untouched)', () => {
    const template = synthProjectManagement();
    template.hasResourceProperties('Custom::GalaxyProjectManagementHubRegistration', {
      Callback: 'sqs:project-management-orch',
      Query: 'component=orchestration',
    });
    // The delivered product-ordering and integration-hub registrations remain.
    template.hasResourceProperties('Custom::GalaxyProjectManagementHubRegistration', {
      Callback: 'sqs:project-management',
      Query: 'component=product-ordering',
    });
    template.hasResourceProperties('Custom::GalaxyProjectManagementHubRegistration', {
      Callback: 'sqs:project-management-flowback',
      Query: 'component=integration-hub',
    });
    const registrations = template.findResources('Custom::GalaxyProjectManagementHubRegistration');
    expect(Object.keys(registrations)).toHaveLength(3);
    // All three CRs share the ONE delivered registration function.
    expect(
      functionIdsByHandler(['galaxy_project_management_hub_registration.handler.lambda_handler']),
    ).toHaveLength(1);
    // The new CR depends on the pre-provisioned queue (the hub verifies its
    // dead-letter policy at registration time).
    const orchQueueId = queueIdByName(ORCH_QUEUE);
    const orchRegistration = Object.entries(registrations).find(
      ([, r]) => (r.Properties as { Callback?: string }).Callback === 'sqs:project-management-orch',
    );
    expect(orchRegistration).toBeDefined();
    expect(JSON.stringify(orchRegistration![1])).toContain(orchQueueId);
  });

  test('the evaluator Lambda is a Python 3.13 arm64 function with timeout 60 s and memory 512 MB', () => {
    const props = functionPropsOfHandler(EVALUATOR_HANDLER);
    expect(props.Timeout).toBe(60);
    expect(props.MemorySize).toBe(512);
    expect(props.Runtime).toBe('python3.13');
    expect(props.Architectures).toEqual(['arm64']);
  });

  test('the evaluator env carries DSQL, the publisher identity and the scheduling-defaults vars — no JWT/Cedar/idempotency/dedupe vars', () => {
    const env = envOfHandler(EVALUATOR_HANDLER);
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('project-management-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.SCHEDULING_DEFAULTS_PARAMETER).toBe(PARAMETER_NAME);
    expect(env.SCHEDULING_DEFAULTS_TTL_SECONDS).toBe('30');
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    expect(env.EVENT_DEDUPE_TABLE_NAME).toBeUndefined();
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the evaluator role is least-privilege: DSQL connect, scoped M2M secret read, exact-ARN ssm:GetParameter — no VP, SQS, idempotency/dedupe table, S3 or direct events', () => {
    const policies = rolePoliciesJson('ProjectManagementEvaluatorFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/project-management/m2m-client-secret',
    );
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('galaxy-idempotency');
    expect(policies).not.toContain('galaxy-event-dedupe');
    expect(policies).not.toContain('events:PutEvents');
    expect(policies).not.toContain('s3:');
    expect(policies).not.toContain('lambda:InvokeFunction');
    const ssm = ssmStatementsOf('ProjectManagementEvaluatorFunctionExecutionRole');
    expect(ssm).toHaveLength(1);
    expect(actionsOf(ssm[0])).toEqual(['ssm:GetParameter']);
    const resource = JSON.stringify(ssm[0].Resource);
    expect(resource).toContain(PARAMETER_ARN);
    expect(resource).not.toContain('*');
    expect(policies).not.toContain('ssm:PutParameter');
    expect(policies).not.toContain('ssm:DeleteParameter');
    expect(policies).not.toContain('ssm:*');
  });

  test('the evaluator is scheduled at rate(5 minutes) targeting the evaluator Lambda only', () => {
    const schedules = Object.values(
      synthProjectManagement().findResources('AWS::Scheduler::Schedule'),
    );
    expect(schedules).toHaveLength(1);
    const props = schedules[0].Properties as {
      ScheduleExpression?: string;
      Target?: { Arn?: unknown };
    };
    expect(String(props.ScheduleExpression)).toContain('rate(5 minutes)');
    const evaluatorId = functionIdsByHandler([EVALUATOR_HANDLER])[0];
    expect(JSON.stringify(props.Target?.Arn)).toContain(evaluatorId);
    // The scheduler target role (SchedulerRoleForTarget-<hash>) invokes ONLY
    // the evaluator (the custom-resource provider roles also hold
    // lambda:InvokeFunction on their own handlers, so select by role id).
    const policies = synthProjectManagement().findResources('AWS::IAM::Policy');
    const schedulerPolicies = Object.entries(policies).filter(([pid]) =>
      pid.includes('SchedulerRoleForTarget'),
    );
    expect(schedulerPolicies).toHaveLength(1);
    const doc = JSON.stringify(
      (schedulerPolicies[0][1].Properties as { PolicyDocument?: unknown }).PolicyDocument,
    );
    expect(doc).toContain('lambda:InvokeFunction');
    expect(doc).toContain(evaluatorId);
    const otherIds = functionIdsByHandler([
      'project_management.router.handler',
      'project_management.consumer.handler',
      'project_management.command_consumer.handler',
      'project_management.flowback_consumer.handler',
    ]);
    for (const other of otherIds) {
      expect(doc).not.toContain(other);
    }
  });

  test('the API, consumer and evaluator roles grant exact-ARN ssm:GetParameter on the scheduling defaults only; env carries the parameter and TTL', () => {
    // API role: document-policy + scheduling-defaults (two read-only statements).
    expect(ssmStatementsOf('ProjectManagementApiFunctionExecutionRole')).toHaveLength(2);
    for (const fragment of [
      'ProjectManagementApiFunctionExecutionRole',
      'ProjectManagementConsumerFunctionExecutionRole',
      'ProjectManagementEvaluatorFunctionExecutionRole',
    ]) {
      const stmt = schedulingSsmStatement(fragment);
      expect(stmt).toBeDefined();
      expect(actionsOf(stmt!)).toEqual(['ssm:GetParameter']);
      const resource = JSON.stringify(stmt!.Resource);
      expect(resource).toContain(PARAMETER_ARN);
      expect(resource).not.toContain('*');
      const policies = rolePoliciesJson(fragment);
      expect(policies).not.toContain('ssm:PutParameter');
      expect(policies).not.toContain('ssm:DeleteParameter');
      expect(policies).not.toContain('ssm:*');
    }
    // Consumer + evaluator hold exactly the one ssm statement each.
    expect(ssmStatementsOf('ProjectManagementConsumerFunctionExecutionRole')).toHaveLength(1);
    expect(ssmStatementsOf('ProjectManagementEvaluatorFunctionExecutionRole')).toHaveLength(1);
    for (const handler of [
      'project_management.router.handler',
      'project_management.consumer.handler',
      EVALUATOR_HANDLER,
    ]) {
      const env = envOfHandler(handler);
      expect(env.SCHEDULING_DEFAULTS_PARAMETER).toBe(PARAMETER_NAME);
      expect(env.SCHEDULING_DEFAULTS_TTL_SECONDS).toBe('30');
    }
    // No role in this stack writes or deletes the scheduling-defaults
    // parameter (the seed CR lives in the orchestration stack; advisory A-2).
    // The document-policy seed CR keeps its own Get/Put/Delete on that
    // parameter only.
    for (const doc of iamPolicyDocuments()) {
      const parsed = JSON.parse(doc) as { Statement?: Array<Record<string, unknown>> };
      for (const stmt of parsed.Statement ?? []) {
        const acts = actionsOf(stmt);
        const resource = JSON.stringify(stmt.Resource);
        if (acts.includes('ssm:PutParameter') || acts.includes('ssm:DeleteParameter')) {
          expect(resource).not.toContain(PARAMETER_ARN);
        }
        expect(resource).not.toContain('parameter/*');
        expect(resource).not.toContain('arn:aws:ssm:us-east-2:123456789012:parameter*');
      }
    }
  });

  test('budgets: us-east-2 only, no VPC/NAT, no hourly-charged resource, required tags on every Lambda', () => {
    const template = synthProjectManagement();
    const json = JSON.stringify(template.toJSON());
    // us-east-2 only: no ARN in the stack names another Region.
    expect(json).not.toMatch(/:(us-east-1|us-west-\d|eu-[a-z]+-\d|ap-[a-z]+-\d|sa-[a-z]+-\d):/);
    expect(PARAMETER_ARN).toContain('arn:aws:ssm:us-east-2:123456789012:parameter');
    // No VPC, NAT or any VPC-bound resource (AGENTS.md §7).
    for (const type of [
      'AWS::EC2::VPC',
      'AWS::EC2::Subnet',
      'AWS::EC2::NatGateway',
      'AWS::EC2::InternetGateway',
      'AWS::EC2::VPCEndpoint',
      'AWS::EC2::Instance',
    ]) {
      expect(template.findResources(type)).toEqual({});
    }
    // No hourly-charged resource: only serverless, usage-based services.
    const resources = template.toJSON().Resources as Record<string, { Type?: string }>;
    const hourly = Object.values(resources)
      .map((r) => r.Type ?? '')
      .filter((type) =>
        /^AWS::(EC2::(Instance|NatGateway|VPC|Subnet|TransitGateway|VPN|InternetGateway|AutoScaling|LaunchTemplate)|RDS::|ElastiCache::|ECS::|EKS::|MSK::|Kinesis::|AmazonMQ::|OpenSearchService::|Redshift::|Glue::|EMR::|FSx::|EFS::)/.test(
          type,
        ),
      );
    expect(hourly).toEqual([]);
    // Tags: every Galaxy Lambda carries project=galaxy, env=dev,
    // component=project-management (AGENTS.md §7). The CDK S3 autoDeleteObjects
    // helper is an aws-cdk-lib internal that does not inherit stack tags.
    const functions = template.findResources('AWS::Lambda::Function');
    for (const [id, fn] of Object.entries(functions)) {
      if (id.includes('CustomS3AutoDeleteObjectsCustomResourceProviderHandler')) continue;
      const tags = (fn.Properties as { Tags?: Array<{ Key?: string; Value?: string }> }).Tags ?? [];
      expect(tags).toEqual(
        expect.arrayContaining([
          { Key: 'project', Value: 'galaxy' },
          { Key: 'env', Value: 'dev' },
          { Key: 'component', Value: 'project-management' },
        ]),
      );
    }
    // The orchestration queue + DLQ carry the required tags too.
    const queues = template.findResources('AWS::SQS::Queue');
    for (const q of Object.values(queues)) {
      const name = (q.Properties as { QueueName?: string }).QueueName ?? '';
      if (name !== ORCH_QUEUE && name !== `${ORCH_QUEUE}-dlq`) continue;
      const tags = (q.Properties as { Tags?: Array<{ Key?: string; Value?: string }> }).Tags ?? [];
      expect(tags).toEqual(
        expect.arrayContaining([
          { Key: 'project', Value: 'galaxy' },
          { Key: 'env', Value: 'dev' },
          { Key: 'component', Value: 'project-management' },
        ]),
      );
    }
  });
});