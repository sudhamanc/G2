import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { IdentityAccessStack } from '../lib/identity-access-stack';
import { IdentityStack } from '../lib/identity-stack';
import { PortalEventsStack } from '../lib/portal-events-stack';
import { ProjectManagementStack } from '../lib/project-management-stack';

/**
 * Configuration-discipline stack test (add-pm-assignment-and-checklists task
 * 11.6; design › Configuration; Security and IAM; Migration Plan).
 *
 * The change's infrastructure additions are data-only on the delivered stacks
 * (task 11.1: two Cognito groups; task 11.2/11.8: Cedar schema entries and
 * policies in the existing Verified Permissions store; migrations applied by
 * the delivered migration custom resources) plus the one new stack from task
 * 11.4/11.5 (`Galaxy-dev-PortalEvents`: AppSync Events API, bridge consumer
 * queue + DLQ, the publish-side API key secret, the portal bridge Lambda and
 * the TM-1 subscription authorizer Lambda).
 *
 * This suite pins the configuration discipline:
 *  - the delivered routers (ProjectManagement and IdentityAccess stacks, and
 *    the Identity stack's seed/migration functions) gain no new queues,
 *    schedulers, SSM parameters, secrets, feature flags or environment
 *    variables; their handler sets, queue names, schedule expressions, SSM
 *    parameter names, secret names and per-handler env key sets are the
 *    delivered ones;
 *  - the only new Lambda functions in the change are the TM-1 subscription
 *    authorizer (11.5) and the portal bridge (11.4) in PortalEvents (the
 *    hub-registration function there reuses the delivered asset);
 *  - rules and templates are DSQL data (migrations through the delivered CR),
 *    roles are Cognito groups and Verified Permissions data — no new IAM user
 *    or policy store.
 *
 * The 2026-12-29 merge with origin/main added unrelated main stacks (for
 * example Galaxy-dev-WebHosting); this suite never asserts their absence.
 */

type JsonObject = Record<string, unknown>;

// Dummy stack inputs matching the sibling stack tests; values are literals and
// do not affect resource shapes or env key names.
const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const HUB_API_URL = 'https://hub-api.example.com';
const PRODUCT_ORDERING_API_URL = 'https://product-ordering-api.example.com';
const PARTY_ACCOUNT_API_URL = 'https://party-account-api.example.com';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';
const DSQL_CLUSTER_ENDPOINT = 'cluster-endpoint.example';
const DSQL_CLUSTER_ARN = 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123';
const POLICY_STORE_ID = 'policy-store-id-1234';
const POLICY_STORE_ARN =
  'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234';
const USER_POOL_ID = 'user-pool-id-1234';
const USER_POOL_ARN = 'arn:aws:cognito-idp:us-east-2:123456789012:userpool/user-pool-id-1234';
const WEB_CLIENT_ID = 'web-client-id-1234';
const M2M_CLIENT_ID = 'project-management-m2m-id-9012';
const NOTIFICATIONS_M2M_CLIENT_ID = 'notifications-m2m-id-4321';
const PRODUCT_ORDERING_M2M_CLIENT_ID = 'product-ordering-m2m-id-5678';

/**
 * The only new authored Lambda handlers this change introduces: the TM-1
 * subscription authorizer (task 11.5) and the portal bridge (task 11.4),
 * both in the Galaxy-dev-PortalEvents stack. (The hub-registration function in
 * that stack reuses the delivered `project-management-hub-registration` asset
 * and handler, which already runs in the ProjectManagement stack.)
 *
 * TDD note: the first run of this invariant test used the pre-11.4 expectation
 * (the authorizer only), failed on the synthesized PortalEvents template with
 * the 11.4 bridge reported as an unexpected new handler, and the expectation
 * was then corrected to both adjudicated functions. See the task 11.6 handoff
 * `tdd` entry.
 */
const EXPECTED_PORTAL_NEW_HANDLERS = [
  'galaxy_portal_events_authorizer.handler.lambda_handler',
  'galaxy_portal_events_bridge.handler.lambda_handler',
];

const DELIVERED_PM_HANDLERS = [
  'galaxy_project_management_migrations.handler.lambda_handler',
  'galaxy_project_management_hub_registration.handler.lambda_handler',
  'galaxy_project_management_document_policy_seed.handler.lambda_handler',
  'project_management.router.handler',
  'project_management.consumer.handler',
  'project_management.command_consumer.handler',
  'project_management.flowback_consumer.handler',
  'project_management.evaluator.handler',
].sort();

const DELIVERED_IDENTITY_HANDLERS = [
  'galaxy_m2m_provisioner.handler.lambda_handler',
  'galaxy_migrations.handler.lambda_handler',
  'galaxy_seed.handler.lambda_handler',
  'galaxy_order_operations_seed.handler.lambda_handler',
].sort();

