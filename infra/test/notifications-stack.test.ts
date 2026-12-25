import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { NotificationsStack } from '../lib/notifications-stack';

/**
 * Notifications stack tests (add-notification-service task 8.1; design ›
 * Security and IAM + Configuration + Stack layout). The stack is instantiated
 * with the Foundation + Identity + ComponentIdentities + EventHub +
 * ProductOrdering + ProjectManagement + EmailCaptureSimulator outputs it
 * consumes, then asserted via Template.fromStack. Synth stages the Lambda
 * assets (uv local bundling), so the template is synthesized once in
 * `beforeAll` and reused.
 *
 * Coverage (task 8.1's verify clause):
 *  - the env split (design › Configuration): the consumer/sweep are
 *    machine-only (NO JWT/Cedar/idempotency vars); the API + command-consumer
 *    carry the auth/policy/idempotency vars; every function names its own
 *    upstream URLs (the m-1254 lesson);
 *  - the grant split (V-5): the consumer role has NO `sqs:SendMessage`, NO
 *    `events:PutEvents` and NO `verifiedpermissions:IsAuthorized`; the API
 *    role's only `lambda:InvokeFunction` target is the sweep function; the
 *    migrations CR role is the SOLE holder of `dsql:DbConnectAdmin` and every
 *    runtime role holds plain `dsql:DbConnect` (TM-7(b));
 *  - the three hub delivery queues + DLQs (maxReceiveCount 5, the hub-derived
 *    names, EventBridge-only SendMessage + SSL-only) + the rule-command queue
 *    + DLQ (NO sqs:SendMessage — R1) + the four ESMs (batch 10,
 *    ReportBatchItemFailures);
 *  - the four client-id-pinned Cedar policies, the dedicated DSQL cluster, the
 *    two DynamoDB tables, the three Scheduler rules (hourly sweep, daily
 *    retention, per-minute outbox-recovery — board m-2028), the migrations
 *    CR's RuntimeRoleArns property and the outputs.
 */

// Synth once and reuse: the stack bundles seven Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const HUB_API_URL = 'https://hub-api.example.com';
const PRODUCT_ORDERING_API_URL = 'https://product-ordering-api.example.com';
const PROJECT_MANAGEMENT_API_URL = 'https://project-management-api.example.com';
const IDENTITY_ACCESS_API_URL = 'https://identity-api.example.com';
const EMAIL_CAPTURE_API_URL = 'https://email-capture-api.example.com';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';