const DELIVERED_IDENTITY_ACCESS_HANDLERS = ['identity_access.router.handler'];

const PORTAL_APP_HANDLERS = [
  'galaxy_portal_events_authorizer.handler.lambda_handler',
  'galaxy_portal_events_bridge.handler.lambda_handler',
  'galaxy_project_management_hub_registration.handler.lambda_handler',
].sort();

/** Delivered per-handler env key sets (no new env var is allowed anywhere on
 * the delivered stacks). Values are asserted by the sibling stack tests; here
 * only the key sets are pinned because task 11.6's invariant is "no new
 * environment variables". */
const DELIVERED_ENV_KEYS: Record<string, string[]> = {
  // ProjectManagement stack (8 delivered application functions).
  'galaxy_project_management_migrations.handler.lambda_handler': [
    'GALAXY_DSQL_HOST',
    'GALAXY_DSQL_REGION',
    'GALAXY_DSQL_USER',
    'POWERTOOLS_METRICS_NAMESPACE',
  ],
  'galaxy_project_management_hub_registration.handler.lambda_handler': [
    'GALAXY_AUTH_TOKEN_ENDPOINT',
    'GALAXY_HUB_API_URL',
    'GALAXY_M2M_CLIENT_ID',
    'GALAXY_M2M_SECRET_NAME',
    'POWERTOOLS_METRICS_NAMESPACE',
  ],
  'galaxy_project_management_document_policy_seed.handler.lambda_handler': [
    'DOCUMENT_POLICY_DEFAULT',
    'DOCUMENT_POLICY_PARAMETER',
    'POWERTOOLS_METRICS_NAMESPACE',
  ],
  'project_management.router.handler': [
    'DOCUMENTS_BUCKET_NAME',
    'GALAXY_AUTH_AUDIENCE',
    'GALAXY_AUTH_ISSUER',
    'GALAXY_AUTH_JWKS_URL',
    'GALAXY_AUTH_TOKEN_ENDPOINT',
    'GALAXY_DSQL_HOST',
    'GALAXY_DSQL_REGION',
    'GALAXY_DSQL_USER',
    'GALAXY_HUB_PUBLISH_URL',
    'GALAXY_M2M_CLIENT_ID',
    'GALAXY_VP_POLICY_STORE_ID',
    'IDEMPOTENCY_TABLE_NAME',
    'POWERTOOLS_METRICS_NAMESPACE',
    'PRODUCT_ORDERING_BASE_URL',
    'REPORT_DOWNLOAD_TTL_SECONDS',
    'SCHEDULING_DEFAULTS_PARAMETER',
    'SCHEDULING_DEFAULTS_TTL_SECONDS',
  ],
  'project_management.consumer.handler': [
    'EVENT_DEDUPE_TABLE_NAME',
    'GALAXY_AUTH_TOKEN_ENDPOINT',
    'GALAXY_DSQL_HOST',
    'GALAXY_DSQL_REGION',
    'GALAXY_DSQL_USER',
    'GALAXY_HUB_PUBLISH_URL',
    'GALAXY_M2M_CLIENT_ID',
    'PARTY_ACCOUNT_BASE_URL',
    'POWERTOOLS_METRICS_NAMESPACE',
    'PRODUCT_ORDERING_BASE_URL',
    'SCHEDULING_DEFAULTS_PARAMETER',
    'SCHEDULING_DEFAULTS_TTL_SECONDS',
  ],
  'project_management.command_consumer.handler': [
    'COMMAND_QUEUE_URL',
    'GALAXY_AUTH_TOKEN_ENDPOINT',
    'GALAXY_DSQL_HOST',
    'GALAXY_DSQL_REGION',
    'GALAXY_DSQL_USER',
    'GALAXY_HUB_PUBLISH_URL',
    'GALAXY_M2M_CLIENT_ID',
    'GALAXY_VP_POLICY_STORE_ID',
    'IDEMPOTENCY_TABLE_NAME',
    'POWERTOOLS_METRICS_NAMESPACE',
  ],
  'project_management.flowback_consumer.handler': [
    'EVENT_DEDUPE_TABLE_NAME',
    'GALAXY_AUTH_TOKEN_ENDPOINT',
    'GALAXY_DSQL_HOST',
    'GALAXY_DSQL_REGION',
    'GALAXY_DSQL_USER',
    'GALAXY_HUB_PUBLISH_URL',
    'GALAXY_M2M_CLIENT_ID',
    'GALAXY_M2M_SECRET_NAME',
    'POWERTOOLS_METRICS_NAMESPACE',
  ],
  'project_management.evaluator.handler': [
    'GALAXY_AUTH_TOKEN_ENDPOINT',
    'GALAXY_DSQL_HOST',
    'GALAXY_DSQL_REGION',
    'GALAXY_DSQL_USER',
    'GALAXY_HUB_PUBLISH_URL',
    'GALAXY_M2M_CLIENT_ID',
    'POWERTOOLS_METRICS_NAMESPACE',
    'SCHEDULING_DEFAULTS_PARAMETER',
    'SCHEDULING_DEFAULTS_TTL_SECONDS',
  ],
  // Identity stack (4 delivered application functions).
  'galaxy_m2m_provisioner.handler.lambda_handler': ['POWERTOOLS_METRICS_NAMESPACE'],
  'galaxy_migrations.handler.lambda_handler': [
    'GALAXY_DSQL_HOST',
    'GALAXY_DSQL_REGION',
    'GALAXY_DSQL_USER',
    'POWERTOOLS_METRICS_NAMESPACE',
  ],
  'galaxy_seed.handler.lambda_handler': [
    'GALAXY_DSQL_HOST',
    'GALAXY_DSQL_REGION',
    'GALAXY_DSQL_USER',
    'POWERTOOLS_METRICS_NAMESPACE',
  ],
  'galaxy_order_operations_seed.handler.lambda_handler': [
    'GALAXY_DSQL_HOST',
    'GALAXY_DSQL_REGION',
    'GALAXY_DSQL_USER',
    'POWERTOOLS_METRICS_NAMESPACE',
  ],
  // IdentityAccess stack (the delivered identity-access router).
  'identity_access.router.handler': [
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
  ],
  // PortalEvents stack (11.4/11.5).
  'galaxy_portal_events_authorizer.handler.lambda_handler': [
    'GALAXY_AUTH_AUDIENCE',
    'GALAXY_AUTH_ISSUER',
    'GALAXY_AUTH_JWKS_URL',
    'GALAXY_DSQL_HOST',
    'GALAXY_DSQL_REGION',
    'GALAXY_DSQL_USER',
    'POWERTOOLS_METRICS_NAMESPACE',
  ],
  'galaxy_portal_events_bridge.handler.lambda_handler': [
    'GALAXY_APPSYNC_EVENTS_API_KEY_SECRET',
    'GALAXY_APPSYNC_EVENTS_ENDPOINT',
  ],
};

let projectManagementTemplate: Template;
let identityTemplate: Template;
let identityAccessTemplate: Template;
let portalEventsTemplate: Template;

function synthApp(prefix: string): cdk.App {
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), prefix)),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  return app;
}

function synthProjectManagement(): Template {
  const app = synthApp('galaxy-pm-config-test-');
  const stack = new ProjectManagementStack(app, 'Galaxy-dev-ProjectManagement', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: DSQL_CLUSTER_ENDPOINT,
    dsqlClusterArn: DSQL_CLUSTER_ARN,
    idempotencyTableName: 'galaxy-idempotency',
    dedupeTableName: 'galaxy-event-dedupe',
    policyStoreId: POLICY_STORE_ID,
    policyStoreArn: POLICY_STORE_ARN,
    userPoolId: USER_POOL_ID,
    webClientClientId: WEB_CLIENT_ID,
    hubPublishUrl: HUB_PUBLISH_URL,
    hubApiUrl: HUB_API_URL,
    productOrderingApiUrl: PRODUCT_ORDERING_API_URL,
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    partyAccountApiUrl: PARTY_ACCOUNT_API_URL,
    m2mClientId: M2M_CLIENT_ID,
    notificationsM2mClientId: NOTIFICATIONS_M2M_CLIENT_ID,
    productOrderingM2mClientId: PRODUCT_ORDERING_M2M_CLIENT_ID,
  });
  return Template.fromStack(stack);
}

function synthIdentity(): Template {
  const app = synthApp('galaxy-identity-config-test-');
  const stack = new IdentityStack(app, 'Galaxy-dev-Identity', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: DSQL_CLUSTER_ENDPOINT,
    dsqlClusterArn: DSQL_CLUSTER_ARN,
    idempotencyTableName: 'galaxy-idempotency',
  });
  return Template.fromStack(stack);
}

function synthIdentityAccess(): Template {
  const app = synthApp('galaxy-identity-access-config-test-');
  const stack = new IdentityAccessStack(app, 'Galaxy-dev-IdentityAccess', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: DSQL_CLUSTER_ENDPOINT,
    dsqlClusterArn: DSQL_CLUSTER_ARN,
    idempotencyTableName: 'galaxy-idempotency',
    policyStoreId: POLICY_STORE_ID,
    policyStoreArn: POLICY_STORE_ARN,
    userPoolId: USER_POOL_ID,
    userPoolArn: USER_POOL_ARN,
    webClientClientId: WEB_CLIENT_ID,
    m2mClientId: 'identity-m2m-client-id-5678',
    notificationsM2mClientId: NOTIFICATIONS_M2M_CLIENT_ID,
  });
  return Template.fromStack(stack);
}