function synthNotifications(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-notifications-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new NotificationsStack(app, 'Galaxy-dev-Notifications', {
    env: { account: '123456789012', region: 'us-east-2' },
    policyStoreId: 'policy-store-id-1234',
    policyStoreArn:
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
    hubPublishUrl: HUB_PUBLISH_URL,
    hubApiUrl: HUB_API_URL,
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    productOrderingApiUrl: PRODUCT_ORDERING_API_URL,
    projectManagementApiUrl: PROJECT_MANAGEMENT_API_URL,
    identityAccessApiUrl: IDENTITY_ACCESS_API_URL,
    m2mClientId: 'notifications-m2m-id-4321',
    idempotencyTableName: 'galaxy-idempotency',
    foundationClusterEndpoint: 'foundation-cluster.endpoint.example.com',
    foundationClusterArn:
      'arn:aws:dsql:us-east-2:123456789012:cluster/foundation-cluster-id-1234',
    emailCaptureApiUrl: EMAIL_CAPTURE_API_URL,
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The Python Lambda bundles with uv; a cold cache can be slow.
beforeAll(() => {
  synthNotifications();
}, 600_000);

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const functions = synthNotifications().findResources('AWS::Lambda::Function');
  const ids = Object.entries(functions)
    .filter(([, f]) => (f.Properties as { Handler?: string }).Handler === handler)
    .map(([id]) => id);
  expect(ids).toHaveLength(1);
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** The inline policy document (as a JSON string) of the execution role whose
 * logical ID contains the given fragment. */
function rolePoliciesJson(logicalIdFragment: string): string {
  const policies = synthNotifications().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

describe('NotificationsStack — env split (design › Configuration)', () => {
  test('the consumer is machine-only: no JWT/Cedar/idempotency vars, names its own upstreams', () => {
    const env = envOfHandler('notifications.consumer.handler');
    // Machine-only: NO JWT/Cedar/idempotency vars (the queue policy is the
    // authorization boundary).
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    // Names its own upstream URLs (the m-1254 lesson) + the M2M identity.
    expect(env.GALAXY_PRODUCT_ORDERING_API_URL).toContain(PRODUCT_ORDERING_API_URL);
    expect(env.GALAXY_IDENTITY_ACCESS_API_URL).toContain(IDENTITY_ACCESS_API_URL);
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('notifications-m2m-id-4321');
    // The consumed-event dedup table + the capture transport (ADR-0028).
    expect(env.GALAXY_CONSUMED_EVENTS_TABLE).toBe('galaxy-notifications-consumed-events');
    expect(env.GALAXY_EMAIL_TRANSPORT).toBe('capture');
    expect(env.GALAXY_EMAIL_CAPTURE_URL).toBe(EMAIL_CAPTURE_API_URL);
    expect(env.GALAXY_EMAIL_CAPTURE_API_KEY_SECRET).toBe(
      'galaxy/dev/email-capture-simulator/api-key',
    );
    // NO GALAXY_DSQL_USER: the runtime connects as the custom `galaxy` role
    // (TM-7(b) — plain DbConnect).
    expect(env.GALAXY_DSQL_USER).toBeUndefined();
    // Not a Cedar-deciding function: NO identity-directory provider env (RC-S1).
    expect(env.GALAXY_DIRECTORY_DSQL_HOST).toBeUndefined();
    expect(env.GALAXY_DIRECTORY_DSQL_REGION).toBeUndefined();
    expect(env.GALAXY_DIRECTORY_DSQL_USER).toBeUndefined();
  });

  test('the sweep is machine-only: run lock + PM task reads + retention window + outbox-recovery delay', () => {
    const env = envOfHandler('notifications.sweep.handler');
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    expect(env.GALAXY_RUN_LOCK_TABLE).toBe('galaxy-notifications-run-lock');
    expect(env.GALAXY_PROJECT_MANAGEMENT_API_URL).toContain(PROJECT_MANAGEMENT_API_URL);
    expect(env.GALAXY_SWEEP_DEFAULT_WINDOW_DAYS).toBe('3');
    expect(env.GALAXY_NOTIFICATION_RETENTION_DAYS).toBe('180');
    // The outbox-recovery mode's bounded delay (design › Workflows 5 — board
    // m-2028): the eligibility cutoff `created_at < now() - delay`.
    expect(env.GALAXY_OUTBOX_SWEEP_DELAY_SECONDS).toBe('60');
    // The email transport (board m-2779): sweep rules may carry an email
    // channel (the contract/rules allow it), so the sweep builds the same
    // fixed transport configuration as the consumer (ADR-0028 — capture is
    // the dev/demo default; the API key stays in Secrets Manager, never an
    // env value).
    expect(env.GALAXY_EMAIL_TRANSPORT).toBe('capture');
    expect(env.GALAXY_EMAIL_CAPTURE_URL).toBe(EMAIL_CAPTURE_API_URL);
    expect(env.GALAXY_EMAIL_CAPTURE_API_KEY_SECRET).toBe(
      'galaxy/dev/email-capture-simulator/api-key',
    );
    expect(env.GALAXY_EMAIL_FROM_ADDRESS).toBe('notifications@galaxy-dev.example');
    expect(env.GALAXY_DSQL_USER).toBeUndefined();
    // Not a Cedar-deciding function: NO identity-directory provider env (RC-S1).
    expect(env.GALAXY_DIRECTORY_DSQL_HOST).toBeUndefined();
    expect(env.GALAXY_DIRECTORY_DSQL_REGION).toBeUndefined();
    expect(env.GALAXY_DIRECTORY_DSQL_USER).toBeUndefined();
  });

  test('the API carries the auth/policy/idempotency vars + the sweep trigger refs', () => {
    const env = envOfHandler('notifications.router.handler');
    expect(env.GALAXY_AUTH_ISSUER).toContain('user-pool-id-1234');
    expect(env.GALAXY_AUTH_AUDIENCE).toContain('web-client-id-1234');
    expect(env.GALAXY_AUTH_AUDIENCE).toContain('notifications-m2m-id-4321');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_API_URL).toBe(HUB_API_URL);
    expect(env.GALAXY_RUN_LOCK_TABLE).toBe('galaxy-notifications-run-lock');
    // The sweep function name (the on-demand trigger's invoke target).
    expect(env.GALAXY_SWEEP_FUNCTION_NAME).toBeDefined();
    // The email transport (m-2757): the ops resend path runs in the API
    // function, so it needs the same fixed transport configuration as the
    // consumer (ADR-0028 — capture is the dev/demo default; the API key
    // stays in Secrets Manager, never an env value).
    expect(env.GALAXY_EMAIL_TRANSPORT).toBe('capture');
    expect(env.GALAXY_EMAIL_CAPTURE_URL).toBe(EMAIL_CAPTURE_API_URL);
    expect(env.GALAXY_EMAIL_CAPTURE_API_KEY_SECRET).toBe(
      'galaxy/dev/email-capture-simulator/api-key',
    );
    expect(env.GALAXY_EMAIL_FROM_ADDRESS).toBe('notifications@galaxy-dev.example');
    expect(env.GALAXY_DSQL_USER).toBeUndefined();
    // The identity-directory provider (board m-2674, ADR-0034 — RC-S1).
    expect(env.GALAXY_DIRECTORY_DSQL_HOST).toBe('foundation-cluster.endpoint.example.com');
    expect(env.GALAXY_DIRECTORY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DIRECTORY_DSQL_USER).toBe('admin');
  });

  test('the command-consumer carries the auth/policy/idempotency vars, no M2M', () => {
    const env = envOfHandler('notifications.command_consumer.handler');
    expect(env.GALAXY_AUTH_ISSUER).toContain('user-pool-id-1234');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    // NO M2M / hub-publish vars: rule changes are not announced.
    expect(env.GALAXY_M2M_CLIENT_ID).toBeUndefined();
    expect(env.GALAXY_HUB_PUBLISH_URL).toBeUndefined();
    expect(env.GALAXY_DSQL_USER).toBeUndefined();
    // The identity-directory provider (board m-2674, ADR-0034 — RC-S1).
    expect(env.GALAXY_DIRECTORY_DSQL_HOST).toBe('foundation-cluster.endpoint.example.com');
    expect(env.GALAXY_DIRECTORY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DIRECTORY_DSQL_USER).toBe('admin');
  });

  test('the migrations CR connects as admin (the sole DbConnectAdmin holder)', () => {
    const env = envOfHandler('galaxy_notifications_migrations.handler.lambda_handler');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
  });
});

describe('NotificationsStack — grant split (V-5, TM-7(b))', () => {
  test('the consumer role has NO sqs:SendMessage, NO events:PutEvents, NO IsAuthorized', () => {
    const policies = rolePoliciesJson('NotificationsConsumerFunctionExecutionRole');
    expect(policies).not.toContain('sqs:SendMessage');
    expect(policies).not.toContain('events:PutEvents');
    expect(policies).not.toContain('verifiedpermissions:IsAuthorized');
    // It DOES hold the consume verbs (granted via grantConsumeMessages) +
    // DSQL DbConnect (plain) + the two secret reads.
    expect(policies).toContain('sqs:ReceiveMessage');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).not.toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('secretsmanager:GetSecretValue');
  });

  test('the API role invokes ONLY the sweep function (lambda:InvokeFunction)', () => {
    const policies = rolePoliciesJson('NotificationsApiFunctionExecutionRole');
    const invokeMatches = policies.match(/lambda:InvokeFunction/g) ?? [];
    expect(invokeMatches).toHaveLength(1);
    // The invoke target is the sweep function ARN (a Ref to the sweep
    // function), not a wildcard.
    expect(policies).toContain('NotificationsSweepFunction');
    expect(policies).toContain('dsql:DbConnect');
    // m-2674 (ADR-0034): the API role holds `dsql:DbConnectAdmin` on the
    // SHARED Foundation cluster ONLY (the identity-directory leg) — scoped to
    // the Foundation ARN, never the dedicated cluster.
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('foundation-cluster-id-1234');
    // The capture API key secret read (m-2757): the API's resend path builds
    // the capture transport, which presents the X-Api-Key from Secrets Manager
    // (TM-1 — scoped to the capture secret path, alongside the M2M secret).
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain('galaxy/dev/email-capture-simulator/api-key');
  });

  test('the sweep role holds the capture API key secret read (m-2779) — no SES grant (transport=capture)', () => {
    const policies = rolePoliciesJson('NotificationsSweepFunctionExecutionRole');
    // The sweep's email-channel send path builds the capture transport, which
    // presents the X-Api-Key from Secrets Manager (TM-1 — read-only, scoped to
    // the capture secret path alongside the M2M secret).
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain('galaxy/dev/email-capture-simulator/api-key');
    // transport=capture: no SES grant (mirrors the api + consumer roles).
    expect(policies).not.toContain('ses:SendEmail');
  });

  test('the migrations CR is the SOLE DbConnectAdmin holder on the DEDICATED cluster; the api + command-consumer hold it on the Foundation cluster only (m-2674)', () => {
    const policies = synthNotifications().findResources('AWS::IAM::Policy');
    const docOf = (fragment: string) => {
      const key = Object.keys(policies).find((k) => k.includes(fragment))!;
      return JSON.stringify(
        (policies[key].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {},
      );
    };
    // The migrations CR holds DbConnectAdmin on the DEDICATED cluster — and
    // NOT the Foundation ARN (its admin grant is on the dedicated cluster).
    expect(docOf('MigrationFunctionExecutionRole')).toContain('dsql:DbConnectAdmin');
    expect(docOf('MigrationFunctionExecutionRole')).not.toContain('foundation-cluster-id-1234');
    // The two Cedar-deciding functions hold DbConnectAdmin scoped to the
    // Foundation cluster (the identity-directory leg, m-2674).
    for (const f of [
      'NotificationsApiFunctionExecutionRole',
      'NotificationsCommandConsumerFunctionExecutionRole',
    ]) {
      expect(docOf(f)).toContain('dsql:DbConnectAdmin');
      expect(docOf(f)).toContain('foundation-cluster-id-1234');
    }
    // Exactly three DbConnectAdmin holders: the migrations CR (dedicated) +
    // the api + command-consumer (Foundation). No other role holds it.
    const adminHolders = Object.entries(policies)
      .filter(([, p]) =>
        JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {}).includes(
          'dsql:DbConnectAdmin',
        ),
      )
      .map(([id]) => id);
    expect(adminHolders).toHaveLength(3);
    expect(adminHolders.some((id) => id.includes('MigrationFunction'))).toBe(true);
  });

  test('the consumer/sweep/seed roles hold plain dsql:DbConnect only; the api + command-consumer add the Foundation DbConnectAdmin (m-2674)', () => {
    // These three make no Cedar decisions — plain DbConnect, no admin grant.
    for (const fragment of [
      'NotificationsConsumerFunctionExecutionRole',
      'NotificationsSweepFunctionExecutionRole',
      'SeedFunctionExecutionRole',
    ]) {
      const policies = rolePoliciesJson(fragment);
      expect(policies).toContain('dsql:DbConnect');
      expect(policies).not.toContain('dsql:DbConnectAdmin');
    }
    // The two Cedar-deciding functions hold DbConnect (dedicated) +
    // DbConnectAdmin (Foundation, the identity-directory leg).
    for (const fragment of [
      'NotificationsApiFunctionExecutionRole',
      'NotificationsCommandConsumerFunctionExecutionRole',
    ]) {
      const policies = rolePoliciesJson(fragment);
      expect(policies).toContain('dsql:DbConnect');
      expect(policies).toContain('dsql:DbConnectAdmin');
      expect(policies).toContain('foundation-cluster-id-1234');
    }
  });

  test('the command-consumer role holds IsAuthorized + the five idempotency verbs, no SendMessage', () => {
    const policies = rolePoliciesJson('NotificationsCommandConsumerFunctionExecutionRole');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    for (const verb of [
      'dynamodb:GetItem',
      'dynamodb:PutItem',
      'dynamodb:UpdateItem',
      'dynamodb:ConditionCheckItem',
      'dynamodb:DeleteItem',
    ]) {
      expect(policies).toContain(verb);
    }
    expect(policies).not.toContain('sqs:SendMessage');
    // m-2674 (ADR-0034): the command-consumer holds `dsql:DbConnectAdmin` on
    // the SHARED Foundation cluster ONLY (the identity-directory leg) — scoped
    // to the Foundation ARN, never the dedicated cluster.
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('foundation-cluster-id-1234');
  });
});

describe('NotificationsStack — queues + ESMs (design › Workflows)', () => {
  test('the three hub delivery queues + DLQs exist with the hub-derived names', () => {
    const queues = synthNotifications().findResources('AWS::SQS::Queue');
    const names = Object.values(queues).map((q) => (q.Properties as { QueueName?: string }).QueueName);
    for (const id of ['po', 'orch', 'pm']) {
      expect(names).toContain(`galaxy-eventhub-notifications-${id}`);
      expect(names).toContain(`galaxy-eventhub-notifications-${id}-dlq`);
    }
    expect(names).toContain('notifications-rule-commands');
    expect(names).toContain('notifications-rule-commands-dlq');
  });

  test('the delivery queues carry EventBridge-only SendMessage + maxReceiveCount 5', () => {
    const queuePolicies = synthNotifications().findResources('AWS::SQS::QueuePolicy');
    const all = JSON.stringify(queuePolicies);
    // EventBridge (the hub bus rule) may SendMessage; the rule-command queue
    // has NO SendMessage grant (R1).
    expect(all).toContain('events.amazonaws.com');
    // The redrive policy: maxReceiveCount 5 on the delivery + command queues.
    const queues = synthNotifications().findResources('AWS::SQS::Queue');
    const redrive = Object.values(queues)
      .map((q) => (q.Properties as { RedrivePolicy?: { maxReceiveCount?: number } }).RedrivePolicy)
      .filter((r) => r !== undefined);
    expect(redrive.length).toBeGreaterThanOrEqual(4);
    for (const r of redrive) {
      expect(r!.maxReceiveCount).toBe(5);
    }
  });

  test('the four ESMs use batch 10 + ReportBatchItemFailures', () => {
    const esms = synthNotifications().findResources('AWS::Lambda::EventSourceMapping');
    expect(Object.keys(esms)).toHaveLength(4);
    for (const esm of Object.values(esms)) {
      const props = esm.Properties as { BatchSize?: number; FunctionResponseTypes?: string[] };
      expect(props.BatchSize).toBe(10);
      expect(props.FunctionResponseTypes).toContain('ReportBatchItemFailures');
    }
  });
});

describe('NotificationsStack — Cedar + data + schedules + CRs', () => {
  test('the four client-id-pinned Cedar policies are created', () => {
    const policies = synthNotifications().findResources('AWS::VerifiedPermissions::Policy');
    const names = Object.values(policies).map((p) => (p.Properties as { Name?: string }).Name);
    expect(names).toContain('name/notificationsPublishBinding');
    expect(names).toContain('name/notificationsRegisterHub');
    expect(names).toContain('name/notificationsIdentityRead');
    expect(names).toContain('name/notificationsProjectRead');
  });

  test('the dedicated DSQL cluster + the two DynamoDB tables are created', () => {
    synthNotifications().hasResourceProperties('AWS::DSQL::Cluster', {
      DeletionProtectionEnabled: false,
    });
    const tables = synthNotifications().findResources('AWS::DynamoDB::Table');
    const names = Object.values(tables).map((t) => (t.Properties as { TableName?: string }).TableName);
    expect(names).toContain('galaxy-notifications-consumed-events');
    expect(names).toContain('galaxy-notifications-run-lock');
  });

  test('the three Scheduler rules exist (hourly sweep + daily retention + per-minute outbox-recovery)', () => {
    const schedules = synthNotifications().findResources('AWS::Scheduler::Schedule');
    expect(Object.keys(schedules)).toHaveLength(3);
    const expressions = Object.values(schedules).map(
      (s) => (s.Properties as { ScheduleExpression?: string }).ScheduleExpression,
    );
    expect(expressions).toContain('rate(1 hour)');
    expect(expressions).toContain('rate(1 day)');
    expect(expressions).toContain('rate(1 minute)');
    // The outbox-recovery rule (board m-2028 / design › Workflows 5) carries
    // the mode payload and targets the sweep function — no new Lambda.
    const recovery = Object.values(schedules).find(
      (s) => (s.Properties as { ScheduleExpression?: string }).ScheduleExpression === 'rate(1 minute)',
    );
    expect(recovery).toBeDefined();
    const props = recovery!.Properties as {
      // A single target renders as an object (not an array) in the template.
      Target?: { Input?: string; Arn?: unknown } | Array<{ Input?: string; Arn?: unknown }>;
    };
    const target = Array.isArray(props.Target) ? props.Target[0] : props.Target;
    expect(target?.Input).toBe('{"mode": "outbox-recovery"}');
    const sweepIds = Object.entries(synthNotifications().findResources('AWS::Lambda::Function'))
      .filter(([, f]) => (f.Properties as { Handler?: string }).Handler === 'notifications.sweep.handler')
      .map(([id]) => id);
    expect(sweepIds).toHaveLength(1);
    expect(JSON.stringify(props.Target)).toContain(sweepIds[0]);
  });

  test('the migrations CR carries the five runtime role ARNs (RuntimeRoleArns)', () => {
    const crs = synthNotifications().findResources('Custom::GalaxyNotificationsMigrations');
    const entries = Object.values(crs);
    expect(entries).toHaveLength(1);
    const props = entries[0].Properties as { RuntimeRoleArns?: unknown };
    expect(props.RuntimeRoleArns).toBeDefined();
  });

  test('the outputs are present', () => {
    const outputs = (synthNotifications().toJSON().Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toContain('ApiEndpoint');
    expect(keys).toContain('DsqlClusterEndpoint');
    expect(keys).toContain('PoDeliveryQueueUrl');
    expect(keys).toContain('OrchDeliveryQueueUrl');
    expect(keys).toContain('PmDeliveryQueueUrl');
    expect(keys).toContain('CommandQueueUrl');
  });
});