function synthPortalEvents(): Template {
  const app = synthApp('galaxy-portal-events-config-test-');
  const stack = new PortalEventsStack(app, 'Galaxy-dev-PortalEvents', {
    env: { account: '123456789012', region: 'us-east-2' },
    hubApiUrl: HUB_API_URL,
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    m2mClientId: M2M_CLIENT_ID,
    dsqlClusterEndpoint: DSQL_CLUSTER_ENDPOINT,
    dsqlClusterArn: DSQL_CLUSTER_ARN,
    userPoolId: USER_POOL_ID,
    webClientClientId: WEB_CLIENT_ID,
  });
  return Template.fromStack(stack);
}

// The four stacks bundle Python Lambdas with uv; a cold cache can be slow, so
// the one-time synthesis gets a generous timeout.
beforeAll(() => {
  projectManagementTemplate = synthProjectManagement();
  identityTemplate = synthIdentity();
  identityAccessTemplate = synthIdentityAccess();
  portalEventsTemplate = synthPortalEvents();
}, 900_000);

function resourcesOf(template: Template, type: string): Record<string, JsonObject> {
  return template.findResources(type) as Record<string, JsonObject>;
}

/** CDK custom-resource provider framework Lambdas (not Galaxy-authored). */
const FRAMEWORK_HANDLERS = new Set(['framework.onEvent', 'index.handler']);

/** Application (non-framework) Lambda functions: [handler, env variables]. */
function appFunctions(template: Template): Array<[string, JsonObject]> {
  const out: Array<[string, JsonObject]> = [];
  for (const fn of Object.values(resourcesOf(template, 'AWS::Lambda::Function'))) {
    const props = fn.Properties as JsonObject;
    const handler = String(props.Handler ?? '');
    if (FRAMEWORK_HANDLERS.has(handler)) continue;
    const env =
      ((props.Environment as JsonObject | undefined)?.Variables as JsonObject | undefined) ?? {};
    out.push([handler, env]);
  }
  return out;
}

function handlerSet(template: Template): string[] {
  return appFunctions(template)
    .map(([handler]) => handler)
    .sort();
}

function envKeysOfHandler(template: Template, handler: string): string[] {
  const matches = appFunctions(template).filter(([h]) => h === handler);
  expect(matches).toHaveLength(1);
  return Object.keys(matches[0][1]).sort();
}

function allEnvKeys(template: Template): string[] {
  const keys = new Set<string>();
  for (const [, env] of appFunctions(template)) {
    for (const key of Object.keys(env)) keys.add(key);
  }
  return [...keys].sort();
}

function queueNames(template: Template): string[] {
  return Object.values(resourcesOf(template, 'AWS::SQS::Queue'))
    .map((q) => String((q.Properties as JsonObject).QueueName ?? ''))
    .sort();
}

function scheduleExpressions(template: Template): string[] {
  return Object.values(resourcesOf(template, 'AWS::Scheduler::Schedule'))
    .map((s) => String((s.Properties as JsonObject).ScheduleExpression ?? ''))
    .sort();
}

function ssmParameterNames(template: Template): string[] {
  return Object.values(resourcesOf(template, 'AWS::SSM::Parameter'))
    .map((p) => String((p.Properties as JsonObject).Name ?? ''))
    .sort();
}

function secretNames(template: Template): string[] {
  return Object.values(resourcesOf(template, 'AWS::SecretsManager::Secret'))
    .map((s) => String((s.Properties as JsonObject).Name ?? ''))
    .sort();
}

function resourceTypes(template: Template): Set<string> {
  const types = new Set<string>();
  for (const resource of Object.values(resourcesOf(template, 'AWS::CDK::Metadata'))) {
    void resource;
  }
  const json = template.toJSON() as { Resources?: Record<string, { Type?: string }> };
  for (const resource of Object.values(json.Resources ?? {})) {
    if (resource.Type) types.add(resource.Type);
  }
  return types;
}

describe('Stack declarations — the only new stack is Galaxy-dev-PortalEvents (11.4/11.5)', () => {
  const entry = fs.readFileSync(path.join(__dirname, '..', 'bin', 'galaxy.ts'), 'utf8');
  const names = [...entry.matchAll(/new\s+[A-Za-z0-9]+Stack\(app,\s*'([^']+)'/g)].map(
    (match) => match[1],
  );

  test('PortalEvents is declared once and no stack is named for assignment/checklist/template configuration', () => {
    expect(names.filter((name) => /PortalEvents/i.test(name))).toEqual([
      'Galaxy-dev-PortalEvents',
    ]);
    expect(names.filter((name) => /assignment|checklist|rules?|template/i.test(name))).toHaveLength(
      0,
    );
    expect(entry.match(/new PortalEventsStack\(/g) ?? []).toHaveLength(1);
    // PortalEvents consumes only the delivered Foundation / Identity / EventHub /
    // ComponentIdentities outputs (no new upstream stack).
    for (const upstream of [
      'Galaxy-dev-Foundation',
      'Galaxy-dev-Identity',
      'Galaxy-dev-EventHub',
      'Galaxy-dev-ComponentIdentities',
      'Galaxy-dev-ProjectManagement',
    ]) {
      expect(names).toContain(upstream);
    }
  });
});

describe('Delivered routers — no new queues, schedulers, SSM parameters, secrets or env vars', () => {
  test('ProjectManagement keeps its delivered 8 queues, one evaluator schedule and one SSM parameter', () => {
    // The eight delivered queues: delivery, command, flowback and
    // orchestration pairs, each with its DLQ. This change adds none.
    expect(queueNames(projectManagementTemplate)).toEqual([
      'galaxy-eventhub-project-management',
      'galaxy-eventhub-project-management-dlq',
      'galaxy-eventhub-project-management-flowback',
      'galaxy-eventhub-project-management-flowback-dlq',
      'galaxy-eventhub-project-management-orch',
      'galaxy-eventhub-project-management-orch-dlq',
      'project-management-commands',
      'project-management-commands-dlq',
    ]);
    // One delivered scheduler: the add-four-date-model evaluator (rate 5 min).
    expect(scheduleExpressions(projectManagementTemplate)).toEqual(['rate(5 minutes)']);
    expect(Object.keys(resourcesOf(projectManagementTemplate, 'AWS::Scheduler::Schedule'))).toHaveLength(
      1,
    );
    // One template-managed SSM parameter: the delivered add-project-hierarchy-model
    // api-endpoint seam. The document-policy parameter is a create-once seed CR
    // (Custom::GalaxyProjectManagementDocumentPolicySeed), not an SSM resource.
    expect(ssmParameterNames(projectManagementTemplate)).toEqual([
      '/galaxy/dev/project-management/api-endpoint',
    ]);
    expect(secretNames(projectManagementTemplate)).toEqual([]);
    expect(Object.keys(resourcesOf(projectManagementTemplate, 'AWS::DynamoDB::Table'))).toHaveLength(
      0,
    );
    expect(Object.keys(resourcesOf(projectManagementTemplate, 'AWS::IAM::User'))).toHaveLength(0);
    expect(Object.keys(resourcesOf(projectManagementTemplate, 'AWS::Events::Rule'))).toHaveLength(0);
  });

  test('Identity and IdentityAccess carry no queue, scheduler, SSM parameter, secret, table or IAM user', () => {
    for (const template of [identityTemplate, identityAccessTemplate]) {
      expect(Object.keys(resourcesOf(template, 'AWS::SQS::Queue'))).toHaveLength(0);
      expect(Object.keys(resourcesOf(template, 'AWS::Scheduler::Schedule'))).toHaveLength(0);
      expect(Object.keys(resourcesOf(template, 'AWS::SSM::Parameter'))).toHaveLength(0);
      expect(Object.keys(resourcesOf(template, 'AWS::SecretsManager::Secret'))).toHaveLength(0);
      expect(Object.keys(resourcesOf(template, 'AWS::DynamoDB::Table'))).toHaveLength(0);
      expect(Object.keys(resourcesOf(template, 'AWS::IAM::User'))).toHaveLength(0);
    }
  });

  test('the ProjectManagement router env key set is exactly the delivered set', () => {
    expect(envKeysOfHandler(projectManagementTemplate, 'project_management.router.handler')).toEqual(
      [
        'DOCUMENTS_BUCKET_NAME',
        'GALAXY_AUTH_AUDIENCE',
        'GALAXY_AUTH_ISSUER',
        'GALAXY_AUTH_JWKS_URL',
        'GALAXY_AUTH_TOKEN_ENDPOINT',
        'GALAXY_DSQL_HOST',
        'GALAXY_DSQL_REGION',
        'GALAXY_DSQL_USER',
        'GALAXY_HUB_PUBLISH_URL',
        'GALAXY_M2M_CLIENT_ID',
        'GALAXY_VP_POLICY_STORE_ID',
        'IDEMPOTENCY_TABLE_NAME',
        'POWERTOOLS_METRICS_NAMESPACE',
        'PRODUCT_ORDERING_BASE_URL',
        'REPORT_DOWNLOAD_TTL_SECONDS',
        'SCHEDULING_DEFAULTS_PARAMETER',
        'SCHEDULING_DEFAULTS_TTL_SECONDS',
      ],
    );
  });

  test('the IdentityAccess router env key set is exactly the delivered set', () => {
    expect(envKeysOfHandler(identityAccessTemplate, 'identity_access.router.handler')).toEqual([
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
    ]);
  });

  test('every delivered stack Lambda keeps its exact delivered handler set and env key set', () => {
    expect(handlerSet(projectManagementTemplate)).toEqual([...DELIVERED_PM_HANDLERS].sort());
    expect(handlerSet(identityTemplate)).toEqual([...DELIVERED_IDENTITY_HANDLERS].sort());
    expect(handlerSet(identityAccessTemplate)).toEqual([
      ...DELIVERED_IDENTITY_ACCESS_HANDLERS,
    ].sort());

    const checks: Array<[Template, string[]]> = [
      [projectManagementTemplate, DELIVERED_PM_HANDLERS],
      [identityTemplate, DELIVERED_IDENTITY_HANDLERS],
      [identityAccessTemplate, DELIVERED_IDENTITY_ACCESS_HANDLERS],
    ];
    for (const [template, handlers] of checks) {
      for (const handler of handlers) {
        expect(envKeysOfHandler(template, handler)).toEqual([...DELIVERED_ENV_KEYS[handler]].sort());
      }
    }
  });
});

describe('PortalEvents (11.4/11.5) — the only new functions are the authorizer and the bridge', () => {
  test('the only new Lambda handlers across the four stacks are the TM-1 authorizer (11.5) and the portal bridge (11.4)', () => {
    const deliveredHandlers = new Set([
      ...handlerSet(projectManagementTemplate),
      ...handlerSet(identityTemplate),
      ...handlerSet(identityAccessTemplate),
    ]);
    const newHandlers = handlerSet(portalEventsTemplate).filter((h) => !deliveredHandlers.has(h));
    expect(newHandlers).toEqual(EXPECTED_PORTAL_NEW_HANDLERS);
    // The hub-registration handler in PortalEvents is the delivered reused
    // asset (it already runs in the ProjectManagement stack), never a new one.
    expect(
      deliveredHandlers.has('galaxy_project_management_hub_registration.handler.lambda_handler'),
    ).toBe(true);
    // None of the delivered stacks gains either new handler.
    for (const handler of EXPECTED_PORTAL_NEW_HANDLERS) {
      expect(deliveredHandlers.has(handler)).toBe(false);
    }
    for (const template of [projectManagementTemplate, identityTemplate, identityAccessTemplate]) {
      for (const handler of EXPECTED_PORTAL_NEW_HANDLERS) {
        expect(handlerSet(template)).not.toContain(handler);
      }
    }
  });

  test('PortalEvents declares exactly the bridge, the authorizer and the reused hub-registration function', () => {
    expect(handlerSet(portalEventsTemplate)).toEqual([...PORTAL_APP_HANDLERS].sort());
    // Three application functions + one CDK custom-resource provider framework
    // function = four Lambdas, nothing else.
    expect(Object.keys(resourcesOf(portalEventsTemplate, 'AWS::Lambda::Function'))).toHaveLength(4);
    // The hub-registration function reuses the delivered asset: same handler and
    // env key set as the delivered ProjectManagement hub-registration function.
    expect(
      envKeysOfHandler(
        portalEventsTemplate,
        'galaxy_project_management_hub_registration.handler.lambda_handler',
      ),
    ).toEqual(
      envKeysOfHandler(
        projectManagementTemplate,
        'galaxy_project_management_hub_registration.handler.lambda_handler',
      ),
    );
  });

  test('PortalEvents carries only the expected 11.4/11.5 surface: one bridge queue pair, one publish-key secret, no scheduler/SSM/flag', () => {
    expect(queueNames(portalEventsTemplate)).toEqual([
      'galaxy-eventhub-portal-events',
      'galaxy-eventhub-portal-events-dlq',
    ]);
    expect(Object.keys(resourcesOf(portalEventsTemplate, 'AWS::Scheduler::Schedule'))).toHaveLength(
      0,
    );
    expect(Object.keys(resourcesOf(portalEventsTemplate, 'AWS::SSM::Parameter'))).toHaveLength(0);
    expect(secretNames(portalEventsTemplate)).toEqual(['galaxy/dev/appsync/events-api-key']);
    expect(Object.keys(resourcesOf(portalEventsTemplate, 'AWS::AppSync::Api'))).toHaveLength(1);
    expect(Object.keys(resourcesOf(portalEventsTemplate, 'AWS::AppSync::ApiKey'))).toHaveLength(1);
    expect(
      Object.keys(resourcesOf(portalEventsTemplate, 'AWS::AppSync::ChannelNamespace')),
    ).toHaveLength(2);
    expect(
      Object.keys(resourcesOf(portalEventsTemplate, 'AWS::Lambda::EventSourceMapping')),
    ).toHaveLength(1);
    expect(Object.keys(resourcesOf(portalEventsTemplate, 'AWS::DynamoDB::Table'))).toHaveLength(0);
    expect(Object.keys(resourcesOf(portalEventsTemplate, 'AWS::IAM::User'))).toHaveLength(0);
  });

  test('PortalEvents function env key sets are the minimal expected sets', () => {
    expect(
      envKeysOfHandler(portalEventsTemplate, 'galaxy_portal_events_authorizer.handler.lambda_handler'),
    ).toEqual([...DELIVERED_ENV_KEYS['galaxy_portal_events_authorizer.handler.lambda_handler']].sort());
    expect(
      envKeysOfHandler(portalEventsTemplate, 'galaxy_portal_events_bridge.handler.lambda_handler'),
    ).toEqual([...DELIVERED_ENV_KEYS['galaxy_portal_events_bridge.handler.lambda_handler']].sort());
    expect(
      envKeysOfHandler(
        portalEventsTemplate,
        'galaxy_project_management_hub_registration.handler.lambda_handler',
      ),
    ).toEqual(
      [...DELIVERED_ENV_KEYS['galaxy_project_management_hub_registration.handler.lambda_handler']].sort(),
    );
  });
});

describe('No feature flags anywhere in the change', () => {
  test('no Lambda env variable in the four stacks looks like a feature flag or toggle', () => {
    const flagLike: string[] = [];
    for (const template of [
      projectManagementTemplate,
      identityTemplate,
      identityAccessTemplate,
      portalEventsTemplate,
    ]) {
      const keys = allEnvKeys(template);
      expect(keys).not.toContain('GALAXY_POLICY_FORCE_FAIL');
      for (const key of keys) {
        if (/flag|feature|enable|toggle/i.test(key)) flagLike.push(key);
      }
    }
    expect(flagLike).toEqual([]);
  });

  test('the four stack sources declare no feature-flag wiring', () => {
    for (const file of [
      'project-management-stack.ts',
      'identity-stack.ts',
      'identity-access-stack.ts',
      'portal-events-stack.ts',
    ]) {
      const source = fs.readFileSync(path.join(__dirname, '..', 'lib', file), 'utf8');
      expect(source).not.toMatch(/FEATURE_FLAG|featureFlag|GALAXY_FEATURE_|ENABLE_FEATURE/i);
    }
  });
});

describe('Rules/templates are DSQL data; roles are Cognito/VP data', () => {
  test('Identity seeds exactly the two new role groups (11.1) beside the delivered set — no IAM user', () => {
    const groups = Object.values(resourcesOf(identityTemplate, 'AWS::Cognito::UserPoolGroup'))
      .map((group) => String((group.Properties as JsonObject).GroupName ?? ''))
      .sort();
    expect(groups).toEqual([
      'admin',
      'customerProjectManager',
      'integrationEngineer',
      'internalReadOnly',
      'orderOperations',
      'programManager',
    ]);
    expect(Object.keys(resourcesOf(identityTemplate, 'AWS::IAM::User'))).toHaveLength(0);
  });

  test('the additive Cedar data lands in the existing Verified Permissions store (no new store, no new IAM)', () => {
    // ProjectManagement: 15 policies (8 delivered + 7 additive pm-assignment
    // permits of 11.2/11.8), all attached to the EXISTING policy store.
    const pmPolicies = resourcesOf(projectManagementTemplate, 'AWS::VerifiedPermissions::Policy');
    expect(Object.keys(pmPolicies)).toHaveLength(20);
    expect(
      Object.keys(resourcesOf(projectManagementTemplate, 'AWS::VerifiedPermissions::PolicyStore')),
    ).toHaveLength(0);
    const policyNames = Object.values(pmPolicies)
      .map((policy) => String((policy.Properties as JsonObject).Name ?? ''))
      .sort();
    expect(policyNames).toEqual([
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
    for (const policy of Object.values(pmPolicies)) {
      expect((policy.Properties as JsonObject).PolicyStoreId).toBe(POLICY_STORE_ID);
    }
    // Identity: one existing policy store; the schema carries the new actions
    // and resource types as data (the pm-assignment change adds no policy
    // count; add-user-groups 5.1 adds five additive Cedar policies → 23).
    const stores = resourcesOf(identityTemplate, 'AWS::VerifiedPermissions::PolicyStore');
    expect(Object.keys(stores)).toHaveLength(1);
    const schema = JSON.stringify(stores[Object.keys(stores)[0]].Properties as JsonObject);
    for (const name of [
      'manageProjectAssignment',
      'UnassignedQueue',
      'ProjectAssignmentRule',
      'ProjectChecklistTemplate',
      'MyFollowUps',
    ]) {
      expect(schema).toContain(name);
    }
    expect(
      Object.keys(resourcesOf(identityTemplate, 'AWS::VerifiedPermissions::Policy')),
    ).toHaveLength(23);
  });

  test('rules and templates are delivered as DSQL migrations via the delivered migration CR, not as configuration resources', () => {
    // The rules/templates tables ship as bundled DSQL migrations (tasks 2.2/2.5)
    // applied by the delivered opaque migration custom resource.
    const sqlDir = path.join(
      __dirname,
      '..',
      'lambda',
      'project-management-migrations',
      'src',
      'galaxy_project_management_migrations',
      'sql',
    );
    const sqlFiles = fs.readdirSync(sqlDir);
    expect(sqlFiles.some((f) => f.includes('project_assignment_rule'))).toBe(true);
    expect(sqlFiles.some((f) => f.includes('project_checklist_template'))).toBe(true);
    expect(
      Object.keys(resourcesOf(projectManagementTemplate, 'Custom::GalaxyProjectManagementMigrations')),
    ).toHaveLength(1);
    // No configuration resource was added for rules/templates: the only SSM
    // parameter is the delivered api-endpoint seam, no table, no secret.
    expect(Object.keys(resourcesOf(projectManagementTemplate, 'AWS::SSM::Parameter'))).toHaveLength(
      1,
    );
    expect(Object.keys(resourcesOf(projectManagementTemplate, 'AWS::DynamoDB::Table'))).toHaveLength(
      0,
    );
    expect(Object.keys(resourcesOf(projectManagementTemplate, 'AWS::SecretsManager::Secret'))).toHaveLength(
      0,
    );
    // The stacks stay off the always-on/banned service list.
    for (const template of [
      projectManagementTemplate,
      identityTemplate,
      identityAccessTemplate,
      portalEventsTemplate,
    ]) {
      const types = resourceTypes(template);
      for (const banned of [
        'AWS::EC2::VPC',
        'AWS::EC2::NatGateway',
        'AWS::ElastiCache::CacheCluster',
        'AWS::Kinesis::Stream',
        'AWS::MSK::Cluster',
        'AWS::AmazonMQ::Broker',
        'AWS::Neptune::DBCluster',
        'AWS::MemoryDB::Cluster',
        'AWS::Cassandra::Table',
      ]) {
        expect(types.has(banned)).toBe(false);
      }
    }
  });
});

describe('Source wiring — no new SSM parameter or scheduler wiring (grep evidence)', () => {
  const stackFiles = [
    'project-management-stack.ts',
    'identity-stack.ts',
    'identity-access-stack.ts',
    'portal-events-stack.ts',
  ];
  const sources = Object.fromEntries(
    stackFiles.map((file) => [file, fs.readFileSync(path.join(__dirname, '..', 'lib', file), 'utf8')]),
  );

  test('only the delivered PM stack declares SSM parameters or schedules (one of each); the others declare none', () => {
    expect(sources['project-management-stack.ts'].match(/new ssm\.StringParameter\(/g) ?? []).toHaveLength(
      1,
    );
    expect(sources['project-management-stack.ts'].match(/new scheduler\.Schedule\(/g) ?? []).toHaveLength(
      1,
    );
    // Both are the delivered features: the add-project-hierarchy-model api-endpoint
    // seam and the add-four-date-model 5-minute evaluator.
    expect(sources['project-management-stack.ts']).toContain(
      'parameterName: `/galaxy/${ssmEnv}/project-management/api-endpoint`',
    );
    expect(sources['project-management-stack.ts']).toContain('ProjectEvaluatorSchedule');
    for (const file of ['identity-stack.ts', 'identity-access-stack.ts', 'portal-events-stack.ts']) {
      expect(sources[file]).not.toContain('new ssm.StringParameter(');
      expect(sources[file]).not.toContain('new scheduler.Schedule(');
      expect(sources[file]).not.toContain('aws-cdk-lib/aws-ssm');
      expect(sources[file]).not.toContain('aws-cdk-lib/aws-scheduler');
    }
  });

  test('galaxy.ts adds no SSM parameter or flag wiring for this change', () => {
    const entry = fs.readFileSync(path.join(__dirname, '..', 'bin', 'galaxy.ts'), 'utf8');
    expect(entry).not.toContain('ssm.StringParameter');
    expect(entry).not.toMatch(/FEATURE_FLAG|featureFlag|GALAXY_FEATURE_|ENABLE_FEATURE/i);
    // The PortalEvents wiring consists only of the existing stack output props
    // (hubApiUrl, authTokenEndpoint, m2mClientId, dsqlClusterEndpoint,
    // dsqlClusterArn, userPoolId, webClientClientId) plus the stack dependency.
    const start = entry.indexOf('new PortalEventsStack(');
    expect(start).toBeGreaterThan(-1);
    const block = entry.slice(start, entry.indexOf('});', start) + 3);
    for (const prop of [
      'hubApiUrl:',
      'authTokenEndpoint:',
      'm2mClientId:',
      'dsqlClusterEndpoint:',
      'dsqlClusterArn:',
      'userPoolId:',
      'webClientClientId:',
    ]) {
      expect(block).toContain(prop);
    }
    // No SSM/flag env props passed to PortalEvents.
    expect(block).not.toMatch(/ssm|flag/i);
  });
});
